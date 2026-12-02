"""LangSmith helpers for wrapped OpenAI chat completions: patch + response field enrich."""

from __future__ import annotations

import contextvars
from typing import Any

from loguru import logger

_LS_WRAPPED_LLM_RUN_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "inty_ls_wrapped_llm_run_id", default=""
)
_LS_HANDLE_CONTAINER_END_PATCHED = False
_LS_ORIG_HANDLE_CONTAINER_END: Any = None


def _inty_handle_container_end_wrapper(
    container: Any,
    outputs: Any = None,
    error: Any = None,
    outputs_processor: Any = None,
) -> Any:
    """LangSmith ``_handle_container_end`` replacement that stashes child LLM run id."""
    try:
        _capture_wrapped_llm_run_id_from_trace_container_end(
            container,
            outputs_processor=outputs_processor,
        )
    except Exception as exc:
        logger.debug("langsmith wrapped llm run id capture skipped: {}", exc)
    assert _LS_ORIG_HANDLE_CONTAINER_END is not None
    return _LS_ORIG_HANDLE_CONTAINER_END(
        container,
        outputs=outputs,
        error=error,
        outputs_processor=outputs_processor,
    )


def reset_wrapped_llm_run_id_for_completion_attempt() -> None:
    """Clear captured LLM run id before each chat.completions attempt (matches prior behavior)."""
    _LS_WRAPPED_LLM_RUN_ID.set("")


def _capture_wrapped_llm_run_id_from_trace_container_end(
    container: Any,
    *,
    outputs_processor: Any,
) -> None:
    """Best-effort: stash wrap_openai child LLM run id from LangSmith container end."""
    if outputs_processor is None or not isinstance(container, dict):
        return
    nr = container.get("new_run")
    if nr is None or getattr(nr, "run_type", None) != "llm":
        return
    rid = getattr(nr, "id", None)
    if rid is None:
        return
    run_id = str(rid).strip()
    if run_id:
        _LS_WRAPPED_LLM_RUN_ID.set(run_id)


def _ensure_langsmith_handle_container_end_patch() -> None:
    """Capture wrap_openai LLM RunTree id from the trace container (not get_current_run_tree)."""
    global _LS_HANDLE_CONTAINER_END_PATCHED, _LS_ORIG_HANDLE_CONTAINER_END
    if _LS_HANDLE_CONTAINER_END_PATCHED:
        return
    try:
        from langsmith import run_helpers as ls_rh

        _LS_ORIG_HANDLE_CONTAINER_END = ls_rh._handle_container_end
        ls_rh._handle_container_end = _inty_handle_container_end_wrapper
        _LS_HANDLE_CONTAINER_END_PATCHED = True
    except Exception as exc:
        logger.debug("langsmith _handle_container_end patch skipped: {}", exc)


def langsmith_llm_run_id_from_completion(resp: Any) -> str:
    """LangSmith ``agentic_companion_*`` LLM run uuid (child under companion parent chain)."""
    try:
        v = getattr(resp, "langsmith_llm_run_id", None)
        if v is None:
            return ""
        return str(v).strip()
    except Exception as exc:
        logger.debug("langsmith llm run id extraction skipped: {}", exc)
        return ""


def langsmith_trace_id_from_completion(resp: Any) -> str:
    """Reads optional ``langsmith_trace_id`` copied onto the ChatCompletion by ``create_chat_completion_sync``."""
    try:
        v = getattr(resp, "langsmith_trace_id", None)
        if v is None:
            return ""
        return str(v).strip()
    except Exception as exc:
        logger.debug("langsmith trace id extraction skipped: {}", exc)
        return ""


def _langsmith_trace_id_from_active_run_tree() -> str:
    """Best-effort trace id from LangSmith active run (tracing_context parent or nested span)."""
    try:
        from langsmith.run_helpers import get_current_run_tree

        rt = get_current_run_tree()
        if rt is None:
            return ""
        tid = getattr(rt, "trace_id", None)
        if (
            tid is None
            or not str(tid).strip()
            or str(tid).strip().lower() == "none"
        ):
            tid = getattr(rt, "id", None)
        if tid is None:
            return ""
        return str(tid).strip()
    except Exception as exc:
        logger.debug("langsmith active run tree trace id skipped: {}", exc)
        return ""


def completion_with_langsmith_trace_id(raw: Any) -> Any:
    existing_tid = langsmith_trace_id_from_completion(raw)
    tid = existing_tid or _langsmith_trace_id_from_active_run_tree()
    llm_rid = (_LS_WRAPPED_LLM_RUN_ID.get() or "").strip()

    if not tid and not llm_rid:
        return raw
    model_copy = getattr(raw, "model_copy", None)
    if model_copy is None:
        return raw
    updates: dict[str, Any] = {}
    if tid and not existing_tid:
        updates["langsmith_trace_id"] = tid
    if llm_rid:
        updates["langsmith_llm_run_id"] = llm_rid
    if not updates:
        return raw
    try:
        return model_copy(update=updates)
    except Exception as exc:
        logger.debug("langsmith completion enrichment skipped: {}", exc)
        return raw
