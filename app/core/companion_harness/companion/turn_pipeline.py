"""Stage contracts for preparing one production companion turn.

The runtime behavior still lives in ``turn._run_companion_turn_core``. This module names the
front half of that function as explicit stages so the production pipeline can
be split without changing WebSocket, MemoryStore, or tool-background behavior.

Loads transcript rows for the **conversation projection region**: verbatim window cap
(``transcript_for_llm_turn``), dreaming checkpoint trim, and inner-tick merge. Target:
projected transcript (not literal replay), anchored to dreaming cycle (#3376, #3714).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from loguru import logger

from app.core.config import (
    global_config_loaded_from_config_yaml as _global_config,
)
from app.schemas.implicit_signals import ImplicitSignalBundle

from .proactive_chat import (
    PROACTIVE_CHAT_SYNTHETIC_SYSTEM_MESSAGE,
    PROACTIVE_CHAT_TRANSCRIPT_USER_MARKER,
)
from .turn_tail_user import (
    TurnTailUserMessage,
    append_tail_user_messages_for_llm,
)
from app.core.companion_harness.memory.memory_store import MemoryStore
from app.core.companion_harness.memory.memory_store_scope import (
    DEFAULT_MEMORY_STORE_SCOPE_PATHS,
)
from app.core.companion_harness.prompting.bundle import PromptBundle
from .inner_tick_kind import inner_tick_kind_for_track, inner_tick_spec
from .models import (
    INNER_TICK_SYNTHETIC_USER_TEXT,
    TRANSCRIPT_WINDOW_MAX_MESSAGES,
    AssistantTurnSource,
    ChatMessage,
    CompanionTurnTrack,
    ContextMeta,
    InnerTickActivity,
    companion_turn_transcript_loaded_messages,
    load_context_meta,
    load_prompt_bundle,
    transcript_for_llm_turn,
)
from app.core.companion_harness.companion.runtime_channel import (
    TurnRuntimeContext,
)
from .dreaming import (
    apply_dreaming_checkpoint_to_prompt_rows,
    load_dreaming_state,
)
from .prompt_stack import (
    companion_tools_for_turn,
    companion_turn_tools_and_system_messages,
)
from app.core.companion_harness.memory.transcript_compaction import (
    CompactionConfig as TranscriptCompactionConfig,
    CompactionOutcome,
    ConversationCompactor,
    load_compaction_state_from_store,
    save_compaction_state_to_store,
    transcript_compaction_meta_from_outcome,
)
from .ai_private_prompt import AiPrivateThought
from .transcript_ai_private import (
    track_uses_ai_private_splice,
    transcript_window_to_llm_dialogue,
)
from .user_time_context_llm_slice import (
    build_companion_user_time_context_system_content,
)


@dataclass(frozen=True)
class CompanionTurnRuntimeFlags:
    """Input-normalization decisions made before loading companion state."""

    effective_user_text: str
    tick_proactive: bool
    inner_tick_turn: bool
    route_inner_activity: InnerTickActivity
    implicit_sign_on_turn: bool
    turn_type: AssistantTurnSource


@dataclass(frozen=True)
class CompanionTurnLoadedState:
    """MemoryStore state needed to assemble one LLM request."""

    context: ContextMeta
    bundle: PromptBundle
    loaded_transcript: list[ChatMessage]
    transcript_window: list[ChatMessage]
    window_cap: int
    rel_main_transcript: str
    rel_inner_tick_transcript: str
    compaction_turn_idx: int


@dataclass(frozen=True)
class _CompanionTurnTranscriptProjection:
    """Transcript rows and LLM window loaded for one companion turn track."""

    loaded_transcript: list[ChatMessage]
    transcript_window: list[ChatMessage]
    window_cap: int
    rel_main_transcript: str
    rel_inner_tick_transcript: str
    compaction_turn_idx: int


def _load_companion_turn_transcript_projection(
    store: MemoryStore,
    *,
    track: CompanionTurnTrack,
    transcript_llm_window_max_messages: int | None,
) -> _CompanionTurnTranscriptProjection:
    """Load conversation projection rows, cap, paths, and compaction turn index."""
    paths = DEFAULT_MEMORY_STORE_SCOPE_PATHS
    rel_main_tr = paths.transcript
    rel_inner_tr = paths.transcript_inner_tick
    loaded = companion_turn_transcript_loaded_messages(
        store,
        rel_main_transcript=rel_main_tr,
        rel_inner_tick_transcript=rel_inner_tr,
        track=track,
    )
    if inner_tick_kind_for_track(track) is None:
        loaded = apply_dreaming_checkpoint_to_prompt_rows(
            loaded, load_dreaming_state(store)
        )
    window_cap = (
        transcript_llm_window_max_messages
        if transcript_llm_window_max_messages is not None
        else TRANSCRIPT_WINDOW_MAX_MESSAGES
    )
    transcript = transcript_for_llm_turn(loaded, max_messages=window_cap)
    prior_user_turns = sum(1 for m in loaded if m.role == "user")
    return _CompanionTurnTranscriptProjection(
        loaded_transcript=loaded,
        transcript_window=transcript,
        window_cap=window_cap,
        rel_main_transcript=rel_main_tr,
        rel_inner_tick_transcript=rel_inner_tr,
        compaction_turn_idx=prior_user_turns + 1,
    )


@dataclass(frozen=True)
class CompanionTurnPromptPlan:
    """Prompt and tools selected for one companion turn."""

    tools_for_turn: list[dict[str, Any]]
    system_messages: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    transcript_compaction: dict[str, Any] | None = None


def _companion_turn_effective_user_text(
    *,
    user_text: str,
    inner_tick_turn: bool,
    tick_proactive: bool,
    tick_scheduled: bool,
) -> str:
    """Resolve transcript user text for one turn track before MemoryStore reads."""
    if tick_scheduled:
        assert (
            user_text.strip()
        ), "inner_tick_scheduled requires non-empty scheduled_user_text"
        return user_text
    if inner_tick_turn:
        return (
            PROACTIVE_CHAT_TRANSCRIPT_USER_MARKER
            if tick_proactive
            else INNER_TICK_SYNTHETIC_USER_TEXT
        )
    return user_text


def _assistant_turn_source_for_runtime_flags(
    *,
    inner_tick_turn: bool,
    implicit_sign_on_turn: bool,
) -> AssistantTurnSource:
    """Map inner-tick / greeting tracks to assistant transcript turn_type."""
    if inner_tick_turn:
        return "inner_tick"
    if implicit_sign_on_turn:
        return "greeting"
    return "chat"


def resolve_turn_runtime_flags(
    *,
    track: CompanionTurnTrack,
    user_text: str,
    implicit_signal_bundle: ImplicitSignalBundle | None,
) -> CompanionTurnRuntimeFlags:
    """Normalize user text and turn labels before MemoryStore reads."""
    kind = inner_tick_kind_for_track(track)
    inner_tick_turn = kind is not None
    route_inner_activity = (
        inner_tick_spec(kind).activity
        if kind is not None
        else InnerTickActivity.MONOLOG
    )
    tick_proactive = track == CompanionTurnTrack.INNER_TICK_PROACTIVE_CHAT
    tick_scheduled = track == CompanionTurnTrack.INNER_TICK_SCHEDULED
    implicit_sign_on_turn = (
        track == CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING
    )
    effective_user_text = _companion_turn_effective_user_text(
        user_text=user_text,
        inner_tick_turn=inner_tick_turn,
        tick_proactive=tick_proactive,
        tick_scheduled=tick_scheduled,
    )
    turn_type = _assistant_turn_source_for_runtime_flags(
        inner_tick_turn=inner_tick_turn,
        implicit_sign_on_turn=implicit_sign_on_turn,
    )
    return CompanionTurnRuntimeFlags(
        effective_user_text=effective_user_text,
        tick_proactive=tick_proactive,
        inner_tick_turn=inner_tick_turn,
        route_inner_activity=route_inner_activity,
        implicit_sign_on_turn=implicit_sign_on_turn,
        turn_type=turn_type,
    )


def _companion_user_time_context_system_for_llm(
    *,
    implicit_signal_bundle: ImplicitSignalBundle | None,
) -> str | None:
    """Optional ``## user-time-context`` system body from ``client_time``, or ``None``."""
    # TODO(#3391): Log timezone_source when enriching from USER.md / transcript fallback.
    # TODO(#3411): LangSmith acceptance — inspect agentic_companion_chat (not tool_background_*) for
    # ``## User's Local Time Context`` after USER.md has persisted IANA timezone.
    enabled = bool(
        _global_config.app.features.experimental_enable_chat_with_user_time_context
    )
    ctx = None
    if implicit_signal_bundle and implicit_signal_bundle.client_time:
        ctx = implicit_signal_bundle.client_time.model_dump(exclude_none=True)
    return build_companion_user_time_context_system_content(
        ctx, enabled=enabled
    )


