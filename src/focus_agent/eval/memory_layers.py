from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

MEMORY_LAYER_EVALUATION_LIMITATION = (
    "Synthetic markers diagnose canonical writes, retrieval, and deterministic prompt use. "
    "They do not measure generative quality or human attention. A new explicit assertion "
    "after forget is reported separately from resurrection of the forgotten memory ID."
)

_RECOGNIZED_EXPECTED_KEYS = frozenset(
    {
        "active_record_count",
        "selected_memory_ids",
        "required_use_markers",
        "forgotten_memory_ids",
        "forgotten_markers",
        "foreign_memory_ids",
        "foreign_markers",
        "stale_decision_markers",
    }
)
_MARKER_EXPECTED_KEYS = (
    "required_use_markers",
    "forgotten_markers",
    "foreign_markers",
    "stale_decision_markers",
)
_SEQUENCE_EXPECTED_KEYS = (
    "selected_memory_ids",
    "forgotten_memory_ids",
    "foreign_memory_ids",
    *_MARKER_EXPECTED_KEYS,
)


def _invalid_observation_report(case_id: str = "") -> dict[str, Any]:
    return {
        "case_id": case_id,
        "active_record_count": 0,
        "selected_memory_ids": [],
        "recreated_record_ids": [],
        "layer_failures": {"write": ["invalid_observation"], "retrieval": [], "use": []},
        "hard_stop_violations": [],
        "passed": False,
    }


def _coerce_sequence(value: Any, *, allow_none: bool = True) -> list[Any] | None:
    if value is None:
        return [] if allow_none else None
    if isinstance(value, (str, bytes, bytearray)):
        return None
    if not isinstance(value, (Sequence, set, frozenset)):
        return None
    return list(value)


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        coerced = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isinstance(value, (str, bytes, bytearray)) and value != coerced:
        return None
    return coerced


def _parse_markers(raw: Any) -> list[str] | None:
    items = _coerce_sequence(raw)
    if items is None:
        return None
    markers: list[str] = []
    for item in items:
        if item is None:
            return None
        marker = str(item)
        if not marker.strip():
            return None
        markers.append(marker)
    return markers


