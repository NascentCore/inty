"""Companion LangSmith parent runs plus a thin LangSmith completion-id re-export.

This module owns the companion turn parent ``RunTree`` lifecycle and re-exposes the
LangSmith completion id helpers from ``app.core.companion_harness.llm`` on a stable
import path for turn callers.
"""

from __future__ import annotations

import atexit
import threading
from dataclasses import dataclass
from typing import Any

from loguru import logger

from app.core.companion_harness.llm.langsmith_completion_enrich import (
    langsmith_llm_run_id_from_completion,
    langsmith_trace_id_from_completion,
)
from app.core.companion_harness.companion.langsmith_parent_policy import (
    companion_turn_langsmith_parent_enabled_from_app_config,
)
from app.core.companion_harness.companion.models import (
    CompanionTurnTrack,
    InnerTickActivity,
)
from app.core.companion_harness.companion.langsmith_turn_slice import (
    CompanionTurnLangsmithSlice,
)
from app.core.companion_harness.companion.turn_track import (
    langsmith_inty_turn_lane_for_companion_track,
)
from app.core.companion_harness.companion.inner_tick_kind import (
    inner_tick_kind_for_track,
    inner_tick_spec,
)
from app.utils.models_catalog import (
    GenAIModel,
    genai_model_langsmith_meta_subset,
)

_OPEN_LANGSMITH_PARENT_LOCK = threading.Lock()
_OPEN_LANGSMITH_PARENT_RUNS: dict[int, Any] = {}
_ATEXIT_LANGSMITH_PARENT_FLUSH_REGISTERED = False


def _register_open_langsmith_parent_run(root: Any) -> None:
    global _ATEXIT_LANGSMITH_PARENT_FLUSH_REGISTERED
    with _OPEN_LANGSMITH_PARENT_LOCK:
        _OPEN_LANGSMITH_PARENT_RUNS[id(root)] = root
        if not _ATEXIT_LANGSMITH_PARENT_FLUSH_REGISTERED:
            atexit.register(_flush_open_langsmith_parent_runs_on_exit)
            _ATEXIT_LANGSMITH_PARENT_FLUSH_REGISTERED = True


def _unregister_open_langsmith_parent_run(root: Any) -> None:
    if root is None:
        return
    with _OPEN_LANGSMITH_PARENT_LOCK:
        _OPEN_LANGSMITH_PARENT_RUNS.pop(id(root), None)


def _flush_open_langsmith_parent_runs_on_exit() -> None:
    with _OPEN_LANGSMITH_PARENT_LOCK:
        pending = list(_OPEN_LANGSMITH_PARENT_RUNS.values())
        _OPEN_LANGSMITH_PARENT_RUNS.clear()
    for run in pending:
        end_companion_turn_root_run_safe(
            run,
            error="process exit before langsmith companion parent run was closed",
            ls_end_source="atexit_open_parent_flush",
        )


_LANGSMITH_PARENT_SKIP_PLACEHOLDER_CHAT_MODEL = "m/chat"
_LANGSMITH_PARENT_SKIP_PLACEHOLDER_TOOL_MODEL = "m/tool"


def _langsmith_parent_models_are_kernel_test_placeholders(
    chat_model: GenAIModel, tool_model: GenAIModel
) -> bool:
    return (
        chat_model.id_on_provider
        == _LANGSMITH_PARENT_SKIP_PLACEHOLDER_CHAT_MODEL
        and tool_model.id_on_provider
        == _LANGSMITH_PARENT_SKIP_PLACEHOLDER_TOOL_MODEL
    )


def _resolve_companion_turn_langsmith_parent_enabled(
    parent_run_enabled: bool | None,
) -> bool:
    return (
        companion_turn_langsmith_parent_enabled()
        if parent_run_enabled is None
        else parent_run_enabled
    )


def companion_turn_langsmith_parent_enabled() -> bool:
    return companion_turn_langsmith_parent_enabled_from_app_config()


def _langsmith_ls_model_name_for_chat_and_tool(
    *,
    chat_model_id_on_provider: str,
    tool_model_id_on_provider: str,
) -> str | None:
    """Return OpenAI-wrapper-style ``ls_model_name`` when at least one model id is set."""
    cm = chat_model_id_on_provider.strip()
    tm = tool_model_id_on_provider.strip()
    if cm and tm and cm != tm:
        return f"{cm} | {tm}"
    if cm:
        return cm
    if tm:
        return tm
    return None


