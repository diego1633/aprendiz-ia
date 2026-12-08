"""Conservative synthesis of a declarative skill from paired synthetic records."""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any

from .dsl import MAX_FIELDS, MAX_RECORDS, TransformError, validate_skill_definition


DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d")


def synthesize_skill(
    examples: list[dict[str, Any]], *, skill_id: str, version: str
) -> dict[str, Any]:
    """Infer a small closed-DSL skill, rejecting ambiguous mappings."""
    if not isinstance(examples, list) or len(examples) < 2 or len(examples) > 100:
        raise TransformError("synthesis requires between 2 and 100 example pairs")
    if not isinstance(skill_id, str) or not skill_id or len(skill_id) > 128:
        raise TransformError("skill_id must be a non-empty string of at most 128 characters")
    if not isinstance(version, str) or not version or len(version) > 128:
        raise TransformError("version must be a non-empty string of at most 128 characters")

    input_records: list[dict[str, Any]] = []
    expected_records: list[dict[str, Any]] = []
    cases = []
    source_fields: list[str] | None = None
    target_fields: list[str] | None = None
    observed_record_count = 0
    for pair_index, pair in enumerate(examples):
        if not isinstance(pair, dict) or set(pair) != {"input", "expected"}:
            raise TransformError(f"example pair {pair_index} must contain input and expected")
        inputs, expected = pair["input"], pair["expected"]
        if (
            not isinstance(inputs, list)
            or not inputs
            or len(inputs) > MAX_RECORDS
            or not isinstance(expected, list)
            or len(expected) != len(inputs)
        ):
            raise TransformError(f"example pair {pair_index} must have matching non-empty record arrays")
        for record_index, (source, target) in enumerate(zip(inputs, expected)):
            observed_record_count += 1
            if observed_record_count > MAX_RECORDS:
                raise TransformError(f"synthesis exceeds the {MAX_RECORDS} observed record limit")
            if (
                not isinstance(source, dict)
                or not source
                or len(source) > MAX_FIELDS
                or not isinstance(target, dict)
                or not target
                or len(target) > MAX_FIELDS
            ):
                raise TransformError(
                    f"example {pair_index}, record {record_index} must contain bounded record objects"
                )
            if source_fields is None:
                source_fields = list(source)
                target_fields = list(target)
            if set(source) != set(source_fields) or set(target) != set(target_fields):
                raise TransformError("all examples must use consistent input and output fields")
            _validate_scalars(source, pair_index, record_index)
            _validate_scalars(target, pair_index, record_index)
            input_records.append(source)
            expected_records.append(target)
        cases.append(
            {
                "name": f"synthetic-pair-{pair_index + 1}",
                "format": "json",
                "input": json.dumps(inputs, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                "expected": expected,
            }
        )

    assert source_fields is not None and target_fields is not None
    if len(input_records) < 2:
        raise TransformError("synthesis requires at least two observed records")
    if len(source_fields) != len(target_fields):
        raise TransformError("synthesis requires one-to-one fields; adding or dropping fields is unsupported")

    assignments: list[tuple[str, str, list[dict[str, Any]]]] = []
    unresolved_targets = []
    used_sources: set[str] = set()
    for target_field in target_fields:
        candidates = []
        for source_field in source_fields:
            operation = _infer_operation(
                target_field,
                [record[source_field] for record in input_records],
                [record[target_field] for record in expected_records],
                allow_mapping=False,
            )
            if operation is not None:
                candidates.append((source_field, operation))
        same_name = [candidate for candidate in candidates if candidate[0] == target_field]
        if same_name:
            candidates = same_name
        if len(candidates) != 1:
            unresolved_targets.append(target_field)
            continue
        source_field, operations = candidates[0]
        if source_field in used_sources:
            unresolved_targets.append(target_field)
            continue
        used_sources.add(source_field)
        assignments.append((source_field, target_field, operations))

    remaining_sources = set(source_fields) - used_sources
    if unresolved_targets:
        if len(unresolved_targets) != 1 or len(remaining_sources) != 1:
            raise TransformError("ambiguous or unsupported field mapping; provide an explicit DSL skill")
        target_field = unresolved_targets[0]
        source_field = next(iter(remaining_sources))
        operation = _infer_operation(
            target_field,
            [record[source_field] for record in input_records],
            [record[target_field] for record in expected_records],
            allow_mapping=True,
        )
        if operation is None:
            raise TransformError(f"cannot infer a supported transformation for output field {target_field}")
        assignments.append((source_field, target_field, operation))
        used_sources.add(source_field)

    if used_sources != set(source_fields):
        raise TransformError("synthesis requires every input field to map to an output field")
    if any(
        source != target and target in source_fields
        for source, target, _ in assignments
    ):
        raise TransformError("rename collisions are ambiguous and cannot be synthesized safely")

    operations: list[dict[str, Any]] = []
    for source, target, _ in assignments:
        if source != target:
            operations.append({"op": "rename", "from": source, "to": target})
    for _, target, field_operations in assignments:
        for operation in field_operations:
            operation = dict(operation)
            if operation["op"] != "rename":
                operation["field"] = target
            operations.append(operation)

    output_schema = {
        field: _infer_output_type([record[field] for record in expected_records], field)
        for field in target_fields
    }
    skill = {
        "id": skill_id,
        "version": version,
        "source": "synthetic-paired-examples",
        "contract": {
            "allowed_input_fields": source_fields,
            "output_schema": output_schema,
        },
        "operations": operations,
        "development_cases": cases,
    }
    validate_skill_definition(skill)
    return skill


def _infer_operation(
    target_field: str,
    sources: list[Any],
    targets: list[Any],
    *,
    allow_mapping: bool,
) -> list[dict[str, Any]] | None:
    if all(_same_value(source, target) for source, target in zip(sources, targets)):
        return []

    if all(isinstance(source, str) and isinstance(target, str) for source, target in zip(sources, targets)):
        for lower in (False, True):
            if all(_normalize(source, lower) == target for source, target in zip(sources, targets)):
                return [{"op": "normalize_text", "field": target_field, "lower": lower}]

        formats = [
            date_format
            for date_format in DATE_FORMATS
            if all(_parse_date(source, date_format) == target for source, target in zip(sources, targets))
        ]
        if formats:
            return [
                {
                    "op": "parse_date",
                    "field": target_field,
                    "formats": formats,
                }
            ]

    if all(
        _is_number(target) and not isinstance(source, bool) and isinstance(source, (str, int, float))
        for source, target in zip(sources, targets)
    ):
        try:
            if all(float(source) == target for source, target in zip(sources, targets)):
                if all(_is_number(source) for source in sources):
                    return []
                return [{"op": "cast_number", "field": target_field}]
        except (ValueError, OverflowError):
            pass

    if not allow_mapping:
        return None

    mapping: dict[str, Any] = {}
    for source, target in zip(sources, targets):
        if not isinstance(target, (str, int, float, bool)) or isinstance(target, float) and not math.isfinite(target):
            return None
        key = _mapping_key(source)
        if key in mapping and not _same_value(mapping[key], target):
            return None
        mapping[key] = target
    if len(mapping) == len(set(_mapping_key(source) for source in sources)):
        return [{"op": "mapping", "field": target_field, "values": mapping}]
    return None


def _validate_scalars(record: dict[str, Any], pair_index: int, record_index: int) -> None:
    for key, value in record.items():
        if not isinstance(key, str) or not key or len(key) > 256:
            raise TransformError(f"example {pair_index}, record {record_index} has an invalid field name")
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise TransformError(f"example {pair_index}, record {record_index}.{key} must be scalar")
        if isinstance(value, (int, float)):
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                raise TransformError(f"example {pair_index}, record {record_index}.{key} must be finite")
        if isinstance(value, str) and len(value) > 10_000:
            raise TransformError(f"example {pair_index}, record {record_index}.{key} is too long")


def _same_value(left: Any, right: Any) -> bool:
    return type(left) is type(right) and left == right


def _normalize(value: str, lower: bool) -> str:
    normalized = " ".join(value.split())
    return normalized.lower() if lower else normalized


def _parse_date(value: str, date_format: str) -> str | None:
    try:
        return datetime.strptime(value.strip(), date_format).date().isoformat()
    except ValueError:
        return None


def _mapping_key(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else str(value)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _infer_output_type(values: list[Any], field: str) -> str:
    if all(isinstance(value, str) for value in values):
        if all(_parse_date(value, "%Y-%m-%d") == value for value in values):
            return "date"
        return "string"
    if all(_is_number(value) for value in values):
        return "number"
    raise TransformError(f"output field {field} has inconsistent or unsupported types")
