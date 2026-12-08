"""Read-only acceptance evaluation kept separate from development feedback."""

from __future__ import annotations

from typing import Any

from .dsl import TransformError, transform


MAX_ACCEPTANCE_CASES = 1_000


def evaluate_acceptance(
    skill: dict[str, Any], cases: list[dict[str, Any]]
) -> dict[str, int | float]:
    """Return aggregate scores only; this function has no registry/router hooks."""
    if not isinstance(cases, list) or not cases or len(cases) > MAX_ACCEPTANCE_CASES:
        raise ValueError(
            f"acceptance cases must contain between 1 and {MAX_ACCEPTANCE_CASES} cases"
        )
    passed = 0
    valid = 0
    for case in cases:
        if not isinstance(case, dict) or not {"input", "format", "expected"} <= set(case):
            raise ValueError("each acceptance case requires input, format, and expected")
        try:
            actual = transform(case["input"], case["format"], skill)
            valid += 1
            passed += actual == case["expected"]
        except TransformError:
            continue
    return {
        "cases": len(cases),
        "valid_outputs": valid,
        "passed": passed,
        "quality": passed / len(cases),
    }
