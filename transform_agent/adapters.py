"""Adapters for the local reference fallback and a guarded provider placeholder."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Callable, Union

from .dsl import TransformError, parse_records


FallbackFunction = Callable[[Union[str, bytes], str], list[dict[str, Any]]]


class FallbackAdapter:
    def __init__(self, transform_fn: FallbackFunction):
        self._transform_fn = transform_fn

    def transform(self, payload: str | bytes, source_format: str) -> list[dict[str, Any]]:
        return self._transform_fn(payload, source_format)


def customer_reference_transform(
    payload: str | bytes, source_format: str
) -> list[dict[str, Any]]:
    """Small deterministic reference implementation used only as the demo fallback."""
    records = parse_records(payload, source_format)
    expected_fields = {"id", "full_name", "email", "joined", "amount", "state"}
    status_values = {"new", "qualified", "active", "inactive"}
    output = []
    for index, record in enumerate(records):
        if set(record) != expected_fields:
            raise TransformError(f"record {index} does not match fallback input fields")
        name, email, joined, status = (
            record["full_name"],
            record["email"],
            record["joined"],
            record["state"],
        )
        if not all(isinstance(value, str) for value in (name, email, joined, status)):
            raise TransformError(f"record {index} has invalid fallback field types")
        date_value = None
        for date_format in ("%Y-%m-%d", "%m/%d/%Y"):
            try:
                date_value = datetime.strptime(joined.strip(), date_format).date().isoformat()
                break
            except ValueError:
                continue
        if date_value is None:
            raise TransformError(f"record {index}.joined is not a supported date")
        try:
            amount = float(record["amount"])
        except (TypeError, ValueError) as exc:
            raise TransformError(f"record {index}.amount is not numeric") from exc
        if not 0 <= amount <= 1_000_000:
            raise TransformError(f"record {index}.amount is outside the allowed range")
        status = status.strip().lower()
        if status not in status_values:
            raise TransformError(f"record {index}.state has no fallback mapping")
        output.append(
            {
                "customer_id": str(record["id"]),
                "name": " ".join(name.split()),
                "email": " ".join(email.split()).lower(),
                "signup_date": date_value,
                "amount": amount,
                "status": status,
            }
        )
    return output


class ProviderUnavailableError(RuntimeError):
    """Raised because no external provider is configured in this MVP."""


class ExternalModelAdapter:
    """Budget/data guard for a future provider; deliberately has no network client."""

    def __init__(self, *, enabled: bool = False, budget_limit: float = 0.0):
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        if (
            isinstance(budget_limit, bool)
            or not isinstance(budget_limit, (int, float))
            or not math.isfinite(budget_limit)
            or budget_limit < 0
        ):
            raise ValueError("budget_limit must be a finite non-negative number")
        self.enabled = enabled
        self.budget_limit = budget_limit

    def complete(
        self,
        request: str,
        *,
        synthetic_only: bool,
        estimated_cost: float,
    ) -> str:
        del request
        if not self.enabled:
            raise ProviderUnavailableError("external provider is opt-in and disabled")
        if not synthetic_only:
            raise ProviderUnavailableError("external provider accepts synthetic data only")
        if (
            not isinstance(estimated_cost, (int, float))
            or isinstance(estimated_cost, bool)
            or not math.isfinite(estimated_cost)
            or estimated_cost < 0
            or estimated_cost > self.budget_limit
        ):
            raise ProviderUnavailableError("request exceeds the configured budget limit")
        raise ProviderUnavailableError("no provider connector is installed; no data was transmitted")