def _langsmith_parent_run_extra_metadata(
    *,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
    user_id: str = "",
    companion_id: str = "",
    langsmith_slice: CompanionTurnLangsmithSlice,
) -> dict[str, Any]:
    """Align with langsmith.wrappers._openai ``ls_model_name`` for trace filtering."""
    cm = chat_model.id_on_provider.strip()
    tm = tool_model.id_on_provider.strip()
    meta: dict[str, Any] = {
        "inty_chat_model": cm,
        "inty_tool_model": tm,
        "inty_chat_model_nickname": chat_model.nickname,
        "inty_tool_model_nickname": tool_model.nickname,
        "inty_chat_model_catalog": genai_model_langsmith_meta_subset(
            chat_model
        ),
        "inty_tool_model_catalog": genai_model_langsmith_meta_subset(
            tool_model
        ),
        "inty_user_id": (user_id or "").strip(),
        "inty_companion_id": (companion_id or "").strip(),
    }
    meta.update(langsmith_slice.parent_metadata_fragment())
    ls_model_name = _langsmith_ls_model_name_for_chat_and_tool(
        chat_model_id_on_provider=cm,
        tool_model_id_on_provider=tm,
    )
    if ls_model_name is not None:
        meta["ls_model_name"] = ls_model_name
    return meta


def _companion_turn_langsmith_root_descriptor(
    *,
    user_id: str,
    companion_id: str,
    inner_tick_turn: bool,
    inner_tick_activity: InnerTickActivity | None,
    implicit_user_signed_on: bool,
) -> tuple[str, list[str], str, dict[str, Any]]:
    """Return (run name, tags, inty_turn_lane, extra_inputs_for_run_tree).

    Implicit branch: umbrella lane ``implicit_turn`` (隐式信号：当前可为隐式上线，日后追加其它信号时在
    ``extra_in["implicit_signal"]`` 与 tags 上扩展，例如额外 tag ``implicit_<signal>``）。
    """
    uid = (user_id or "").strip() or "unknown"
    cid = (companion_id or "").strip() or "unknown"
    extra_in: dict[str, Any] = {}
    if inner_tick_turn:
        mode = inner_tick_activity or InnerTickActivity.MONOLOG
        lane = "inner_tick"
        extra_in["inner_tick_activity"] = mode.value
        name = (
            f"agentic_companion_inner_tick {mode.value} user={uid} agent={cid}"
        )
        tags = ["agentic_companion", "inner_tick"]
        return name, tags, lane, extra_in
    if implicit_user_signed_on:
        lane = "implicit_turn"
        extra_in["implicit_signal"] = "implicit_user_signed_on"
        name = f"agentic_companion_implicit_turn user={uid} agent={cid}"
        tags = [
            "agentic_companion",
            "implicit_turn",
            "implicit_user_signed_on",
        ]
        return name, tags, lane, extra_in
    lane = "explicit_user_message"
    name = f"agentic_companion_user_turn user={uid} agent={cid}"
    tags = ["agentic_companion", "user_turn", "explicit_user_message"]
    return name, tags, lane, extra_in


@dataclass(frozen=True)
class _LangsmithParentTurnContext:
    """Resolved LangSmith parent run naming, lane, and lane-specific inputs."""

    inner_tick_turn: bool
    inner_tick_activity: InnerTickActivity | None
    implicit_user_signed_on: bool
    turn_lane: str
    run_name: str
    run_tags: list[str]
    lane_inputs: dict[str, Any]


def _langsmith_parent_turn_flags_from_companion_track(
    companion_turn_track: CompanionTurnTrack,
) -> tuple[bool, InnerTickActivity | None, bool]:
    """Resolve inner-tick and implicit-sign-on flags when the turn track is known."""
    kind = inner_tick_kind_for_track(companion_turn_track)
    inner_tick_turn = kind is not None
    inner_tick_activity = (
        inner_tick_spec(kind).activity if kind is not None else None
    )
    implicit_user_signed_on = (
        companion_turn_track == CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING
    )
    return inner_tick_turn, inner_tick_activity, implicit_user_signed_on