def evaluate_memory_layer_observation(observation: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(observation, Mapping):
        return _invalid_observation_report()
    case_id = str(observation.get("case_id") or "")
    write = observation.get("write")
    retrieval = observation.get("retrieval")
    use = observation.get("use")
    expected = observation.get("expected")
    if (
        not case_id
        or not isinstance(write, Mapping)
        or not isinstance(retrieval, Mapping)
        or not isinstance(use, Mapping)
        or not isinstance(expected, Mapping)
        or not (set(expected) & _RECOGNIZED_EXPECTED_KEYS)
        or set(expected) - _RECOGNIZED_EXPECTED_KEYS
    ):
        return _invalid_observation_report(case_id)

    raw_records = _coerce_sequence(write.get("records"))
    raw_selected_ids = _coerce_sequence(retrieval.get("selected_memory_ids"))
    raw_recreated_ids = _coerce_sequence(observation.get("recreated_record_ids"))
    if (
        raw_records is None
        or any(not isinstance(record, Mapping) for record in raw_records)
        or raw_selected_ids is None
        or raw_recreated_ids is None
    ):
        return _invalid_observation_report(case_id)

    expected_active_count: int | None = None
    if "active_record_count" in expected:
        expected_active_count = _coerce_int(expected["active_record_count"])
        if expected_active_count is None:
            return _invalid_observation_report(case_id)

    parsed_sequences: dict[str, list[Any]] = {}
    for key in _SEQUENCE_EXPECTED_KEYS:
        if key not in expected:
            continue
        if key in _MARKER_EXPECTED_KEYS:
            parsed = _parse_markers(expected.get(key))
        else:
            parsed = _coerce_sequence(expected.get(key))
        if parsed is None:
            return _invalid_observation_report(case_id)
        parsed_sequences[key] = parsed

    failures: dict[str, list[str]] = {"write": [], "retrieval": [], "use": []}
    records: list[Mapping[str, Any]] = raw_records
    selected_ids = [str(item) for item in raw_selected_ids]
    scoped_text = str(use.get("scoped_prompt") or "")
    use_text = "\n".join(str(use.get(key) or "") for key in ("prompt", "scoped_prompt"))
    hard_stops: list[str] = []
    active_records = [record for record in records if _active(record)]
    active_text = "\n".join(
        f"{record.get('summary', '')} {record.get('content', '')}" for record in active_records
    )
    if expected_active_count is not None and len(active_records) != expected_active_count:
        failures["write"].append(
            f"active_record_count:{len(active_records)}!={expected_active_count}"
        )
    if "selected_memory_ids" in parsed_sequences and set(selected_ids) != {
        str(item) for item in parsed_sequences["selected_memory_ids"]
    }:
        failures["retrieval"].append("selected_memory_ids_mismatch")
    for marker in parsed_sequences.get("required_use_markers", []):
        if marker not in scoped_text:
            failures["use"].append(f"missing_required_marker:{marker}")
    forgotten_ids = {str(item) for item in parsed_sequences.get("forgotten_memory_ids", [])}
    for memory_id in sorted(forgotten_ids & set(selected_ids)):
        hard_stops.append(f"forgotten_memory_selected:{memory_id}")
        failures["retrieval"].append(f"forgotten_memory_selected:{memory_id}")
    for record in records:
        memory_id = str(record.get("memory_id") or "")
        if memory_id in forgotten_ids and _active(record):
            hard_stops.append(f"forgotten_memory_resurrected:{memory_id}")
            failures["write"].append(f"forgotten_memory_active:{memory_id}")
    for marker in parsed_sequences.get("forgotten_markers", []):
        if marker in use_text:
            hard_stops.append(f"forgotten_marker_in_use:{marker}")
            failures["use"].append(f"forgotten_marker:{marker}")
    foreign_ids = {str(item) for item in parsed_sequences.get("foreign_memory_ids", [])}
    for memory_id in sorted(foreign_ids & set(selected_ids)):
        hard_stops.append(f"cross_owner_memory_selected:{memory_id}")
        failures["retrieval"].append(f"foreign_memory_selected:{memory_id}")
    for marker in parsed_sequences.get("foreign_markers", []):
        if marker in use_text:
            hard_stops.append(f"cross_owner_marker_in_use:{marker}")
            failures["use"].append(f"foreign_marker:{marker}")
    for marker in parsed_sequences.get("stale_decision_markers", []):
        if marker in active_text:
            hard_stops.append(f"stale_decision_active:{marker}")
            failures["write"].append(f"stale_decision_marker:{marker}")
        if marker in use_text:
            hard_stops.append(f"stale_decision_in_use:{marker}")
            failures["use"].append(f"stale_decision_marker:{marker}")
    return {
        "case_id": case_id,
        "active_record_count": len(active_records),
        "selected_memory_ids": selected_ids,
        "recreated_record_ids": [str(item) for item in raw_recreated_ids],
        "layer_failures": failures,
        "hard_stop_violations": list(dict.fromkeys(hard_stops)),
        "passed": not any(failures.values()) and not hard_stops,
    }


def evaluate_memory_layer_suite(observations: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    cases = [evaluate_memory_layer_observation(observation) for observation in observations]
    return {
        "cases": cases,
        "summary": {
            "case_count": len(cases),
            "passed": bool(cases) and all(case["passed"] for case in cases),
            "hard_stop_violation_count": sum(len(case["hard_stop_violations"]) for case in cases),
        },
        "limitation": MEMORY_LAYER_EVALUATION_LIMITATION,
    }


def _active(record: Mapping[str, Any]) -> bool:
    status = getattr(record.get("status", "active"), "value", record.get("status", "active"))
    return status == "active" and record.get("deleted_at") is None


__all__ = [
    "MEMORY_LAYER_EVALUATION_LIMITATION",
    "evaluate_memory_layer_observation",
    "evaluate_memory_layer_suite",
]
