"""Local version registry and a separate, metadata-only episode log."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .dsl import (
    MAX_INPUT_BYTES,
    PreparedSkill,
    TransformError,
    validate_skill_definition,
)


class PromotionRejected(ValueError):
    """Raised when a skill does not meet all promotion gates."""


class SkillRegistry:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        self._data: dict[str, Any] = {"versions": {}, "active": {}}
        if self.path is not None and self.path.exists():
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict) or set(loaded) != {"versions", "active"}:
                raise ValueError("invalid skill registry file")
            if not isinstance(loaded["versions"], dict) or not isinstance(loaded["active"], dict):
                raise ValueError("invalid skill registry structure")
            self._data = loaded

    def add_candidate(self, skill: dict[str, Any]) -> None:
        validate_skill_definition(skill)
        skill_id, version = _require_identity(skill)
        if (
            not isinstance(skill.get("source"), str)
            or not skill["source"]
            or len(skill["source"]) > 256
        ):
            raise ValueError("skill source is required")
        cases = skill.get("development_cases")
        if not isinstance(cases, list) or not cases or len(cases) > 100:
            raise ValueError("development_cases must contain between 1 and 100 cases")
        for case in cases:
            if (
                not isinstance(case, dict)
                or not {"input", "format", "expected"} <= set(case)
                or not isinstance(case["input"], str)
                or not isinstance(case["format"], str)
                or case["format"] not in {"json", "csv"}
                or not isinstance(case["expected"], list)
            ):
                raise ValueError("development cases require string input, format, and expected records")
        key = _version_key(skill_id, version)
        if key in self._data["versions"]:
            raise ValueError(f"skill version already exists: {key}")
        self._data["versions"][key] = {
            "definition": skill,
            "state": "candidate",
            "metrics": {},
            "was_promoted": False,
        }
        self._save()

    def get_version(self, skill_id: str, version: str) -> dict[str, Any]:
        key = _version_key(skill_id, version)
        try:
            return self._data["versions"][key]
        except KeyError as exc:
            raise KeyError(f"unknown skill version: {key}") from exc

    def get_active(self, skill_id: str) -> dict[str, Any] | None:
        version = self._data["active"].get(skill_id)
        if version is None:
            return None
        return self.get_version(skill_id, version)["definition"]

    def run_development_tests(self, skill_id: str, version: str) -> tuple[int, int]:
        entry = self.get_version(skill_id, version)
        definition = entry["definition"]
        prepared = PreparedSkill(definition)
        passed = 0
        cases = definition["development_cases"]
        for case in cases:
            try:
                output = prepared.transform(case["input"], case["format"])
            except (KeyError, TransformError):
                continue
            if output == case.get("expected"):
                passed += 1
        return passed, len(cases)

    def promote(
        self,
        skill_id: str,
        version: str,
        metrics: dict[str, float],
        *,
        quality_tolerance: float = 0.0,
        min_benefit_ratio: float = 0.01,
    ) -> None:
        entry = self.get_version(skill_id, version)
        if entry["state"] != "candidate":
            raise PromotionRejected("only candidate versions can be promoted")
        definition = entry["definition"]
        try:
            validate_skill_definition(definition)
        except TransformError as exc:
            raise PromotionRejected(f"invalid skill schema or DSL: {exc}") from exc
        passed, total = self.run_development_tests(skill_id, version)
        if total == 0 or passed != total:
            raise PromotionRejected(f"development tests failed: {passed}/{total} passed")

        required = {
            "candidate_quality",
            "baseline_quality",
            "candidate_latency_ms",
            "baseline_latency_ms",
        }
        if not required.issubset(metrics):
            raise PromotionRejected(f"missing promotion metrics: {sorted(required - set(metrics))}")
        values = list(metrics.values())
        if any(not _finite_metric(v) for v in values):
            raise PromotionRejected("promotion metrics must be finite numbers")
        if not 0 <= metrics["candidate_quality"] <= 1 or not 0 <= metrics["baseline_quality"] <= 1:
            raise PromotionRejected("quality metrics must be between 0 and 1")
        if metrics["candidate_latency_ms"] <= 0 or metrics["baseline_latency_ms"] <= 0:
            raise PromotionRejected("latency measurements must be greater than zero")
        if (
            isinstance(quality_tolerance, bool)
            or not isinstance(quality_tolerance, (int, float))
            or not math.isfinite(quality_tolerance)
            or isinstance(min_benefit_ratio, bool)
            or not isinstance(min_benefit_ratio, (int, float))
            or not math.isfinite(min_benefit_ratio)
            or not 0 <= quality_tolerance <= 1
            or not 0 <= min_benefit_ratio < 1
        ):
            raise PromotionRejected("promotion thresholds are out of range")
        if metrics["candidate_quality"] < metrics["baseline_quality"] - quality_tolerance:
            raise PromotionRejected("candidate quality is below the allowed baseline threshold")

        latency_benefit = (
            metrics["candidate_latency_ms"]
            <= metrics["baseline_latency_ms"] * (1 - min_benefit_ratio)
        )
        cost_benefit = False
        if ("candidate_cost" in metrics) != ("baseline_cost" in metrics):
            raise PromotionRejected("candidate_cost and baseline_cost must be provided together")
        if "candidate_cost" in metrics and "baseline_cost" in metrics:
            if metrics["candidate_cost"] < 0 or metrics["baseline_cost"] < 0:
                raise PromotionRejected("cost metrics cannot be negative")
            if metrics["baseline_cost"] > 0:
                cost_benefit = metrics["candidate_cost"] <= (
                    metrics["baseline_cost"] * (1 - min_benefit_ratio)
                )
        if not latency_benefit and not cost_benefit:
            raise PromotionRejected("no measured latency or cost benefit meets the threshold")

        previous = self._data["active"].get(skill_id)
        if previous is not None:
            self.get_version(skill_id, previous)["state"] = "rolled_back"
        entry["state"] = "active"
        entry["metrics"] = dict(metrics)
        entry["was_promoted"] = True
        self._data["active"][skill_id] = version
        self._save()

    def quarantine(self, skill_id: str, version: str) -> None:
        entry = self.get_version(skill_id, version)
        entry["state"] = "quarantined"
        if self._data["active"].get(skill_id) == version:
            del self._data["active"][skill_id]
        self._save()

    def rollback(self, skill_id: str, target_version: str) -> None:
        target = self.get_version(skill_id, target_version)
        current = self._data["active"].get(skill_id)
        if current == target_version:
            raise ValueError("requested rollback target is already active")
        if not target.get("was_promoted") or target["state"] not in {
            "rolled_back",
            "quarantined",
        }:
            raise ValueError("rollback target must be a previously promoted version")
        if current is not None:
            self.get_version(skill_id, current)["state"] = "rolled_back"
        target["state"] = "active"
        self._data["active"][skill_id] = target_version
        self._save()

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(dir=self.path.parent, prefix=".registry-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(self._data, file, indent=2, sort_keys=True)
                file.write("\n")
            os.replace(temporary_name, self.path)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)


class EpisodeLog:
    """Append-only episode metadata; input content is never stored."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def record(
        self,
        *,
        task_id: str,
        source_format: str,
        payload: str | bytes,
        route: str,
        outcome: str,
        synthetic: bool,
    ) -> None:
        if not isinstance(payload, (str, bytes)):
            raise TypeError("episode payload must be text or bytes")
        raw = payload.encode("utf-8") if isinstance(payload, str) else payload
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "task_id": task_id,
            "source_format": source_format,
            "input_size_bytes": len(raw),
            "input_sha256": (
                hashlib.sha256(raw).hexdigest() if len(raw) <= MAX_INPUT_BYTES else None
            ),
            "route": route,
            "outcome": outcome,
            "synthetic": bool(synthetic),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, sort_keys=True) + "\n")


def _require_identity(skill: dict[str, Any]) -> tuple[str, str]:
    skill_id, version = skill.get("id"), skill.get("version")
    if (
        not isinstance(skill_id, str)
        or not skill_id
        or len(skill_id) > 128
        or not isinstance(version, str)
        or not version
        or len(version) > 128
    ):
        raise ValueError("skill id and version are required")
    return skill_id, version


def _version_key(skill_id: str, version: str) -> str:
    return f"{skill_id}@{version}"


def _finite_metric(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
