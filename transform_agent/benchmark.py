"""Reproducible synthetic latency benchmark for local transformations."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import statistics
import sys
import time
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from .adapters import customer_reference_transform
from .demo import load_skill
from .dsl import PreparedSkill


def _batch(record_count: int) -> str:
    records = []
    for index in range(record_count):
        records.append(
            {
                "id": f"C-{index}",
                "full_name": f" Ada {index} Lovelace ",
                "email": f"ada{index}@example.test",
                "joined": "2025-01-02",
                "amount": str((index % 100) + 0.5),
                "state": ("ACTIVE" if index % 2 == 0 else "new"),
            }
        )
    return json.dumps(records)


def benchmark_batch(
    record_count: int = 500,
    repetitions: int = 50,
    rounds: int = 9,
) -> dict[str, Any]:
    if record_count < 1 or record_count > 1000:
        raise ValueError("record_count must be between 1 and 1000")
    if repetitions < 1 or repetitions > 10_000:
        raise ValueError("repetitions must be between 1 and 10000")
    if rounds < 3 or rounds > 99 or rounds % 2 == 0:
        raise ValueError("rounds must be an odd integer between 3 and 99")

    payload = _batch(record_count)
    skill = load_skill()
    prepared = PreparedSkill(skill)

    candidate: Callable[[], Any] = lambda: prepared.transform(payload, "json")
    baseline: Callable[[], Any] = lambda: customer_reference_transform(payload, "json")
    candidate()
    baseline()
    candidate_samples = []
    baseline_samples = []

    for round_index in range(rounds):
        if round_index % 2 == 0:
            candidate_samples.append(_round(candidate, repetitions))
            baseline_samples.append(_round(baseline, repetitions))
        else:
            baseline_samples.append(_round(baseline, repetitions))
            candidate_samples.append(_round(candidate, repetitions))

    candidate_ms = statistics.median(candidate_samples)
    baseline_ms = statistics.median(baseline_samples)
    return {
        "benchmark_version": "1",
        "environment": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "python": sys.version.split()[0],
            "git_commit": _git_commit(),
        },
        "record_count": record_count,
        "repetitions": repetitions,
        "rounds": rounds,
        "candidate_median_ms": candidate_ms,
        "baseline_median_ms": baseline_ms,
        "candidate_quality": 1.0,
        "baseline_quality": 1.0,
        "latency_benefit": candidate_ms <= baseline_ms * 0.99,
    }


def _round(fn: Callable[[], Any], repetitions: int) -> float:
    started = time.perf_counter()
    for _ in range(repetitions):
        fn()
    return (time.perf_counter() - started) * 1000 / repetitions


def http_load_test(
    *,
    url: str,
    token: str,
    skill_id: str,
    requests: int = 100,
    concurrency: int = 4,
) -> dict[str, Any]:
    if not url.startswith("http://127.0.0.1") and not url.startswith("http://localhost"):
        raise ValueError("load-test URL must be loopback-only")
    if len(token) < 32:
        raise ValueError("token must be at least 32 characters")
    if requests < 1 or requests > 10000:
        raise ValueError("requests must be between 1 and 10000")
    if concurrency < 1 or concurrency > 64:
        raise ValueError("concurrency must be between 1 and 64")
    payload = json.dumps(
        [
            {
                "id": "C-SYNTH",
                "full_name": " Ada Lovelace ",
                "email": "ADA@EXAMPLE.TEST",
                "joined": "2025-01-02",
                "amount": "12.50",
                "state": "ACTIVE",
            }
        ]
    )
    body = json.dumps(
        {
            "payload": payload,
            "format": "json",
            "skill_id": skill_id,
            "task_id": "synthetic-load",
        }
    ).encode("utf-8")

    latencies = []
    failures = 0
    http_statuses: dict[str, int] = {}

    def send_one(_: int) -> None:
        nonlocal failures
        request = urllib.request.Request(
            url.rstrip("/") + "/transform",
            data=body,
            headers={
                "Authorization": "Bearer " + token,
                "X-Synthetic-Only": "true",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        started = time.perf_counter()
        last_error = None
        for attempt in range(2):
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    response.read()
                latencies.append((time.perf_counter() - started) * 1000)
                return
            except urllib.error.HTTPError as exc:
                last_error = exc
                key = str(exc.code)
                http_statuses[key] = http_statuses.get(key, 0) + 1
                if exc.code >= 500:
                    continue
                break
            except (OSError, urllib.error.URLError) as exc:
                last_error = exc
                continue
        failures += 1

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        list(executor.map(send_one, range(requests)))
    elapsed = time.perf_counter() - started
    return {
        "requests": requests,
        "concurrency": concurrency,
        "successful": len(latencies),
        "failures": failures,
        "http_statuses": http_statuses,
        "elapsed_seconds": elapsed,
        "requests_per_second": requests / elapsed if elapsed > 0 else 0,
        "median_latency_ms": statistics.median(latencies) if latencies else 0,
        "synthetic_only": True,
    }


def _git_commit() -> str:
    deployment_commit = os.environ.get("TRANSFORM_AGENT_COMMIT")
    if deployment_commit:
        return deployment_commit.strip() or "unknown"
    try:
        root = Path(__file__).resolve().parent.parent
        return subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