def load_companion_turn_state(
    *,
    store: MemoryStore,
    track: CompanionTurnTrack,
    transcript_llm_window_max_messages: int | None,
) -> CompanionTurnLoadedState:
    """Load context, prompt bundle, and transcript head for one turn."""
    context = load_context_meta(store=store)
    bundle = load_prompt_bundle(store, meta=context)
    projection = _load_companion_turn_transcript_projection(
        store,
        track=track,
        transcript_llm_window_max_messages=transcript_llm_window_max_messages,
    )
    return CompanionTurnLoadedState(
        context=context,
        bundle=bundle,
        loaded_transcript=projection.loaded_transcript,
        transcript_window=projection.transcript_window,
        window_cap=projection.window_cap,
        rel_main_transcript=projection.rel_main_transcript,
        rel_inner_tick_transcript=projection.rel_inner_tick_transcript,
        compaction_turn_idx=projection.compaction_turn_idx,
    )


@dataclass(frozen=True)
class _TurnToolsSystemResolve:
    """Tools and system prompt slices resolved for one companion turn track."""

    tools_for_turn: list[dict[str, Any]]
    system_messages: list[dict[str, Any]]


def _proactive_inner_tick_track_compose_context(
    *,
    store: MemoryStore,
    loaded_state: CompanionTurnLoadedState,
    tail_user_messages: tuple[TurnTailUserMessage, ...],
    track: CompanionTurnTrack,
    runtime_context: TurnRuntimeContext,
):
    """Build compose context for greeting / proactive inner-tick tracks."""
    from app.core.companion_harness.prompting.compose_context import (
        build_turn_compose_context,
    )
    from app.core.companion_harness.prompting.leg_kind import PromptLegKind
    from app.core.companion_harness.prompting.phase import (
        resolve_phase_for_compose,
    )

    assert tail_user_messages
    return build_turn_compose_context(
        bundle=loaded_state.bundle,
        context_meta=loaded_state.context,
        runtime_context=runtime_context,
        store=store,
        track=track,
        phase=resolve_phase_for_compose(track, loaded_state.context),
        leg_kind=PromptLegKind.SINGLE_LLM,
        ai_private_text="",
        proactive_life_currents_block=None,
    )


