"""Prepared opt-in adapter for a future local Gemma runtime."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any


class LocalModelUnavailableError(RuntimeError):
    pass


class LocalGemmaAdapter:
    """Configuration-only adapter; no download, runtime loading, or model call."""

    MODEL_NAME = "gemma-4-e4b"
    DEFAULT_QUANTIZATION = "q4"

    def __init__(
        self,
        *,
        enabled: bool = False,
        model_path: str | Path | None = None,
        budget_bytes: int = 8 * 1024**3,
    ):
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        if isinstance(budget_bytes, bool) or not isinstance(budget_bytes, int) or budget_bytes < 0:
            raise ValueError("budget_bytes must be a non-negative integer")
        self.enabled = enabled
        self.model_path = Path(model_path).expanduser() if model_path else None
        self.budget_bytes = budget_bytes

    def complete(self, prompt: str, *, synthetic_only: bool) -> str:
        del prompt
        if not self.enabled:
            raise LocalModelUnavailableError("local Gemma adapter is opt-in and disabled")
        if not synthetic_only:
            raise LocalModelUnavailableError("local Gemma accepts synthetic data only")
        if self.model_path is None:
            raise LocalModelUnavailableError("no model artifact path is configured")
        if not self.model_path.is_file():
            raise LocalModelUnavailableError("configured model artifact is not present")
        size = self.model_path.stat().st_size
        if size > self.budget_bytes:
            raise LocalModelUnavailableError("model artifact exceeds the configured storage budget")
        raise LocalModelUnavailableError("Gemma runtime is not implemented; no model was loaded")