def _langsmith_parent_turn_flags_resolved(
    *,
    companion_turn_track: CompanionTurnTrack | None,
    inner_tick_turn: bool,
    inner_tick_activity: InnerTickActivity | None,
    implicit_user_signed_on: bool,
) -> tuple[bool, InnerTickActivity | None, bool]:
    """Prefer companion track flags when the turn track is known."""
    if companion_turn_track is None:
        return inner_tick_turn, inner_tick_activity, implicit_user_signed_on
    return _langsmith_parent_turn_flags_from_companion_track(
        companion_turn_track
    )


def _langsmith_parent_turn_lane_for_track(
    *,
    companion_turn_track: CompanionTurnTrack | None,
    descriptor_lane: str,
) -> str:
    if companion_turn_track is None:
        return descriptor_lane
    return langsmith_inty_turn_lane_for_companion_track(companion_turn_track)


def _langsmith_parent_turn_context_from_root_descriptor(
    *,
    companion_turn_track: CompanionTurnTrack | None,
    inner_tick_turn: bool,
    inner_tick_activity: InnerTickActivity | None,
    implicit_user_signed_on: bool,
    run_name: str,
    run_tags: list[str],
    descriptor_lane: str,
    lane_inputs: dict[str, Any],
) -> _LangsmithParentTurnContext:
    """Assemble parent LangSmith context after flags and root descriptor are known."""
    turn_lane = _langsmith_parent_turn_lane_for_track(
        companion_turn_track=companion_turn_track,
        descriptor_lane=descriptor_lane,
    )
    return _LangsmithParentTurnContext(
        inner_tick_turn=inner_tick_turn,
        inner_tick_activity=inner_tick_activity,
        implicit_user_signed_on=implicit_user_signed_on,
        turn_lane=turn_lane,
        run_name=run_name,
        run_tags=run_tags,
        lane_inputs=lane_inputs,
    )


def _resolve_langsmith_parent_turn_context(
    *,
    user_id: str,
    companion_id: str,
    companion_turn_track: CompanionTurnTrack | None,
    inner_tick_turn: bool,
    inner_tick_activity: InnerTickActivity | None,
    implicit_user_signed_on: bool,
    transcript_newest_message_uuid: str | None,
) -> _LangsmithParentTurnContext:
    uid = (user_id or "").strip()
    cid = (companion_id or "").strip()
    inner_tick_turn, inner_tick_activity, implicit_user_signed_on = (
        _langsmith_parent_turn_flags_resolved(
            companion_turn_track=companion_turn_track,
            inner_tick_turn=inner_tick_turn,
            inner_tick_activity=inner_tick_activity,
            implicit_user_signed_on=implicit_user_signed_on,
        )
    )
    run_name, run_tags, turn_lane, lane_inputs = (
        _companion_turn_langsmith_root_descriptor(
            user_id=uid,
            companion_id=cid,
            inner_tick_turn=inner_tick_turn,
            inner_tick_activity=inner_tick_activity,
            implicit_user_signed_on=implicit_user_signed_on,
        )
    )
    return _langsmith_parent_turn_context_from_root_descriptor(
        companion_turn_track=companion_turn_track,
        inner_tick_turn=inner_tick_turn,
        inner_tick_activity=inner_tick_activity,
        implicit_user_signed_on=implicit_user_signed_on,
        run_name=run_name,
        run_tags=run_tags,
        descriptor_lane=turn_lane,
        lane_inputs=lane_inputs,
    )


def _langsmith_parent_meta_for_turn(
    *,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
    user_id: str,
    companion_id: str,
    langsmith_slice: CompanionTurnLangsmithSlice,
    turn_ctx: _LangsmithParentTurnContext,
    transcript_newest_message_uuid: str | None,
) -> dict[str, Any]:
    meta = _langsmith_parent_run_extra_metadata(
        chat_model=chat_model,
        tool_model=tool_model,
        user_id=user_id,
        companion_id=companion_id,
        langsmith_slice=langsmith_slice,
    )
    meta["inty_turn_lane"] = turn_ctx.turn_lane
    if turn_ctx.inner_tick_turn:
        meta["inner_tick_activity"] = turn_ctx.lane_inputs["inner_tick_activity"]
        tail_uuid = (transcript_newest_message_uuid or "").strip()
        if tail_uuid:
            meta["transcript_newest_message_uuid"] = tail_uuid
    if turn_ctx.implicit_user_signed_on:
        meta["implicit_signal"] = turn_ctx.lane_inputs["implicit_signal"]
    return meta


