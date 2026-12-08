"""Automatic fallback-rate quarantine watchdog."""

from __future__ import annotations

from collections import deque
from typing import Any, Callable


class FallbackWatchdog:
    def __init__(
        self,
        quarantine: Callable[[str, str], None],
        *,
        window_size: int = 100,
        fallback_limit: float = 0.05,
    ):
        if window_size < 10 or window_size > 10000:
            raise ValueError("window_size must be between 10 and 10000")
        if not 0 < fallback_limit <= 1:
            raise ValueError("fallback_limit must be between 0 and 1")
        self.quarantine = quarantine
        self.window_size = window_size
        self.fallback_limit = fallback_limit
        self._results: deque[bool] = deque(maxlen=window_size)
        self._quarantined = False

    def observe(
        self,
        *,
        skill_id: str,
        version: str,
        used_fallback: bool,
    ) -> bool:
        if self._quarantined:
            return True
        self._results.append(used_fallback)
        if len(self._results) < self._results.maxlen:
            return False
        fallback_rate = sum(self._results) / len(self._results)
        if fallback_rate > self.fallback_limit:
            self.quarantine(skill_id, version)
            self._quarantined = True
            return True
        return False
