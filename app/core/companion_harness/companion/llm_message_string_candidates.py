"""Collect string payload candidates from LLM chat completion message fields.

Shared by dual-LLM envelope parsing, proactive envelope parsing, and in-turn
visible-text resolution so nested content / reasoning shapes stay consistent.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from unittest.mock import Base as _UnittestMockBase

from loguru import logger
from pydantic_core import PydanticSerializationError

_NESTED_PAYLOAD_KEYS = ("content", "text", "summary")


def llm_message_field(message: Any, field_name: str) -> Any:
    """Read one attribute or mapping key from an OpenAI-style message object."""
    if isinstance(message, Mapping):
        return message.get(field_name)
    return getattr(message, field_name, None)


def _string_candidates_from_mapping(
    value: Mapping[str, Any],
    *,
    model_dump_log_label: str,
) -> list[str]:
    out: list[str] = []
    for key in _NESTED_PAYLOAD_KEYS:
        out.extend(
            string_candidates_from_llm_payload_value(
                value.get(key),
                model_dump_log_label=model_dump_log_label,
            )
        )
    return out


def _string_candidates_from_sequence(
    value: list[Any] | tuple[Any, ...],
    *,
    model_dump_log_label: str,
) -> list[str]:
    out: list[str] = []
    for item in value:
        out.extend(
            string_candidates_from_llm_payload_value(
                item,
                model_dump_log_label=model_dump_log_label,
            )
        )
    return out


def _string_candidates_from_model_dump(
    value: Any,
    *,
    model_dump_log_label: str,
) -> list[str]:
    dump = getattr(value, "model_dump", None)
    if not callable(dump):
        return []
    try:
        return string_candidates_from_llm_payload_value(
            dump(),
            model_dump_log_label=model_dump_log_label,
        )
    except (PydanticSerializationError, TypeError, ValueError) as exc:
        logger.warning(
            "{}_candidate_model_dump_failed value_type={} err={}",
            model_dump_log_label,
            type(value).__name__,
            exc,
        )
        return []


def _string_candidates_from_object_attrs(
    value: Any,
    *,
    model_dump_log_label: str,
) -> list[str]:
    out: list[str] = []
    for key in _NESTED_PAYLOAD_KEYS:
        attr = getattr(value, key, None)
        if isinstance(attr, str):
            out.extend(
                string_candidates_from_llm_payload_value(
                    attr,
                    model_dump_log_label=model_dump_log_label,
                )
            )
    return out


def string_candidates_from_llm_payload_value(
    value: Any,
    *,
    model_dump_log_label: str,
) -> list[str]:
    """Flatten nested provider content into non-blank string candidates."""
    if isinstance(value, _UnittestMockBase):
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Mapping):
        return _string_candidates_from_mapping(
            value,
            model_dump_log_label=model_dump_log_label,
        )
    if isinstance(value, (list, tuple)):
        return _string_candidates_from_sequence(
            value,
            model_dump_log_label=model_dump_log_label,
        )
    from_dump = _string_candidates_from_model_dump(
        value,
        model_dump_log_label=model_dump_log_label,
    )
    if from_dump:
        return from_dump
    return _string_candidates_from_object_attrs(
        value,
        model_dump_log_label=model_dump_log_label,
    )