"""Recursively collect plain-text candidates from LLM message content shapes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from unittest.mock import Base as _UnittestMockBase

from loguru import logger
from pydantic_core import PydanticSerializationError

_MESSAGE_TEXT_CANDIDATE_KEYS: tuple[str, ...] = ("content", "text", "summary")


def _string_candidates_from_mapping(
    value: Mapping[Any, Any],
    *,
    model_dump_failure_log: str,
) -> list[str]:
    out: list[str] = []
    for key in _MESSAGE_TEXT_CANDIDATE_KEYS:
        out.extend(
            message_string_candidates_from_value(
                value.get(key),
                model_dump_failure_log=model_dump_failure_log,
            )
        )
    return out


def _string_candidates_from_sequence(
    value: list[Any] | tuple[Any, ...],
    *,
    model_dump_failure_log: str,
) -> list[str]:
    out: list[str] = []
    for item in value:
        out.extend(
            message_string_candidates_from_value(
                item,
                model_dump_failure_log=model_dump_failure_log,
            )
        )
    return out


def _string_candidates_from_model_dump(
    value: Any,
    *,
    model_dump_failure_log: str,
) -> list[str]:
    dump = getattr(value, "model_dump", None)
    if not callable(dump):
        return []
    try:
        return message_string_candidates_from_value(
            dump(),
            model_dump_failure_log=model_dump_failure_log,
        )
    except (PydanticSerializationError, TypeError, ValueError) as exc:
        logger.warning(
            "{} value_type={} err={}",
            model_dump_failure_log,
            type(value).__name__,
            exc,
        )
        return []


def _string_candidates_from_object_attrs(
    value: Any,
    *,
    model_dump_failure_log: str,
) -> list[str]:
    out: list[str] = []
    for key in _MESSAGE_TEXT_CANDIDATE_KEYS:
        attr = getattr(value, key, None)
        if isinstance(attr, str):
            out.extend(
                message_string_candidates_from_value(
                    attr,
                    model_dump_failure_log=model_dump_failure_log,
                )
            )
    return out


def message_string_candidates_from_value(
    value: Any,
    *,
    model_dump_failure_log: str,
) -> list[str]:
    """Flatten nested message payloads into stripped string candidates (may be empty)."""
    if isinstance(value, _UnittestMockBase):
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Mapping):
        return _string_candidates_from_mapping(
            value,
            model_dump_failure_log=model_dump_failure_log,
        )
    if isinstance(value, (list, tuple)):
        return _string_candidates_from_sequence(
            value,
            model_dump_failure_log=model_dump_failure_log,
        )
    from_dump = _string_candidates_from_model_dump(
        value,
        model_dump_failure_log=model_dump_failure_log,
    )
    if from_dump:
        return from_dump
    from_attrs = _string_candidates_from_object_attrs(
        value,
        model_dump_failure_log=model_dump_failure_log,
    )
    if from_attrs:
        return from_attrs
    return []