def _proactive_inner_tick_track_tools_and_system_messages(
    *,
    store: MemoryStore,
    loaded_state: CompanionTurnLoadedState,
    tail_user_messages: tuple[TurnTailUserMessage, ...],
    track: CompanionTurnTrack,
    implicit_sign_on_turn: bool,
    runtime_context: TurnRuntimeContext,
) -> _TurnToolsSystemResolve:
    """Greeting / proactive inner-tick tracks use ``TrackPromptComposer`` (not legacy stack)."""
    from app.core.companion_harness.prompting.track_composer import (
        TrackPromptComposer,
    )

    turn_ctx = _proactive_inner_tick_track_compose_context(
        store=store,
        loaded_state=loaded_state,
        tail_user_messages=tail_user_messages,
        track=track,
        runtime_context=runtime_context,
    )
    system_messages = TrackPromptComposer().system_dicts_for_track(
        track,
        turn_ctx,
    )
    tools_for_turn = companion_tools_for_turn(
        track=track,
        implicit_user_signed_on_turn=implicit_sign_on_turn,
    )
    return _TurnToolsSystemResolve(
        tools_for_turn=tools_for_turn,
        system_messages=system_messages,
    )


def _resolve_turn_tools_and_system_messages(
    *,
    store: MemoryStore,
    loaded_state: CompanionTurnLoadedState,
    tail_user_messages: tuple[TurnTailUserMessage, ...],
    track: CompanionTurnTrack,
    implicit_sign_on_turn: bool,
    runtime_context: TurnRuntimeContext,
) -> _TurnToolsSystemResolve:
    match track:
        case (
            CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING
            | CompanionTurnTrack.INNER_TICK_PROACTIVE_CHAT
            | CompanionTurnTrack.INNER_TICK_SCHEDULED
        ):
            return _proactive_inner_tick_track_tools_and_system_messages(
                store=store,
                loaded_state=loaded_state,
                tail_user_messages=tail_user_messages,
                track=track,
                implicit_sign_on_turn=implicit_sign_on_turn,
                runtime_context=runtime_context,
            )
        case _:
            tools_for_turn, system_messages = (
                companion_turn_tools_and_system_messages(
                    store=store,
                    bundle=loaded_state.bundle,
                    context=loaded_state.context,
                    track=track,
                    implicit_user_signed_on_turn=implicit_sign_on_turn,
                    runtime_context=runtime_context,
                )
            )
    return _TurnToolsSystemResolve(
        tools_for_turn=tools_for_turn,
        system_messages=system_messages,
    )