def _companion_turn_langsmith_root_inputs(
    *,
    inty_trace_id: str,
    user_msg_uuid: str,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
    uid: str,
    cid: str,
    turn_lane: str,
    lane_inputs: dict[str, Any],
    inner_tick_turn: bool,
    transcript_newest_message_uuid: str | None,
    langsmith_slice: CompanionTurnLangsmithSlice,
) -> dict[str, Any]:
    root_inputs: dict[str, Any] = {
        "inty_trace_id": inty_trace_id,
        "user_msg_uuid": user_msg_uuid,
        "chat_model": chat_model.id_on_provider,
        "tool_model": tool_model.id_on_provider,
        "chat_model_catalog": genai_model_langsmith_meta_subset(chat_model),
        "tool_model_catalog": genai_model_langsmith_meta_subset(tool_model),
        "user_id": uid,
        "companion_id": cid,
        "inty_turn_lane": turn_lane,
        **lane_inputs,
        **langsmith_slice.parent_inputs_fragment(),
    }
    if inner_tick_turn:
        tail_uuid = (transcript_newest_message_uuid or "").strip()
        if tail_uuid:
            root_inputs["transcript_newest_message_uuid"] = tail_uuid
    return root_inputs


def _post_and_register_companion_turn_langsmith_root(
    root: Any,
    *,
    inty_trace_id: str,
    user_msg_uuid: str,
    uid: str,
    cid: str,
) -> None:
    initial_post_ok = True
    initial_post_err = ""
    try:
        root.post()
    except Exception as exc:
        initial_post_ok = False
        initial_post_err = repr(exc)
        logger.debug(
            "companion_turn_langsmith_parent initial post skipped: {}", exc
        )
    logger.debug(
        "langsmith_companion_parent_run created inty_trace_id={} user_msg_uuid={} "
        "user_id={} companion_id={} ls_trace_id={} ls_run_id={} "
        "initial_post_ok={} initial_post_err={!r}",
        inty_trace_id,
        user_msg_uuid,
        uid,
        cid,
        companion_turn_langsmith_parent_trace_id_str(root),
        companion_turn_langsmith_parent_run_id_str(root),
        initial_post_ok,
        initial_post_err,
    )
    _register_open_langsmith_parent_run(root)


def _create_and_register_companion_turn_langsmith_root(
    *,
    RunTree: Any,
    run_name: str,
    run_tags: list[str],
    turn_lane: str,
    lane_inputs: dict[str, Any],
    meta: dict[str, Any],
    inty_trace_id: str,
    user_msg_uuid: str,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
    uid: str,
    cid: str,
    inner_tick_turn: bool,
    transcript_newest_message_uuid: str | None,
    langsmith_slice: CompanionTurnLangsmithSlice,
) -> Any:
    root_inputs = _companion_turn_langsmith_root_inputs(
        inty_trace_id=inty_trace_id,
        user_msg_uuid=user_msg_uuid,
        chat_model=chat_model,
        tool_model=tool_model,
        uid=uid,
        cid=cid,
        turn_lane=turn_lane,
        lane_inputs=lane_inputs,
        inner_tick_turn=inner_tick_turn,
        transcript_newest_message_uuid=transcript_newest_message_uuid,
        langsmith_slice=langsmith_slice,
    )
    merged_tags = [*run_tags, *langsmith_slice.parent_tags()]
    root = RunTree(
        name=run_name,
        run_type="chain",
        inputs=root_inputs,
        extra={"metadata": meta},
        tags=merged_tags,
    )
    _post_and_register_companion_turn_langsmith_root(
        root,
        inty_trace_id=inty_trace_id,
        user_msg_uuid=user_msg_uuid,
        uid=uid,
        cid=cid,
    )
    return root


def _stripped_companion_scope_ids(
    user_id: str,
    companion_id: str,
) -> tuple[str, str]:
    """Normalize user and companion ids for LangSmith parent run metadata."""
    return (user_id or "").strip(), (companion_id or "").strip()


