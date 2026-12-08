"""Rule-based local routing with explicit fallback reporting."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .adapters import FallbackAdapter
from .dsl import PreparedSkill, TransformError
from .registry import EpisodeLog, SkillRegistry
from .health import FallbackWatchdog


@dataclass(frozen=True)
class RouteResult:
    output: list[dict[str, Any]]
    route: str
    fallback_reason: str | None = None


class TransformRouter:
    def __init__(
        self,
        registry: SkillRegistry,
        fallback: FallbackAdapter,
        episode_log: EpisodeLog | None = None,
        fallback_watchdog: FallbackWatchdog | None = None,
    ):
        self.registry = registry
        self.fallback = fallback
        self.episode_log = episode_log
        self._prepared: dict[tuple[str, str], PreparedSkill] = {}
        self.fallback_watchdog = fallback_watchdog

    def route(
        self,
        payload: str | bytes,
        source_format: str,
        *,
        skill_id: str,
        task_id: str,
        synthetic: bool = False,
    ) -> RouteResult:
        skill = self.registry.get_active(skill_id)
        if skill is None:
            return self._fallback(
                payload, source_format, skill_id, task_id, synthetic, "no active skill"
            )
        try:
            cache_key = (skill_id, skill["version"])
            prepared = self._prepared.get(cache_key)
            if prepared is None:
                prepared = PreparedSkill(skill)
                self._prepared[cache_key] = prepared
            output = prepared.transform(payload, source_format)
        except TransformError as exc:
            return self._fallback(
                payload,
                source_format,
                skill_id,
                task_id,
                synthetic,
                str(exc),
                skill_version=skill["version"],
            )
        self._record(task_id, source_format, payload, "skill", "success", synthetic)
        self._observe(skill_id, skill["version"], used_fallback=False)
        return RouteResult(output=output, route="skill")

    def _fallback(
        self,
        payload: str | bytes,
        source_format: str,
        skill_id: str,
        task_id: str,
        synthetic: bool,
        reason: str,
        skill_version: str | None = None,
    ) -> RouteResult:
        try:
            output = self.fallback.transform(payload, source_format)
        except TransformError:
            self._record(task_id, source_format, payload, "fallback", "error", synthetic)
            if skill_version is not None:
                self._observe(skill_id, skill_version, used_fallback=True)
            raise
        self._record(task_id, source_format, payload, "fallback", "success", synthetic)
        if skill_version is not None:
            self._observe(skill_id, skill_version, used_fallback=True)
        return RouteResult(output=output, route="fallback", fallback_reason=reason)

    def _observe(
        self,
        skill_id: str,
        skill_version: str,
        *,
        used_fallback: bool,
    ) -> None:
        if self.fallback_watchdog is not None:
            self.fallback_watchdog.observe(
                skill_id=skill_id,
                version=skill_version,
                used_fallback=used_fallback,
            )

    def _record(
        self,
        task_id: str,
        source_format: str,
        payload: str | bytes,
        route: str,
        outcome: str,
        synthetic: bool,
    ) -> None:
        if self.episode_log is not None:
            self.episode_log.record(
                task_id=task_id,
                source_format=source_format,
                payload=payload,
                route=route,
                outcome=outcome,
                synthetic=synthetic,
            )
