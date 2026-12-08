"""Closed, bounded interpreter for declarative record transformations."""

from __future__ import annotations

import csv
import io
import json
import math
from datetime import datetime
from itertools import islice
from typing import Any


MAX_INPUT_BYTES = 1_000_000
MAX_RECORDS = 1_000
MAX_FIELDS = 64
MAX_CELL_LENGTH = 10_000
MAX_OPERATIONS = 100
MAX_SKILL_BYTES = 262_144


class TransformError(ValueError):
    """Base error for invalid inputs, contracts, or skill operations."""


class UnsupportedOperationError(TransformError):
    """Raised when a skill asks for an operation outside the DSL."""


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise TransformError(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def parse_records(payload: str | bytes, source_format: str) -> list[dict[str, Any]]:
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    if not isinstance(raw, bytes) or len(raw) > MAX_INPUT_BYTES:
        raise TransformError("input exceeds the 1 MB limit")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TransformError("input must be UTF-8") from exc

    if source_format == "json":
        try:
            data = json.loads(text, object_pairs_hook=unique_json_object)
        except TransformError:
            raise
        except (json.JSONDecodeError, RecursionError) as exc:
            raise TransformError("invalid JSON input") from exc
        if not isinstance(data, list):
            raise TransformError("JSON input must be an array of records")
        records = data
    elif source_format == "csv":
        try:
            reader = csv.DictReader(io.StringIO(text, newline=""))
            headers = reader.fieldnames
            if not headers or len(headers) > MAX_FIELDS:
                raise TransformError("CSV input must contain a bounded header")
            if len(headers) != len(set(headers)) or any(not h for h in headers):
                raise TransformError("CSV headers must be non-empty and unique")
            records = list(islice(reader, MAX_RECORDS + 1))
        except csv.Error as exc:
            raise TransformError("invalid CSV input") from exc
        if not records or not records[0]:
            raise TransformError("CSV input must contain a header and records")
        if any(None in record or None in record.values() for record in records):
            raise TransformError("CSV rows must have the same number of columns as the header")
    else:
        raise TransformError(f"unsupported input format: {source_format}")

    if len(records) > MAX_RECORDS:
        raise TransformError(f"input exceeds the {MAX_RECORDS} record limit")
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise TransformError(f"record {index} must be an object")
        if not record or len(record) > MAX_FIELDS:
            raise TransformError(f"record {index} has an invalid number of fields")
        for key, value in record.items():
            if not isinstance(key, str) or not key or len(key) > 256:
                raise TransformError(f"record {index} has an invalid field name")
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise TransformError(f"record {index}.{key} has an unsupported value type")
            if isinstance(value, str) and len(value) > MAX_CELL_LENGTH:
                raise TransformError(f"record {index}.{key} exceeds the cell limit")
            if isinstance(value, (int, float)) and not _is_finite_number(value):
                raise TransformError(f"record {index}.{key} must be finite")
    return records


def validate_skill_definition(skill: dict[str, Any]) -> None:
    if not isinstance(skill, dict):
        raise TransformError("skill definition must be an object")
    try:
        serialized = json.dumps(skill, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise TransformError("skill definition must contain only finite JSON values") from exc
    if len(serialized) > MAX_SKILL_BYTES:
        raise TransformError(f"skill definition exceeds the {MAX_SKILL_BYTES}-byte limit")
    contract = skill.get("contract")
    operations = skill.get("operations")
    if not isinstance(contract, dict) or not isinstance(operations, list):
        raise TransformError("skill must define a contract and operations")
    if len(operations) > MAX_OPERATIONS:
        raise TransformError(f"skill exceeds the {MAX_OPERATIONS} operation limit")

    input_fields = contract.get("allowed_input_fields")
    output_schema = contract.get("output_schema")
    if (
        not isinstance(input_fields, list)
        or not input_fields
        or not all(
            isinstance(field, str) and field and len(field) <= 256
            for field in input_fields
        )
        or len(input_fields) > MAX_FIELDS
        or len(input_fields) != len(set(input_fields))
    ):
        raise TransformError("contract has invalid allowed_input_fields")
    if (
        not isinstance(output_schema, dict)
        or not output_schema
        or len(output_schema) > MAX_FIELDS
        or any(not isinstance(field, str) or not field or len(field) > 256 for field in output_schema)
    ):
        raise TransformError("contract has invalid output_schema")
    if any(
        not isinstance(field_type, str)
        or field_type not in {"string", "number", "date"}
        for field_type in output_schema.values()
    ):
        raise TransformError("contract output types must be string, number, or date")
    for operation in operations:
        _validate_operation(operation)


def transform(
    payload: str | bytes,
    source_format: str,
    skill: dict[str, Any],
) -> list[dict[str, Any]]:
    return PreparedSkill(skill).transform(payload, source_format)


class PreparedSkill:
    """Validated snapshot reused across repeated local transforms."""

    def __init__(self, skill: dict[str, Any]):
        validate_skill_definition(skill)
        contract = skill["contract"]
        self._allowed_fields = frozenset(contract["allowed_input_fields"])
        self._output_schema = dict(contract["output_schema"])
        self._output_schema_items = tuple(
            (field, field_type)
            for field, field_type in contract["output_schema"].items()
        )
        self._output_fields = frozenset(contract["output_schema"])
        self._operations = tuple(
            _compile_operation(operation)
            for operation in skill["operations"]
        )
        self._record_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._record_cache_limit = 4096

    def transform(
        self, payload: str | bytes, source_format: str
    ) -> list[dict[str, Any]]:
        records = parse_records(payload, source_format)
        result: list[dict[str, Any]] = []

        for index, record in enumerate(records):
            unexpected = set(record) - self._allowed_fields
            if unexpected:
                raise TransformError(
                    f"record {index} contains fields outside contract: {sorted(unexpected)}"
                )
            cache_key = tuple(sorted(record.items()))
            cached = self._record_cache.get(cache_key)
            if cached is not None:
                result.append(dict(cached))
                continue
            current = dict(record)
            for operation in self._operations:
                _apply_compiled_operation(current, operation, index)
            if set(current) != self._output_fields:
                missing = sorted(self._output_fields - set(current))
                extra = sorted(set(current) - self._output_fields)
                raise TransformError(
                    f"record {index} output schema mismatch; missing={missing}, extra={extra}"
                )
            _validate_output(current, self._output_schema_items, index)
            if len(self._record_cache) >= self._record_cache_limit:
                self._record_cache.clear()
            self._record_cache[cache_key] = dict(current)
            result.append(current)
        return result


def _validate_operation(operation: Any) -> None:
    if not isinstance(operation, dict) or not isinstance(operation.get("op"), str):
        raise TransformError("each operation must be an object with an op name")
    name = operation["op"]
    allowed_keys = {
        "rename": {"op", "from", "to"},
        "normalize_text": {"op", "field", "lower"},
        "cast_number": {"op", "field", "min", "max"},
        "parse_date": {"op", "field", "formats"},
        "mapping": {"op", "field", "values"},
        "validate_range": {"op", "field", "min", "max"},
    }
    if name not in allowed_keys:
        raise UnsupportedOperationError(f"unsupported operation: {name}")
    if set(operation) - allowed_keys[name]:
        raise TransformError(f"operation {name} has unknown parameters")
    if name == "rename":
        if not all(
            isinstance(operation.get(key), str)
            and operation[key]
            and len(operation[key]) <= 256
            for key in ("from", "to")
        ):
            raise TransformError("rename requires non-empty from and to fields")
    elif (
        not isinstance(operation.get("field"), str)
        or not operation["field"]
        or len(operation["field"]) > 256
    ):
        raise TransformError(f"{name} requires a field")
    if name == "normalize_text" and "lower" in operation and not isinstance(operation["lower"], bool):
        raise TransformError("normalize_text lower must be a boolean")
    if name == "parse_date":
        formats = operation.get("formats")
        if not isinstance(formats, list) or not formats or len(formats) > 8 or not all(
            isinstance(item, str) and item and len(item) <= 64 for item in formats
        ):
            raise TransformError("parse_date requires a non-empty list of formats")
    if name == "mapping":
        values = operation.get("values")
        if not isinstance(values, dict) or not values or len(values) > 256:
            raise TransformError("mapping requires a non-empty values object")
        if any(
            not isinstance(key, str)
            or not key
            or len(key) > 256
            or not isinstance(value, (str, int, float, bool))
            or isinstance(value, float) and not math.isfinite(value)
            for key, value in values.items()
        ):
            raise TransformError("mapping values must be scalar")
    if name in {"cast_number", "validate_range"}:
        lower, upper = operation.get("min"), operation.get("max")
        for bound in (lower, upper):
            if bound is not None and (
                isinstance(bound, bool)
                or not isinstance(bound, (int, float))
                or not _is_finite_number(bound)
            ):
                raise TransformError(f"{name} bounds must be finite numbers")
        if lower is not None and upper is not None and lower > upper:
            raise TransformError(f"{name} minimum cannot exceed maximum")


def _compile_operation(operation: dict[str, Any]) -> tuple[Any, ...]:
    name = operation["op"]
    if name == "rename":
        return (name, operation["from"], operation["to"])
    if name == "normalize_text":
        return (name, operation["field"], operation.get("lower", False))
    if name == "cast_number":
        return (name, operation["field"], operation.get("min"), operation.get("max"))
    if name == "parse_date":
        return (name, operation["field"], tuple(operation["formats"]))
    if name == "mapping":
        return (name, operation["field"], dict(operation["values"]))
    return (
        name,
        operation["field"],
        operation.get("min"),
        operation.get("max"),
    )


def _apply_compiled_operation(
    record: dict[str, Any],
    operation: tuple[Any, ...],
    index: int,
) -> None:
    name = operation[0]
    if name == "rename":
        source, target = operation[1], operation[2]
        if source not in record:
            raise TransformError(f"record {index} is missing rename source {source}")
        if target != source and target in record:
            raise TransformError(f"record {index} rename would overwrite {target}")
        record[target] = record.pop(source)
        return

    field = operation[1]
    if field not in record:
        raise TransformError(f"record {index} is missing field {field}")
    value = record[field]
    if name == "normalize_text":
        if not isinstance(value, str):
            raise TransformError(f"record {index}.{field} must be text")
        value = " ".join(value.split())
        record[field] = value.lower() if operation[2] else value
    elif name == "cast_number":
        if isinstance(value, bool):
            raise TransformError(f"record {index}.{field} cannot be parsed as a number")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise TransformError(f"record {index}.{field} cannot be parsed as a number") from exc
        if not math.isfinite(number):
            raise TransformError(f"record {index}.{field} must be finite")
        _check_compiled_range(number, operation[2], operation[3], index, field)
        record[field] = number
    elif name == "parse_date":
        if not isinstance(value, str):
            raise TransformError(f"record {index}.{field} must be a date string")
        parsed = _parse_declared_date(value, list(operation[2]))
        if parsed is None:
            raise TransformError(f"record {index}.{field} does not match an allowed date format")
        record[field] = parsed.isoformat()
    elif name == "mapping":
        key = str(value).strip().lower() if isinstance(value, str) else str(value)
        values = operation[2]
        if key not in values:
            raise TransformError(f"record {index}.{field} has no mapping for {key!r}")
        record[field] = values[key]
    elif name == "validate_range":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not _is_finite_number(value)
        ):
            raise TransformError(f"record {index}.{field} must be a finite number")
        _check_compiled_range(value, operation[2], operation[3], index, field)


def _check_compiled_range(
    value: float,
    lower: Any,
    upper: Any,
    index: int,
    field: str,
) -> None:
    if lower is not None and value < lower:
        raise TransformError(f"record {index}.{field} is below its minimum")
    if upper is not None and value > upper:
        raise TransformError(f"record {index}.{field} is above its maximum")


def _apply_operation(record: dict[str, Any], operation: dict[str, Any], index: int) -> None:
    name = operation["op"]
    if name == "rename":
        source, target = operation["from"], operation["to"]
        if source not in record:
            raise TransformError(f"record {index} is missing rename source {source}")
        if target != source and target in record:
            raise TransformError(f"record {index} rename would overwrite {target}")
        record[target] = record.pop(source)
        return

    field = operation["field"]
    if field not in record:
        raise TransformError(f"record {index} is missing field {field}")
    value = record[field]
    if name == "normalize_text":
        if not isinstance(value, str):
            raise TransformError(f"record {index}.{field} must be text")
        value = " ".join(value.split())
        record[field] = value.lower() if operation.get("lower", False) else value
    elif name == "cast_number":
        if isinstance(value, bool):
            raise TransformError(f"record {index}.{field} cannot be parsed as a number")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise TransformError(f"record {index}.{field} cannot be parsed as a number") from exc
        if not math.isfinite(number):
            raise TransformError(f"record {index}.{field} must be finite")
        _check_range(number, operation, index, field)
        record[field] = number
    elif name == "parse_date":
        if not isinstance(value, str):
            raise TransformError(f"record {index}.{field} must be a date string")
        parsed = _parse_declared_date(value, operation["formats"])
        if parsed is None:
            raise TransformError(f"record {index}.{field} does not match an allowed date format")
        record[field] = parsed.isoformat()
    elif name == "mapping":
        key = str(value).strip().lower() if isinstance(value, str) else str(value)
        values = operation["values"]
        if key not in values:
            raise TransformError(f"record {index}.{field} has no mapping for {key!r}")
        record[field] = values[key]
    elif name == "validate_range":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not _is_finite_number(value)
        ):
            raise TransformError(f"record {index}.{field} must be a finite number")
        _check_range(value, operation, index, field)


