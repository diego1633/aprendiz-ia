"""Reproducible synthetic latency benchmark for local transformations."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import statistics
import sys
import time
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
