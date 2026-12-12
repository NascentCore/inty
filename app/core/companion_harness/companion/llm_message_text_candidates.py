"""Collect plain-text candidates from LLM message content or reasoning payloads.

Envelope parsers (proactive chat, dual-LLM branch, in-turn visible text) walk the same
nested provider shapes; this module centralizes that recursion with depth kept shallow.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final
from unittest.mock import Base as _UnittestMockBase

from loguru import logger
from pydantic_core import PydanticSerializationError

_STRING_CANDIDATE_KEYS: Final[tuple[str, ...]] = (
    "content",
    "text",
    "summary",
)


def message_field(message: Any, field_name: str) -> Any:
    if isinstance(message, Mapping):
        return message.get(field_name)
    return getattr(message, field_name, None)


def _string_candidates_from_mapping(
    value: Mapping[str, Any],
    *,
    model_dump_log_context: str,
) -> list[str]:
    out: list[str] = []
    for key in _STRING_CANDIDATE_KEYS:
        out.extend(
            string_candidates_from_llm_payload_value(
                value.get(key),
                model_dump_log_context=model_dump_log_context,
            )
        )
    return out


def _string_candidates_from_sequence(
    value: list[Any] | tuple[Any, ...],
    *,
    model_dump_log_context: str,
) -> list[str]:
    out: list[str] = []
    for item in value:
        out.extend(
            string_candidates_from_llm_payload_value(
                item,
                model_dump_log_context=model_dump_log_context,
            )
        )
    return out


def _string_candidates_from_model_dump(
    value: Any,
    *,
    model_dump_log_context: str,
) -> list[str]:
    dump = getattr(value, "model_dump", None)
    if not callable(dump):
        return []
    try:
        return string_candidates_from_llm_payload_value(
            dump(),
            model_dump_log_context=model_dump_log_context,
        )
    except (PydanticSerializationError, TypeError, ValueError) as exc:
        logger.warning(
            "{}_candidate_model_dump_failed value_type={} err={}",
            model_dump_log_context,
            type(value).__name__,
            exc,
        )
        return []


def _string_candidates_from_object_attrs(
    value: Any,
    *,
    model_dump_log_context: str,
) -> list[str]:
    out: list[str] = []
    for key in _STRING_CANDIDATE_KEYS:
        attr = getattr(value, key, None)
        if isinstance(attr, str):
            out.extend(
                string_candidates_from_llm_payload_value(
                    attr,
                    model_dump_log_context=model_dump_log_context,
                )
            )
    return out


def string_candidates_from_llm_payload_value(
    value: Any,
    *,
    model_dump_log_context: str,
) -> list[str]:
    if isinstance(value, _UnittestMockBase):
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Mapping):
        return _string_candidates_from_mapping(
            value,
            model_dump_log_context=model_dump_log_context,
        )
    if isinstance(value, (list, tuple)):
        return _string_candidates_from_sequence(
            value,
            model_dump_log_context=model_dump_log_context,
        )
    from_model = _string_candidates_from_model_dump(
        value,
        model_dump_log_context=model_dump_log_context,
    )
    if from_model:
        return from_model
    from_attrs = _string_candidates_from_object_attrs(
        value,
        model_dump_log_context=model_dump_log_context,
    )
    if from_attrs:
        return from_attrs
    return []


def llm_message_content_and_reasoning_candidate_texts(
    message: Any,
    *,
    model_dump_log_context: str,
) -> list[str]:
    """Flatten content and reasoning side channels from one assistant message."""
    content_candidates = string_candidates_from_llm_payload_value(
        message_field(message, "content"),
        model_dump_log_context=model_dump_log_context,
    )
    reasoning_candidates = [
        *string_candidates_from_llm_payload_value(
            message_field(message, "reasoning"),
            model_dump_log_context=model_dump_log_context,
        ),
        *string_candidates_from_llm_payload_value(
            message_field(message, "reasoning_details"),
            model_dump_log_context=model_dump_log_context,
        ),
    ]
    return [*content_candidates, *reasoning_candidates]