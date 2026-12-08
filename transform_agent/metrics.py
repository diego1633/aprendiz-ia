"""Development-only quality and latency measurements against a local baseline."""

from __future__ import annotations

import time
from statistics import median
from typing import Any, Callable, Union

from .dsl import PreparedSkill, TransformError


BaselineTransform = Callable[[Union[str, bytes], str], list[dict[str, Any]]]
MEASUREMENT_ROUNDS = 7
WARMUP_RUNS = 3


def measure_development(
    skill: dict[str, Any],
    baseline_transform: BaselineTransform,
    *,
    repetitions: int = 20,
) -> dict[str, float]:
    if repetitions < 1 or repetitions > 10_000:
        raise ValueError("repetitions must be between 1 and 10000")
    prepared = PreparedSkill(skill)
    cases = skill.get("development_cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("skill must contain development cases")

    candidate_correct = 0
    baseline_correct = 0
    candidate_calls = []
    baseline_calls = []
    for case in cases:
        if not isinstance(case, dict) or not {
            "input",
            "format",
            "expected",
        } <= set(case):
            raise ValueError("development case requires input, format, and expected")
        for fn, calls in (
            (lambda: prepared.transform(case["input"], case["format"]), candidate_calls),
            (lambda: baseline_transform(case["input"], case["format"]), baseline_calls),
        ):
            try:
                output = fn()
            except TransformError:
                output = None
            else:
                if calls is candidate_calls and output == case["expected"]:
                    candidate_correct += 1
                elif calls is baseline_calls and output == case["expected"]:
                    baseline_correct += 1
            calls.append(fn)

    candidate_latency, baseline_latency = _measure_pair(
        candidate_calls, baseline_calls, repetitions
    )
    count = len(cases)
    return {
        "candidate_quality": candidate_correct / count,
        "baseline_quality": baseline_correct / count,
        "candidate_latency_ms": candidate_latency,
        "baseline_latency_ms": baseline_latency,
        "development_case_count": float(count),
        "repetitions": float(repetitions),
    }


def _measure_pair(
    candidate_calls: list[Callable[[], Any]],
    baseline_calls: list[Callable[[], Any]],
    repetitions: int,
) -> tuple[float, float]:
    for fn in candidate_calls + baseline_calls:
        for _ in range(WARMUP_RUNS):
            try:
                fn()
            except TransformError:
                pass

    candidate_samples = []
    baseline_samples = []
    for round_index in range(MEASUREMENT_ROUNDS):
        if round_index % 2:
            baseline_samples.append(_time_batch(baseline_calls, repetitions))
            candidate_samples.append(_time_batch(candidate_calls, repetitions))
        else:
            candidate_samples.append(_time_batch(candidate_calls, repetitions))
            baseline_samples.append(_time_batch(baseline_calls, repetitions))
    return max(median(candidate_samples), 0.000001), max(
        median(baseline_samples), 0.000001
    )


def _time_batch(calls: list[Callable[[], Any]], repetitions: int) -> float:
    started = time.perf_counter()
    for _ in range(repetitions):
        for fn in calls:
            try:
                fn()
            except TransformError:
                pass
    elapsed_ms = (time.perf_counter() - started) * 1000
    return elapsed_ms / (repetitions * len(calls))