def _check_range(value: float, operation: dict[str, Any], index: int, field: str) -> None:
    if operation.get("min") is not None and value < operation["min"]:
        raise TransformError(f"record {index}.{field} is below its minimum")
    if operation.get("max") is not None and value > operation["max"]:
        raise TransformError(f"record {index}.{field} is above its maximum")


def _parse_declared_date(value: str, date_formats: list[str]):
    stripped = value.strip()
    for date_format in date_formats:
        if date_format == "%Y-%m-%d" and len(stripped) == 10:
            if stripped[4:5] == "-" and stripped[7:8] == "-":
                try:
                    return datetime(
                        int(stripped[:4]),
                        int(stripped[5:7]),
                        int(stripped[8:10]),
                    ).date()
                except (TypeError, ValueError):
                    continue
        elif date_format == "%m/%d/%Y" and len(stripped) == 10:
            if stripped[2:3] == "/" and stripped[5:6] == "/":
                try:
                    return datetime(
                        int(stripped[6:10]),
                        int(stripped[:2]),
                        int(stripped[3:5]),
                    ).date()
                except (TypeError, ValueError):
                    continue
        elif date_format == "%d/%m/%Y" and len(stripped) == 10:
            if stripped[2:3] == "/" and stripped[5:6] == "/":
                try:
                    return datetime(
                        int(stripped[6:10]),
                        int(stripped[3:5]),
                        int(stripped[:2]),
                    ).date()
                except (TypeError, ValueError):
                    continue
        elif date_format == "%Y/%m/%d" and len(stripped) == 10:
            if stripped[4:5] == "/" and stripped[7:8] == "/":
                try:
                    return datetime(
                        int(stripped[:4]),
                        int(stripped[5:7]),
                        int(stripped[8:10]),
                    ).date()
                except (TypeError, ValueError):
                    continue
        else:
            try:
                return datetime.strptime(stripped, date_format).date()
            except ValueError:
                continue
    return None


def _validate_output(record: dict[str, Any], schema: Any, index: int) -> None:
    items = schema.items() if isinstance(schema, dict) else schema
    for field, expected_type in items:
        value = record[field]
        if expected_type == "string":
            valid = isinstance(value, str)
        elif expected_type == "number":
            valid = (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and _is_finite_number(value)
            )
        else:
            valid = _is_iso_date(value)
        if not valid:
            raise TransformError(f"record {index}.{field} does not match output type {expected_type}")


def _is_iso_date(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if len(value) != 10 or value[4] != "-" or value[7] != "-":
        return False
    if not (value[:4].isdigit() and value[5:7].isdigit() and value[8:].isdigit()):
        return False
    try:
        datetime(int(value[:4]), int(value[5:7]), int(value[8:]))
        return True
    except (TypeError, ValueError):
        return False


def _is_finite_number(value: int | float) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
