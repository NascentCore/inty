"""Monolog and REPL-prototype inner-tick wait helpers (poll chunk + min gap).

``AUTONOMY`` reuses the same wait gate as monolog but throttles via
``ScopeInnerTickState`` on the scope worker (#3255).

WebSocket **proactive chat rhythm** lives in ``proactive_chat.py``;
the unified WS worker fires proactive / scheduled
on ``agent.companion_harness.inner_tick.proactive_chat.poll_seconds``.

See ``docs/imate/companion_harness/DESIGN.md`` for scheduling semantics and transport boundaries.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass

from app.core.companion_harness.memory.memory_store import MemoryStore
from app.core.companion_harness.memory.memory_store_path_constants import (
    TRANSCRIPT_JSONL_REL,
)
from .models import (
    ChatMessage,
    load_context_meta,
    TranscriptProjection,
    load_transcript_projection_from_store,
    transcript_without_trailing_presence_signals,
)

_DISABLED_INNER_TICK_WAIT_SEC = 86400.0 * 365.0

_INNER_TICK_BLOCKED_MAX_SLEEP_SEC = 60.0

_DEFAULT_INNER_TICK_SEC = 90.0
_DEFAULT_MIN_GAP_SEC = 120.0
_DEFAULT_MIN_TRANSCRIPT_MSGS = 2


@dataclass(frozen=True)
class InnerTickScheduleOverrides:
    """Optional production overrides; when set, each field wins over ``INTY_V2_PROTO_*`` env."""

    enabled: bool | None = None
    min_gap_seconds: float | None = None
    poll_seconds: float | None = None
    min_transcript_msgs: int | None = None


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return float(str(raw).strip())


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return int(str(raw).strip())


def inner_tick_enabled_from_env() -> bool:
    raw = os.environ.get("INTY_V2_PROTO_INNER_TICK_ENABLED")
    if raw is None or not str(raw).strip():
        return True
    s = str(raw).strip().lower()
    if s in ("0", "false", "no", "off"):
        return False
    return True


def inner_tick_poll_seconds() -> float:
    return _env_float("INTY_V2_PROTO_INNER_TICK_SEC", _DEFAULT_INNER_TICK_SEC)


def inner_tick_min_gap_seconds() -> float:
    return _env_float(
        "INTY_V2_PROTO_INNER_TICK_MIN_GAP_SEC", _DEFAULT_MIN_GAP_SEC
    )


def _monolog_transcript_messages(store: MemoryStore) -> list[ChatMessage]:
    """``transcript.jsonl`` rows with trailing presence user lines stripped (monolog gate view)."""
    return transcript_without_trailing_presence_signals(
        load_transcript_projection_from_store(
            store, TRANSCRIPT_JSONL_REL, TranscriptProjection.USER_VISIBLE
        )
    )


def monolog_transcript_line_count(store: MemoryStore) -> int:
    """Line count for ``transcript.jsonl`` (presence tail stripped), for monolog skip."""
    return len(_monolog_transcript_messages(store))


def transcript_tail_message_uuid(store: MemoryStore) -> str | None:
    """``uuid`` of the last ``transcript.jsonl`` row in the monolog gate view.

    Monolog turns persist to ``transcript_inner_tick.jsonl``
    (TODO(rename-memory-doc): ``transcript_inner_tick_monolog.jsonl``); this reflects main-track — #3817
    state only (same source as ``next_inner_tick_wait_seconds``).
    """
    msgs = _monolog_transcript_messages(store)
    if not msgs:
        return None
    tail_uuid = msgs[-1].uuid
    if tail_uuid is None or not str(tail_uuid).strip():
        return None
    return str(tail_uuid).strip()


def _inner_tick_schedule_globally_enabled(
    overrides: InnerTickScheduleOverrides | None,
) -> bool:
    enabled = inner_tick_enabled_from_env()
    if overrides is not None and overrides.enabled is not None:
        enabled = overrides.enabled
    return enabled


def _inner_tick_wait_after_min_gap(
    *,
    last_inner_fire_monotonic: float | None,
    now: float,
    min_gap: float,
    poll: float,
) -> float:
    if last_inner_fire_monotonic is None:
        return 0.0
    elapsed = now - last_inner_fire_monotonic
    remain = min_gap - elapsed
    if remain <= 0.0:
        return 0.0
    return min(remain, poll)


def _inner_tick_blocked_poll_wait(poll: float) -> float:
    """Sleep cap when transcript is too short or the last row is not assistant."""
    return min(_INNER_TICK_BLOCKED_MAX_SLEEP_SEC, poll)


def _inner_tick_effective_min_transcript_lines(
    overrides: InnerTickScheduleOverrides | None,
) -> int:
    if overrides is not None and overrides.min_transcript_msgs is not None:
        return overrides.min_transcript_msgs
    return _env_int(
        "INTY_V2_PROTO_INNER_TICK_MIN_TRANSCRIPT_MSGS",
        _DEFAULT_MIN_TRANSCRIPT_MSGS,
    )


def _inner_tick_effective_poll_seconds(
    overrides: InnerTickScheduleOverrides | None,
) -> float:
    poll = inner_tick_poll_seconds()
    if overrides is not None and overrides.poll_seconds is not None:
        poll = overrides.poll_seconds
    return poll


def _inner_tick_effective_min_gap_seconds(
    overrides: InnerTickScheduleOverrides | None,
) -> float:
    min_gap = inner_tick_min_gap_seconds()
    if overrides is not None and overrides.min_gap_seconds is not None:
        min_gap = overrides.min_gap_seconds
    return min_gap


def _inner_tick_transcript_growth_stalled(
    *,
    line_count: int,
    last_monolog_transcript_line_count: int | None,
) -> bool:
    if last_monolog_transcript_line_count is None:
        return False
    return line_count <= last_monolog_transcript_line_count


def _inner_tick_disabled_wait_seconds_or_none(
    store: MemoryStore,
    *,
    overrides: InnerTickScheduleOverrides | None,
    last_monolog_transcript_line_count: int | None,
    msgs: list[ChatMessage],
) -> float | None:
    """Return disabled wait when scheduling gates block inner tick; else ``None`` to continue."""
    if not _inner_tick_schedule_globally_enabled(overrides):
        return _DISABLED_INNER_TICK_WAIT_SEC
    if not load_context_meta(
        store=store
    ).workspace_bootstrap_user_interactive_completed:
        return _DISABLED_INNER_TICK_WAIT_SEC
    line_count = len(msgs)
    if _inner_tick_transcript_growth_stalled(
        line_count=line_count,
        last_monolog_transcript_line_count=last_monolog_transcript_line_count,
    ):
        return _DISABLED_INNER_TICK_WAIT_SEC
    return None


def next_inner_tick_wait_seconds(
    store: MemoryStore,
    *,
    last_inner_fire_monotonic: float | None,
    last_monolog_transcript_line_count: int | None,
    now_monotonic: float | None = None,
    overrides: InnerTickScheduleOverrides | None = None,
) -> float:
    now = now_monotonic if now_monotonic is not None else time.monotonic()
    msgs = _monolog_transcript_messages(store)
    disabled_wait = _inner_tick_disabled_wait_seconds_or_none(
        store,
        overrides=overrides,
        last_monolog_transcript_line_count=last_monolog_transcript_line_count,
        msgs=msgs,
    )
    if disabled_wait is not None:
        return disabled_wait

    line_count = len(msgs)
    min_lines = _inner_tick_effective_min_transcript_lines(overrides)
    poll = _inner_tick_effective_poll_seconds(overrides)
    blocked_sleep = _inner_tick_blocked_poll_wait(poll)
    if line_count < min_lines:
        return blocked_sleep

    if not msgs or msgs[-1].role != "assistant":
        return blocked_sleep

    min_gap = _inner_tick_effective_min_gap_seconds(overrides)

    return _inner_tick_wait_after_min_gap(
        last_inner_fire_monotonic=last_inner_fire_monotonic,
        now=now,
        min_gap=min_gap,
        poll=poll,
    )