def _transcript_dialogue_for_turn(
    *,
    store: MemoryStore,
    loaded_state: CompanionTurnLoadedState,
    track: CompanionTurnTrack,
    tail_splice_thoughts: list[AiPrivateThought],
) -> list[dict[str, Any]]:
    if track_uses_ai_private_splice(track):
        return transcript_window_to_llm_dialogue(
            store,
            loaded_state.transcript_window,
            tail_splice_thoughts=tail_splice_thoughts,
        )
    from app.core.companion_harness.memory.transcript_compaction import (
        transcript_rows_to_openai_dialogue,
    )

    return transcript_rows_to_openai_dialogue(loaded_state.transcript_window)


def _turn_messages_without_transcript_compaction(
    system_messages: list[dict[str, Any]],
    transcript_dialogue: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    messages = list(system_messages)
    messages.extend(transcript_dialogue)
    return messages


def _transcript_compaction_meta_after_maybe_compact(
    *,
    store: MemoryStore,
    compaction_state_rel: str,
    outcome: CompactionOutcome,
    max_context_chars: int,
) -> dict[str, Any]:
    """Log compaction evaluation, persist state when compacted, return turn meta."""
    transcript_compaction_meta = transcript_compaction_meta_from_outcome(
        outcome, max_context_chars=max_context_chars
    )
    logger.debug(
        "run_turn transcript_compaction_eval did_compact={} reason={} before={} "
        "after={} max_context_chars={} compaction_count={}",
        outcome.did_compact,
        outcome.reason,
        outcome.approx_chars_before,
        outcome.approx_chars_after,
        max_context_chars,
        outcome.state.compaction_count,
    )
    if outcome.did_compact:
        save_compaction_state_to_store(store, compaction_state_rel, outcome.state)
        logger.info(
            "run_turn transcript_compaction did_compact=true reason={} before={} after={} "
            "compaction_count={}",
            outcome.reason,
            outcome.approx_chars_before,
            outcome.approx_chars_after,
            outcome.state.compaction_count,
        )
    return transcript_compaction_meta


def _apply_transcript_compaction_to_turn_messages(
    *,
    store: MemoryStore,
    loaded_state: CompanionTurnLoadedState,
    system_messages: list[dict[str, Any]],
    transcript_dialogue: list[dict[str, Any]],
    transcript_compaction: TranscriptCompactionConfig,
    compaction_state_rel: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    prior_state = load_compaction_state_from_store(store, compaction_state_rel)
    compactor = ConversationCompactor(
        transcript_compaction,
        initial_state=prior_state,
    )
    pre_user: list[dict[str, Any]] = [
        *system_messages,
        *transcript_dialogue,
    ]
    outcome = compactor.maybe_compact(
        messages=pre_user,
        turn=loaded_state.compaction_turn_idx,
    )
    messages = list(outcome.messages)
    max_cc = transcript_compaction.max_context_chars
    transcript_compaction_meta = _transcript_compaction_meta_after_maybe_compact(
        store=store,
        compaction_state_rel=compaction_state_rel,
        outcome=outcome,
        max_context_chars=max_cc,
    )
    return messages, transcript_compaction_meta


def _build_turn_messages_with_compaction(
    *,
    store: MemoryStore,
    loaded_state: CompanionTurnLoadedState,
    track: CompanionTurnTrack,
    system_messages: list[dict[str, Any]],
    transcript_dialogue: list[dict[str, Any]],
    transcript_compaction: TranscriptCompactionConfig | None,
    compaction_state_rel: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    if (
        transcript_compaction is None
        or inner_tick_kind_for_track(track) is not None
    ):
        return (
            _turn_messages_without_transcript_compaction(
                system_messages,
                transcript_dialogue,
            ),
            None,
        )

    return _apply_transcript_compaction_to_turn_messages(
        store=store,
        loaded_state=loaded_state,
        system_messages=system_messages,
        transcript_dialogue=transcript_dialogue,
        transcript_compaction=transcript_compaction,
        compaction_state_rel=compaction_state_rel,
    )


def _append_prompt_plan_tail_system_slices(
    messages: list[dict[str, Any]],
    *,
    tick_proactive: bool,
    runtime_context: TurnRuntimeContext,
    tail_user_messages: tuple[TurnTailUserMessage, ...],
    implicit_sign_on_turn: bool,
) -> None:
    if tick_proactive:
        messages.append(
            {
                "role": "system",
                "content": PROACTIVE_CHAT_SYNTHETIC_SYSTEM_MESSAGE,
            }
        )
    time_ctx_system = _companion_user_time_context_system_for_llm(
        implicit_signal_bundle=runtime_context.implicit_signal_bundle,
    )
    if time_ctx_system is not None:
        messages.append({"role": "system", "content": time_ctx_system})
    append_tail_user_messages_for_llm(
        messages,
        tail_user_messages=tail_user_messages,
        implicit_sign_on_turn=implicit_sign_on_turn,
    )


def _build_companion_turn_prompt_plan_from_resolved_tools(
    *,
    store: MemoryStore,
    loaded_state: CompanionTurnLoadedState,
    tail_user_messages: tuple[TurnTailUserMessage, ...],
    track: CompanionTurnTrack,
    tick_proactive: bool,
    implicit_sign_on_turn: bool,
    runtime_context: TurnRuntimeContext,
    transcript_compaction: TranscriptCompactionConfig | None,
    tail_splice_thoughts: list[AiPrivateThought],
    resolved: _TurnToolsSystemResolve,
) -> CompanionTurnPromptPlan:
    paths = DEFAULT_MEMORY_STORE_SCOPE_PATHS
    transcript_dialogue = _transcript_dialogue_for_turn(
        store=store,
        loaded_state=loaded_state,
        track=track,
        tail_splice_thoughts=tail_splice_thoughts,
    )
    messages, transcript_compaction_meta = _build_turn_messages_with_compaction(
        store=store,
        loaded_state=loaded_state,
        track=track,
        system_messages=resolved.system_messages,
        transcript_dialogue=transcript_dialogue,
        transcript_compaction=transcript_compaction,
        compaction_state_rel=paths.context_compaction_state_json,
    )
    _append_prompt_plan_tail_system_slices(
        messages,
        tick_proactive=tick_proactive,
        runtime_context=runtime_context,
        tail_user_messages=tail_user_messages,
        implicit_sign_on_turn=implicit_sign_on_turn,
    )
    return CompanionTurnPromptPlan(
        tools_for_turn=resolved.tools_for_turn,
        system_messages=resolved.system_messages,
        messages=messages,
        transcript_compaction=transcript_compaction_meta,
    )


def _bootstrap_empty_companion_turn_prompt_plan(
    *,
    track: CompanionTurnTrack,
    implicit_sign_on_turn: bool,
) -> CompanionTurnPromptPlan:
    """Bootstrap user chat defers message assembly to AgenticLoop bootstrap plugin."""
    return CompanionTurnPromptPlan(
        tools_for_turn=companion_tools_for_turn(
            track=track,
            implicit_user_signed_on_turn=implicit_sign_on_turn,
        ),
        system_messages=[],
        messages=[],
        transcript_compaction=None,
    )


def build_companion_turn_prompt_plan(
    *,
    store: MemoryStore,
    loaded_state: CompanionTurnLoadedState,
    tail_user_messages: tuple[TurnTailUserMessage, ...],
    track: CompanionTurnTrack,
    tick_proactive: bool,
    implicit_sign_on_turn: bool,
    runtime_context: TurnRuntimeContext,
    transcript_compaction: TranscriptCompactionConfig | None,
    tail_splice_thoughts: list[AiPrivateThought],
) -> CompanionTurnPromptPlan:
    """Assemble system messages and final request messages."""
    match track:
        case CompanionTurnTrack.USER_CHAT_BOOTSTRAP:
            return _bootstrap_empty_companion_turn_prompt_plan(
                track=track,
                implicit_sign_on_turn=implicit_sign_on_turn,
            )
        case _:
            resolved = _resolve_turn_tools_and_system_messages(
                store=store,
                loaded_state=loaded_state,
                tail_user_messages=tail_user_messages,
                track=track,
                implicit_sign_on_turn=implicit_sign_on_turn,
                runtime_context=runtime_context,
            )
            return _build_companion_turn_prompt_plan_from_resolved_tools(
                store=store,
                loaded_state=loaded_state,
                tail_user_messages=tail_user_messages,
                track=track,
                tick_proactive=tick_proactive,
                implicit_sign_on_turn=implicit_sign_on_turn,
                runtime_context=runtime_context,
                transcript_compaction=transcript_compaction,
                tail_splice_thoughts=tail_splice_thoughts,
                resolved=resolved,
            )