def _langsmith_parent_turn_ctx_and_meta(
    *,
    uid: str,
    cid: str,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
    companion_turn_track: CompanionTurnTrack | None,
    inner_tick_turn: bool,
    inner_tick_activity: InnerTickActivity | None,
    implicit_user_signed_on: bool,
    transcript_newest_message_uuid: str | None,
    langsmith_slice: CompanionTurnLangsmithSlice,
) -> tuple[_LangsmithParentTurnContext, dict[str, Any]]:
    """Resolve LangSmith parent lane context and metadata for one companion turn."""
    turn_ctx = _resolve_langsmith_parent_turn_context(
        user_id=uid,
        companion_id=cid,
        companion_turn_track=companion_turn_track,
        inner_tick_turn=inner_tick_turn,
        inner_tick_activity=inner_tick_activity,
        implicit_user_signed_on=implicit_user_signed_on,
        transcript_newest_message_uuid=transcript_newest_message_uuid,
    )
    meta = _langsmith_parent_meta_for_turn(
        chat_model=chat_model,
        tool_model=tool_model,
        user_id=uid,
        companion_id=cid,
        langsmith_slice=langsmith_slice,
        turn_ctx=turn_ctx,
        transcript_newest_message_uuid=transcript_newest_message_uuid,
    )
    return turn_ctx, meta


def _instantiate_companion_turn_langsmith_root(
    *,
    RunTree: Any,
    inty_trace_id: str,
    user_msg_uuid: str,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
    user_id: str,
    companion_id: str,
    companion_turn_track: CompanionTurnTrack | None,
    inner_tick_turn: bool,
    inner_tick_activity: InnerTickActivity | None,
    implicit_user_signed_on: bool,
    transcript_newest_message_uuid: str | None,
    langsmith_slice: CompanionTurnLangsmithSlice,
) -> Any:
    uid, cid = _stripped_companion_scope_ids(user_id, companion_id)
    turn_ctx, meta = _langsmith_parent_turn_ctx_and_meta(
        uid=uid,
        cid=cid,
        chat_model=chat_model,
        tool_model=tool_model,
        companion_turn_track=companion_turn_track,
        inner_tick_turn=inner_tick_turn,
        inner_tick_activity=inner_tick_activity,
        implicit_user_signed_on=implicit_user_signed_on,
        transcript_newest_message_uuid=transcript_newest_message_uuid,
        langsmith_slice=langsmith_slice,
    )
    return _create_and_register_companion_turn_langsmith_root(
        RunTree=RunTree,
        run_name=turn_ctx.run_name,
        run_tags=turn_ctx.run_tags,
        turn_lane=turn_ctx.turn_lane,
        lane_inputs=turn_ctx.lane_inputs,
        meta=meta,
        inty_trace_id=inty_trace_id,
        user_msg_uuid=user_msg_uuid,
        chat_model=chat_model,
        tool_model=tool_model,
        uid=uid,
        cid=cid,
        inner_tick_turn=turn_ctx.inner_tick_turn,
        transcript_newest_message_uuid=transcript_newest_message_uuid,
        langsmith_slice=langsmith_slice,
    )


def _companion_turn_langsmith_parent_creation_allowed(
    *,
    parent_run_enabled: bool | None,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
) -> bool:
    if not _resolve_companion_turn_langsmith_parent_enabled(parent_run_enabled):
        return False
    if _langsmith_parent_models_are_kernel_test_placeholders(
        chat_model, tool_model
    ):
        logger.debug(
            "companion_turn_langsmith_parent skipped: kernel test placeholder models "
            "chat_model={!r} tool_model={!r}",
            chat_model.id_on_provider,
            tool_model.id_on_provider,
        )
        return False
    return True


def _try_instantiate_companion_turn_langsmith_root(
    *,
    inty_trace_id: str,
    user_msg_uuid: str,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
    user_id: str,
    companion_id: str,
    companion_turn_track: CompanionTurnTrack | None,
    inner_tick_turn: bool,
    inner_tick_activity: InnerTickActivity | None,
    implicit_user_signed_on: bool,
    transcript_newest_message_uuid: str | None,
    langsmith_slice: CompanionTurnLangsmithSlice,
) -> Any | None:
    try:
        from langsmith.run_trees import RunTree

        return _instantiate_companion_turn_langsmith_root(
            RunTree=RunTree,
            inty_trace_id=inty_trace_id,
            user_msg_uuid=user_msg_uuid,
            chat_model=chat_model,
            tool_model=tool_model,
            user_id=user_id,
            companion_id=companion_id,
            companion_turn_track=companion_turn_track,
            inner_tick_turn=inner_tick_turn,
            inner_tick_activity=inner_tick_activity,
            implicit_user_signed_on=implicit_user_signed_on,
            transcript_newest_message_uuid=transcript_newest_message_uuid,
            langsmith_slice=langsmith_slice,
        )
    except Exception as exc:
        logger.warning("companion_turn_langsmith_parent create failed: {}", exc)
        return None


