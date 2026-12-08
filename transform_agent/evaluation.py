"""Read-only acceptance evaluation kept separate from development feedback."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from .dsl import TransformError, transform


MAX_ACCEPTANCE_CASES = 1_000
REPOSITORY_ROOT = Path(__file__).resolve().parent.parent


class AcceptanceIsolationError(ValueError):
    pass


def load_sealed_acceptance(
    cases_path: str | Path,
    manifest_path: str | Path,
) -> list[dict[str, Any]]:
    cases_file = Path(cases_path).expanduser().resolve()
    manifest_file = Path(manifest_path).expanduser().resolve()
    if cases_file == REPOSITORY_ROOT or REPOSITORY_ROOT in cases_file.parents:
        raise AcceptanceIsolationError("acceptance cases must be outside the repository")
    if manifest_file == REPOSITORY_ROOT or REPOSITORY_ROOT in manifest_file.parents:
        raise AcceptanceIsolationError("acceptance manifest must be outside the repository")
    if not cases_file.is_file():
        raise AcceptanceIsolationError("acceptance cases file is missing")
    if not manifest_file.is_file():
        raise AcceptanceIsolationError("acceptance manifest file is missing")

    import json

    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AcceptanceIsolationError("acceptance manifest must be valid UTF-8 JSON") from exc
    if not isinstance(manifest, dict):
        raise AcceptanceIsolationError("acceptance manifest must be a JSON object")
    if manifest.get("immutable") is not True or manifest.get("feedback_allowed") is not False:
        raise AcceptanceIsolationError("acceptance manifest must declare immutable=true and feedback_allowed=false")
    expected_sha = manifest.get("sha256")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64:
        raise AcceptanceIsolationError("acceptance manifest sha256 must be 64 hexadecimal characters")
    try:
        int(expected_sha, 16)
    except ValueError as exc:
        raise AcceptanceIsolationError("acceptance manifest sha256 is invalid") from exc

    raw = cases_file.read_bytes()
    if len(raw) > 10_000_000:
        raise AcceptanceIsolationError("acceptance cases exceed the 10 MB limit")
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != expected_sha.lower():
        raise AcceptanceIsolationError("acceptance cases failed immutable SHA-256 verification")
    try:
        cases = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise AcceptanceIsolationError("acceptance cases must be valid UTF-8 JSON") from exc
    if not isinstance(cases, list):
        raise AcceptanceIsolationError("acceptance cases must be a JSON array")
    return cases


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
