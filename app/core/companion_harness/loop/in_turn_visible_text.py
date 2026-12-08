"""Resolve user-visible assistant text from one in-turn sync tool-loop message."""

from __future__ import annotations

from typing import Any

from app.core.companion_harness.companion.dual_llm_chat_branch_envelope import (
    parse_dual_llm_chat_envelope_json,
)
from app.core.companion_harness.companion.models import (
    user_visible_assistant_text,
)
from app.core.companion_harness.llm.openai_message_string_candidates import (
    openai_assistant_message_candidate_texts,
)


def _visible_from_candidate_raw(raw: str) -> str | None:
    envelope = parse_dual_llm_chat_envelope_json(raw)
    if envelope is not None:
        return user_visible_assistant_text(envelope.user_facing_reply)
    return user_visible_assistant_text(raw)


def resolve_in_turn_assistant_visible_text(message: Any) -> str | None:
    """Return non-blank user-visible line for one in-turn assistant message, or None."""
    for raw in openai_assistant_message_candidate_texts(message):
        visible = _visible_from_candidate_raw(raw)
        if visible is not None:
            return visible
    return None