def create_companion_turn_root_run(
    *,
    inty_trace_id: str,
    user_msg_uuid: str,
    chat_model: GenAIModel,
    tool_model: GenAIModel,
    user_id: str = "",
    companion_id: str = "",
    parent_run_enabled: bool | None = None,
    companion_turn_track: CompanionTurnTrack | None = None,
    inner_tick_turn: bool = False,
    inner_tick_activity: InnerTickActivity | None = None,
    implicit_user_signed_on: bool = False,
    transcript_newest_message_uuid: str | None = None,
    langsmith_slice: CompanionTurnLangsmithSlice,
) -> Any | None:
    """Create LangSmith parent RunTree for one companion turn (TurnOrchestrator layer).

    TODO(#3633): Move parent open/close into AgenticLoop for queue paths; shrink turn.py to pre-loop only.
    """
    if not _companion_turn_langsmith_parent_creation_allowed(
        parent_run_enabled=parent_run_enabled,
        chat_model=chat_model,
        tool_model=tool_model,
    ):
        return None
    return _try_instantiate_companion_turn_langsmith_root(
        inty_trace_id=inty_trace_id,
        user_msg_uuid=user_msg_uuid,
        chat_model=chat_model,
        tool_model=tool_model,
        user_id=user_id,
        companion_id=companion_id,
        companion_turn_track=companion_turn_track,
        inner_tick_turn=inner_tick_turn,
        inner_tick_activity=inner_tick_activity,
        implicit_user_signed_on=implicit_user_signed_on,
        transcript_newest_message_uuid=transcript_newest_message_uuid,
        langsmith_slice=langsmith_slice,
    )


def companion_turn_langsmith_parent_trace_id_str(root_run: Any) -> str:
    return _companion_turn_langsmith_parent_id_str(
        root_run, attr_name="trace_id", id_label="trace_id"
    )


def companion_turn_langsmith_parent_run_id_str(root_run: Any) -> str:
    return _companion_turn_langsmith_parent_id_str(
        root_run, attr_name="id", id_label="run_id"
    )


def _companion_turn_langsmith_parent_id_str(
    root_run: Any, *, attr_name: str, id_label: str
) -> str:
    if root_run is None:
        return ""
    try:
        raw_id = getattr(root_run, attr_name, None)
        if raw_id is None:
            return ""
        return str(raw_id).strip()
    except Exception as exc:
        logger.warning(
            "companion_turn_langsmith_parent {} extraction failed "
            "root_run_type={} err={}",
            id_label,
            type(root_run).__name__,
            exc,
        )
        return ""


def _end_langsmith_parent_run_tree(
    root_run: Any,
    *,
    error: str | None,
    outputs: dict[str, Any] | None,
) -> None:
    if error is not None:
        root_run.end(error=error)
    elif outputs is not None:
        root_run.end(outputs=outputs)
    else:
        root_run.end()


def _sync_langsmith_parent_run_after_end(
    root_run: Any,
    *,
    ls_end_source: str,
    ls_tid: str,
    ls_rid: str,
    th_name: str,
    had_error: bool,
) -> None:
    if not _patch_langsmith_parent_run_after_end_or_post(
        root_run,
        ls_end_source=ls_end_source,
        ls_tid=ls_tid,
        ls_rid=ls_rid,
        th_name=th_name,
    ):
        return
    logger.debug(
        "langsmith_companion_parent_run end_synced ls_end_source={!r} thread={} "
        "ls_trace_id={} ls_run_id={} has_error={}",
        ls_end_source,
        th_name,
        ls_tid,
        ls_rid,
        had_error,
    )


