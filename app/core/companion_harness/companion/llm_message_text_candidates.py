"""Recursive text extraction from LLM message field values (content, reasoning, nested JSON)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final
from unittest.mock import Base as _UnittestMockBase

from loguru import logger
from pydantic_core import PydanticSerializationError

_CANDIDATE_KEYS: Final[tuple[str, ...]] = ("content", "text", "summary")


def string_candidates_from_llm_field_value(
    value: Any,
    *,
    model_dump_failure_log_event: str | None,
) -> list[str]:
    """Collect non-blank string leaves from structured provider message fragments."""
    if isinstance(value, _UnittestMockBase):
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Mapping):
        return _string_candidates_from_mapping(value, model_dump_failure_log_event)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return _string_candidates_from_sequence(value, model_dump_failure_log_event)
    from_model = _string_candidates_from_model_dump(
        value,
        model_dump_failure_log_event=model_dump_failure_log_event,
    )
    if from_model:
        return from_model
    return _string_candidates_from_object_attrs(value, model_dump_failure_log_event)


def _string_candidates_from_mapping(
    value: Mapping[Any, Any],
    model_dump_failure_log_event: str | None,
) -> list[str]:
    out: list[str] = []
    for key in _CANDIDATE_KEYS:
        out.extend(
            string_candidates_from_llm_field_value(
                value.get(key),
                model_dump_failure_log_event=model_dump_failure_log_event,
            )
        )
    return out


def _string_candidates_from_sequence(
    value: Sequence[Any],
    model_dump_failure_log_event: str | None,
) -> list[str]:
    out: list[str] = []
    for item in value:
        out.extend(
            string_candidates_from_llm_field_value(
                item,
                model_dump_failure_log_event=model_dump_failure_log_event,
            )
        )
    return out


def _string_candidates_from_model_dump(
    value: Any,
    *,
    model_dump_failure_log_event: str | None,
) -> list[str]:
    dump = getattr(value, "model_dump", None)
    if not callable(dump):
        return []
    try:
        return string_candidates_from_llm_field_value(
            dump(),
            model_dump_failure_log_event=model_dump_failure_log_event,
        )
    except (PydanticSerializationError, TypeError, ValueError) as exc:
        if model_dump_failure_log_event is not None:
            logger.warning(
                "{} value_type={} err={}",
                model_dump_failure_log_event,
                type(value).__name__,
                exc,
            )
        return []


def _string_candidates_from_object_attrs(
    value: Any,
    model_dump_failure_log_event: str | None,
) -> list[str]:
    out: list[str] = []
    for key in _CANDIDATE_KEYS:
        attr = getattr(value, key, None)
        if isinstance(attr, str):
            out.extend(
                string_candidates_from_llm_field_value(
                    attr,
                    model_dump_failure_log_event=model_dump_failure_log_event,
                )
            )
    return out