"""Resolve user-visible assistant text from one in-turn sync tool-loop message."""

from __future__ import annotations

from typing import Any

from app.core.companion_harness.companion.dual_llm_chat_branch_envelope import (
    parse_dual_llm_chat_envelope_json,
)
from app.core.companion_harness.companion.llm_message_string_candidates import (
    llm_message_field,
    string_candidates_from_llm_payload_value,
)
from app.core.companion_harness.companion.models import user_visible_assistant_text


def _in_turn_string_candidates(value: Any) -> list[str]:
    return string_candidates_from_llm_payload_value(
        value,
        model_dump_log_label="in_turn_visible",
    )


def _assistant_message_candidate_texts(message: Any) -> list[str]:
    content_candidates = _in_turn_string_candidates(
        llm_message_field(message, "content")
    )
    reasoning_candidates = [
        *_in_turn_string_candidates(llm_message_field(message, "reasoning")),
        *_in_turn_string_candidates(
            llm_message_field(message, "reasoning_details")
        ),
    ]
    return [*content_candidates, *reasoning_candidates]


def _visible_from_candidate_raw(raw: str) -> str | None:
    envelope = parse_dual_llm_chat_envelope_json(raw)
    if envelope is not None:
        return user_visible_assistant_text(envelope.user_facing_reply)
    return user_visible_assistant_text(raw)


def resolve_in_turn_assistant_visible_text(message: Any) -> str | None:
    """Return non-blank user-visible line for one in-turn assistant message, or None."""
    for raw in _assistant_message_candidate_texts(message):
        visible = _visible_from_candidate_raw(raw)
        if visible is not None:
            return visible
    return None