def _langsmith_parent_run_post_after_patch_failure(
    root_run: Any,
    *,
    ls_end_source: str,
    ls_tid: str,
    ls_rid: str,
    th_name: str,
) -> bool:
    try:
        root_run.post()
    except Exception as exc2:
        logger.warning(
            "companion_turn_langsmith_parent post after patch failure failed "
            "ls_end_source={!r} thread={} ls_trace_id={} ls_run_id={} err={}",
            ls_end_source,
            th_name,
            ls_tid,
            ls_rid,
            exc2,
        )
        _unregister_open_langsmith_parent_run(root_run)
        return False
    _unregister_open_langsmith_parent_run(root_run)
    return True


def _patch_langsmith_parent_run_after_end_or_post(
    root_run: Any,
    *,
    ls_end_source: str,
    ls_tid: str,
    ls_rid: str,
    th_name: str,
) -> bool:
    """Patch LangSmith parent run after ``end``; fall back to ``post``. Returns False if sync aborts."""
    try:
        root_run.patch(exclude_inputs=True)
    except Exception as exc:
        logger.warning(
            "companion_turn_langsmith_parent patch after end failed ls_end_source={!r} "
            "thread={} ls_trace_id={} ls_run_id={} err={}; falling back to post",
            ls_end_source,
            th_name,
            ls_tid,
            ls_rid,
            exc,
        )
        return _langsmith_parent_run_post_after_patch_failure(
            root_run,
            ls_end_source=ls_end_source,
            ls_tid=ls_tid,
            ls_rid=ls_rid,
            th_name=th_name,
        )
    _unregister_open_langsmith_parent_run(root_run)
    return True


def _log_langsmith_companion_parent_run_end_start(
    *,
    ls_end_source: str,
    ls_tid: str,
    ls_rid: str,
    had_error: bool,
) -> None:
    """Debug breadcrumb before ending a companion-turn LangSmith parent run."""
    logger.debug(
        "langsmith_companion_parent_run end_start ls_end_source={!r} thread={} "
        "ls_trace_id={} ls_run_id={} has_error={}",
        ls_end_source,
        threading.current_thread().name,
        ls_tid,
        ls_rid,
        had_error,
    )


def _end_companion_turn_root_run_tree_or_log_failure(
    root_run: Any,
    *,
    error: str | None,
    outputs: dict[str, Any] | None,
    ls_end_source: str,
    ls_tid: str,
    ls_rid: str,
    th_name: str,
) -> bool:
    """End the LangSmith parent run tree; return False when end raises."""
    try:
        _end_langsmith_parent_run_tree(
            root_run, error=error, outputs=outputs
        )
    except Exception as exc:
        logger.warning(
            "companion_turn_langsmith_parent end failed ls_end_source={!r} thread={} "
            "ls_trace_id={} ls_run_id={} err={}",
            ls_end_source,
            th_name,
            ls_tid,
            ls_rid,
            exc,
        )
        return False
    return True


def end_companion_turn_root_run_safe(
    root_run: Any,
    *,
    error: str | None = None,
    outputs: dict[str, Any] | None = None,
    ls_end_source: str = "",
) -> None:
    if root_run is None:
        return
    ls_tid = companion_turn_langsmith_parent_trace_id_str(root_run)
    ls_rid = companion_turn_langsmith_parent_run_id_str(root_run)
    th_name = threading.current_thread().name
    _log_langsmith_companion_parent_run_end_start(
        ls_end_source=ls_end_source,
        ls_tid=ls_tid,
        ls_rid=ls_rid,
        had_error=error is not None,
    )
    if not _end_companion_turn_root_run_tree_or_log_failure(
        root_run,
        error=error,
        outputs=outputs,
        ls_end_source=ls_end_source,
        ls_tid=ls_tid,
        ls_rid=ls_rid,
        th_name=th_name,
    ):
        return
    _sync_langsmith_parent_run_after_end(
        root_run,
        ls_end_source=ls_end_source,
        ls_tid=ls_tid,
        ls_rid=ls_rid,
        th_name=th_name,
        had_error=error is not None,
    )


__all__ = [
    "companion_turn_langsmith_parent_enabled",
    "companion_turn_langsmith_parent_run_id_str",
    "companion_turn_langsmith_parent_trace_id_str",
    "create_companion_turn_root_run",
    "end_companion_turn_root_run_safe",
    "langsmith_llm_run_id_from_completion",
    "langsmith_trace_id_from_completion",
]
