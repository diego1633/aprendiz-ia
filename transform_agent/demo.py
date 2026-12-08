"""Synthetic end-to-end demonstration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .adapters import FallbackAdapter, customer_reference_transform
from .dsl import MAX_SKILL_BYTES, TransformError, unique_json_object
from .metrics import measure_development
from .registry import PromotionRejected, SkillRegistry
from .router import TransformRouter


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SKILL_PATH = ROOT / "examples" / "customer_normalizer.v1.json"


def load_skill(path: str | Path = DEFAULT_SKILL_PATH) -> dict[str, Any]:
    with Path(path).open("rb") as file:
        raw = file.read(MAX_SKILL_BYTES + 1)
    if len(raw) > MAX_SKILL_BYTES:
        raise TransformError(f"skill file exceeds the {MAX_SKILL_BYTES}-byte limit")
    try:
        skill = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json_object)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise TransformError("skill file must be valid UTF-8 JSON") from exc
    if not isinstance(skill, dict):
        raise TransformError("skill file must contain a JSON object")
    return skill


def run_demo() -> int:
    skill = load_skill()
    registry = SkillRegistry()
    registry.add_candidate(skill)
    passed, total = registry.run_development_tests(skill["id"], skill["version"])
    metrics = measure_development(skill, customer_reference_transform, repetitions=50)
    sample_json = json.dumps(
        [
            {
                "id": "C-3",
                "full_name": " Katherine Johnson ",
                "email": "KJ@example.test",
                "joined": "2025-02-04",
                "amount": "20",
                "state": "qualified",
            }
        ]
    )
    baseline = FallbackAdapter(customer_reference_transform)
    try:
        registry.promote(skill["id"], skill["version"], metrics)
        promotion = "promoted"
    except PromotionRejected as exc:
        promotion = f"not promoted: {exc}"

    routed = TransformRouter(registry, baseline).route(
        sample_json,
        "json",
        skill_id=skill["id"],
        task_id="synthetic-demo",
        synthetic=True,
    )
    print(json.dumps(
        {
            "development_tests": f"{passed}/{total}",
            "development_metrics": {
                key: round(value, 6) for key, value in metrics.items()
            },
            "promotion": promotion,
            "route": routed.route,
            "fallback_reason": routed.fallback_reason,
            "output": routed.output,
            "data": "synthetic-only; offline",
        },
        indent=2,
    ))
    return 0
