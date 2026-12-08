"""Collect string candidates from OpenAI-style chat message content and reasoning shapes.

Envelope parsers (dual-LLM, proactive, in-turn visible text) share the same walk over
``content``, provider ``reasoning`` blocks, and nested structured fragments.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from unittest.mock import Base as _UnittestMockBase

from loguru import logger
from pydantic_core import PydanticSerializationError

_CANDIDATE_TEXT_KEYS = ("content", "text", "summary")


def openai_message_field(message: Any, field_name: str) -> Any:
    """Read one field from a chat completion message mapping or SDK object."""
    if isinstance(message, Mapping):
        return message.get(field_name)
    return getattr(message, field_name, None)


def _string_candidates_from_model_dump(value: Any) -> list[str]:
    dump = getattr(value, "model_dump", None)
    if not callable(dump):
        return []
    try:
        return string_candidates_from_openai_message_value(dump())
    except (PydanticSerializationError, TypeError, ValueError) as exc:
        logger.warning(
            "openai_message_string_candidates model_dump failed value_type={} err={}",
            type(value).__name__,
            exc,
        )
        return []


def _string_candidates_from_object_attributes(value: Any) -> list[str]:
    out: list[str] = []
    for key in _CANDIDATE_TEXT_KEYS:
        attr = getattr(value, key, None)
        if isinstance(attr, str):
            out.extend(string_candidates_from_openai_message_value(attr))
    return out


def string_candidates_from_openai_message_value(value: Any) -> list[str]:
    """Return non-blank string leaves from nested message payload fragments."""
    if isinstance(value, _UnittestMockBase):
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Mapping):
        out: list[str] = []
        for key in _CANDIDATE_TEXT_KEYS:
            out.extend(
                string_candidates_from_openai_message_value(value.get(key))
            )
        return out
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(string_candidates_from_openai_message_value(item))
        return out
    from_dump = _string_candidates_from_model_dump(value)
    if from_dump:
        return from_dump
    from_attrs = _string_candidates_from_object_attributes(value)
    if from_attrs:
        return from_attrs
    return []


def openai_assistant_message_candidate_texts(message: Any) -> list[str]:
    """Ordered raw text candidates from assistant ``content`` and reasoning side channels."""
    content_candidates = string_candidates_from_openai_message_value(
        openai_message_field(message, "content")
    )
    reasoning_candidates = [
        *string_candidates_from_openai_message_value(
            openai_message_field(message, "reasoning")
        ),
        *string_candidates_from_openai_message_value(
            openai_message_field(message, "reasoning_details")
        ),
    ]
    return [*content_candidates, *reasoning_candidates]