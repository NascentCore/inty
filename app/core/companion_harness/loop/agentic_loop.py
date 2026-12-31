"""Production agentic loop for queue-served user turns.

Runs one user-facing turn through either a single language model with in-turn
tool calling or a dual-model chat-plus-tool path. User-visible assistant text is
written to the durable outbound queue as it is produced so channels can deliver
partial replies before the turn finishes.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import Any

from loguru import logger

from app.core.config import global_config_loaded_from_config_yaml

from app.core.agentic_companion.output_queue import (
    OutputQueue,
    OutputQueueAppendInput,
)
from app.core.agentic_companion.types import (
    AGENT_INITIATED_USER_MESSAGE_BATCH_PREFIX,
    GeneratedImageRef,
    OutputMessageKind,
    UserMessageBatch,
    WireAssistantSource,
)
from app.core.companion_harness.companion.dual_llm_foreground_chat import (
    DualLlmForegroundChatInput,
    DualLlmForegroundChatResult,
    run_dual_llm_foreground_chat,
)
from app.core.companion_harness.companion.in_turn_sync_tool_loop import (
    InTurnSyncToolLoopResult,
)
from app.core.companion_harness.companion.turn_tail_user import (
    append_turn_track_tail_user_transcript_rows,
)
from app.core.companion_harness.companion.llm_chat_runtime import (
    langsmith_llm_run_id_from_completion,
    langsmith_trace_id_from_completion,
)
from app.core.llms.client import (
    AsyncLlmClient,
    LlmClient,
)
from app.core.companion_harness.companion.message_format import (
    openai_assistant_message_dict,
)
from app.core.companion_harness.companion.dual_llm_chat_branch_envelope import (
    DUAL_LLM_CHAT_RESPONSE_FORMAT,
    split_dual_llm_chat_branch_message,
)
from app.core.companion_harness.companion.models import (
    CompanionTurnTrack,
    user_visible_assistant_text,
)
from app.core.companion_harness.companion.proactive_chat_envelope import (
    PROACTIVE_CHAT_RESPONSE_FORMAT,
    split_proactive_chat_message,
)
from app.core.companion_harness.companion.turn_routes import (
    InTurnInterimOutput,
)
from app.core.companion_harness.companion.utc import utc_iso_ts
from app.core.companion_harness.loop.in_turn_visible_text import (
    resolve_in_turn_assistant_visible_text,
)
from app.core.companion_harness.memory.memory_store import MemoryStore
from app.core.companion_harness.prompt_builder import (
    PromptPlan,
    prompt_messages_to_openai_dicts,
)
from app.core.companion_harness.tools.companion_tool_runtime import (
    execute_tool_call,
    execute_tool_call as repl_execute_tool_call,
)
from app.core.companion_harness.tools.runtime import (
    insert_openai_system_message,
    resolve_openai_tool_call_loop_async,
)
from app.core.companion_harness.tools.tool_background import (
    ToolOutputEvent,
    _ToolBackgroundLoopKickoffInputs,
    run_tool_background_loop,
)
from app.core.companion_harness.tools.image_gate import (
    generated_image_meta_from_asset_record,
    list_image_asset_records,
)

from .context import AgenticLoopContext, AgenticLoopOutput
from .runtime_system_clauses import apply_agentic_loop_runtime_system_clauses

_DRAIN_SENTINEL: ToolOutputEvent | None = None


def _generated_image_refs_since(
    store: MemoryStore,
    baseline_index: int,
) -> tuple[GeneratedImageRef, ...]:
    records = list_image_asset_records(store)
    if baseline_index < 0 or baseline_index > len(records):
        return ()
    refs: list[GeneratedImageRef] = []
    for row in records[baseline_index:]:
        meta = generated_image_meta_from_asset_record(row)
        if meta is not None:
            refs.append(GeneratedImageRef.model_validate(meta))
    return tuple(refs)


def _append_user_transcript_row(
    *,
    store: MemoryStore,
    context: AgenticLoopContext,
) -> None:
    """Persist the claimed user turn before AgenticLoop emits assistant rows.

    Pairs with ``in_turn_sync_persisted_transcript`` in ``turn.py``: turn end must
    not append the user row again when AgenticLoop owns persistence.

    Implicit sign-on greeting keeps the dedicated ``implicit_user_signed_on`` row
    in ``turn.py``; skip generic tail persistence here.
    """
    if (
        context.companion_turn_track
        == CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING
    ):
        return
    append_turn_track_tail_user_transcript_rows(
        store,
        context.transcript_rel,
        tail_user_messages=context.tail_user_messages,
        trace_id=context.trace_id,
        track=context.companion_turn_track,
    )


@dataclass
class _UserVisibleOutputAppender:
    """Collects user-visible assistant lines into the outbound queue for one turn.

    Filters silent or internal-only text, persists each visible line with batch
    correlation, and records outbound ids for the turn result.
    """

    output_queue: OutputQueue
    batch: UserMessageBatch
    store: MemoryStore
    image_asset_baseline: int
    persisted_ids: list[str] = field(default_factory=list)

    def _output_correlation_message_ids(self) -> tuple[str, ...]:
        """Agent-initiated batches correlate in LangSmith only; OutputQueue rows use ``()``."""
        if self.batch.batch_id.startswith(
            AGENT_INITIATED_USER_MESSAGE_BATCH_PREFIX
        ):
            return ()
        return self.batch.message_ids

    async def append_visible_message(
        self,
        *,
        kind: OutputMessageKind,
        text: str,
        trace_id: str,
        langsmith_trace_id: str,
        langsmith_run_id: str,
        turn_recall: str | None = None,
        tool_background_started: bool = False,
        wire_assistant_source: WireAssistantSource = WireAssistantSource.CHAT,
    ) -> None:
        visible = user_visible_assistant_text(text)
        if visible is None:
            return
        ready = await self.output_queue.append_visible_message(
            OutputQueueAppendInput(
                kind=kind,
                batch_id=self.batch.batch_id,
                text=visible,
                message_ids=self._output_correlation_message_ids(),
                trace_id=trace_id,
                langsmith_trace_id=langsmith_trace_id,
                langsmith_run_id=langsmith_run_id,
                turn_recall=turn_recall,
                tool_background_started=tool_background_started,
                wire_assistant_source=wire_assistant_source,
                generated_images=(
                    _generated_image_refs_since(
                        self.store,
                        self.image_asset_baseline,
                    )
                    if kind == OutputMessageKind.USER_REPLY
                    else ()
                ),
            )
        )
        self.persisted_ids.append(ready.message_id)


class _DomainToolBackgroundAppendSink:
    """Bridges background tool-loop events into the outbound queue.

    Tool work may emit user-visible follow-ups from a worker thread; this sink
    accepts those events synchronously and drains them asynchronously into the
    same outbound appender used for foreground lines.
    """

    def __init__(
        self, *, appender: _UserVisibleOutputAppender, trace_id: str
    ) -> None:
        self._appender = appender
        self._trace_id = trace_id
        self._pending: asyncio.Queue[ToolOutputEvent | None] = asyncio.Queue()
        self._drainer: asyncio.Task[None] | None = None

    def __call__(self, event: ToolOutputEvent) -> None:
        if not event.output_to_user:
            return
        if user_visible_assistant_text(event.text) is None:
            return
        self._ensure_drainer()
        self._pending.put_nowait(event)

    def _ensure_drainer(self) -> None:
        if self._drainer is None:
            self._drainer = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        while True:
            event = await self._pending.get()
            if event is None:
                return
            await self._appender.append_visible_message(
                kind=OutputMessageKind.TOOL_BACKGROUND,
                text=event.text,
                trace_id=event.trace_id or self._trace_id,
                langsmith_trace_id=event.langsmith_trace_id,
                langsmith_run_id=event.langsmith_run_id,
                turn_recall=event.turn_recall,
                wire_assistant_source=WireAssistantSource.TOOL_BG,
            )

    async def flush(self) -> None:
        if self._drainer is None:
            return
        self._pending.put_nowait(_DRAIN_SENTINEL)
        await self._drainer
        self._drainer = None


@dataclass
class _PromptPlanToolLoopAcc:
    """Mutable LangSmith ids and tool list across prompt-plan tool rounds."""

    langsmith_trace_id: str
    langsmith_run_id: str
    loop_tools: list[Any]


@dataclass
class _PromptPlanInterimPersistState:
    """Mutable in-turn interim assistant persist counters."""

    round_index: int = 0
    skip_final_transcript_assistant_row: bool = False
    last_interim_assistant_msg_uuid: str | None = None


def _prompt_plan_message_had_tool_calls(message: Any) -> bool:
    tool_calls = (
        message.get("tool_calls")
        if isinstance(message, dict)
        else getattr(message, "tool_calls", None)
    )
    return bool(tool_calls or [])


async def _fetch_prompt_plan_initial_completion(
    *,
    llm_client: AsyncLlmClient,
    request_messages: list[dict[str, Any]],
    loop_tools: list[Any],
    tool_choice: Any,
    chat_model: str,
    langsmith_extra: dict[str, Any],
    high_reasoning: bool,
) -> tuple[Any, list[dict[str, Any]], _PromptPlanToolLoopAcc, float]:
    """First chat completion for a prompt-plan tool loop."""
    t_api = time.perf_counter()
    initial_resp = await llm_client.chat_completion(
        messages=request_messages,
        tools=loop_tools,
        tool_choice=tool_choice,
        model=chat_model,
        langsmith_extra=langsmith_extra,
        high_reasoning=high_reasoning,
    )
    working_messages = deepcopy(request_messages)
    acc = _PromptPlanToolLoopAcc(
        langsmith_trace_id=langsmith_trace_id_from_completion(initial_resp) or "",
        langsmith_run_id=langsmith_llm_run_id_from_completion(initial_resp) or "",
        loop_tools=list(loop_tools),
    )
    return initial_resp, working_messages, acc, t_api


async def _prompt_plan_tool_execute(
    store: MemoryStore,
    name: str,
    raw_arguments: str,
    *,
    write_allowlist: frozenset[str] | None,
    repository_only_store_text: bool,
) -> tuple[str, str | None]:
    result = await repl_execute_tool_call(
        store,
        name,
        raw_arguments,
        write_allowlist=write_allowlist,
        repository_only_store_text=repository_only_store_text,
    )
    return result, None


async def _prompt_plan_tool_continue_chat(
    *,
    llm_client: AsyncLlmClient,
    messages_with_tool_results: list[dict[str, Any]],
    acc: _PromptPlanToolLoopAcc,
    tool_choice: Any,
    chat_model: str,
    langsmith_extra: dict[str, Any],
    high_reasoning: bool,
) -> tuple[Any, str | None]:
    next_resp = await llm_client.chat_completion(
        messages=messages_with_tool_results,
        tools=acc.loop_tools,
        tool_choice=tool_choice,
        model=chat_model,
        langsmith_extra=langsmith_extra,
        high_reasoning=high_reasoning,
    )
    tid = langsmith_trace_id_from_completion(next_resp)
    rid = langsmith_llm_run_id_from_completion(next_resp)
    if tid:
        acc.langsmith_trace_id = tid
    if rid:
        acc.langsmith_run_id = rid
    return next_resp, tid


async def _prompt_plan_refresh_tools_after_append(
    *,
    messages_with_tool_results: list[dict[str, Any]],
    acc: _PromptPlanToolLoopAcc,
    after_tool_messages_appended: Any,
) -> None:
    if after_tool_messages_appended is None:
        return
    refreshed = await after_tool_messages_appended(messages_with_tool_results)
    if refreshed is not None:
        acc.loop_tools = refreshed


def _append_prompt_plan_interim_assistant_transcript(
    *,
    store: MemoryStore,
    transcript_rel: str,
    body: str,
    trace_id: str,
    user_msg_uuid: str,
) -> str:
    assistant_msg_uuid = str(uuid.uuid4())
    store.append_jsonl_record(
        transcript_rel,
        {
            "role": "assistant",
            "content": body,
            "ts": utc_iso_ts(),
            "uuid": assistant_msg_uuid,
            "reply_to": user_msg_uuid,
            "source": "chat",
            "trace_id": trace_id,
        },
    )
    return assistant_msg_uuid


async def _emit_prompt_plan_interim_output_if_needed(
    *,
    interim_output_sink: Any,
    emit_every_round: bool,
    had_tool_calls: bool,
    body: str,
    user_msg_uuid: str,
    trace_id: str,
    langsmith_trace_id: str,
    langsmith_run_id: str,
    round_index: int,
    assistant_msg_uuid: str,
) -> None:
    if interim_output_sink is None:
        return
    if not (emit_every_round or had_tool_calls):
        return
    await interim_output_sink(
        InTurnInterimOutput(
            text=body,
            user_msg_uuid=user_msg_uuid,
            trace_id=trace_id,
            langsmith_trace_id=langsmith_trace_id,
            langsmith_run_id=langsmith_run_id,
            round_index=round_index,
            had_tool_calls=had_tool_calls,
            assistant_msg_uuid=assistant_msg_uuid,
        )
    )


def _warn_prompt_plan_missing_visible_text_with_tool_calls(
    *,
    message: Any,
    trace_id: str,
    round_index: int,
) -> None:
    if not _prompt_plan_message_had_tool_calls(message):
        return
    logger.warning(
        "in_turn_visible_text_missing trace_id={} round_index={}",
        trace_id,
        round_index,
    )


def _append_prompt_plan_interim_transcript_and_update_state(
    *,
    message: Any,
    store: MemoryStore,
    transcript_rel: str,
    body: str,
    trace_id: str,
    user_msg_uuid: str,
    state: _PromptPlanInterimPersistState,
) -> tuple[str, bool]:
    had_tool_calls = _prompt_plan_message_had_tool_calls(message)
    assistant_msg_uuid = _append_prompt_plan_interim_assistant_transcript(
        store=store,
        transcript_rel=transcript_rel,
        body=body,
        trace_id=trace_id,
        user_msg_uuid=user_msg_uuid,
    )
    state.last_interim_assistant_msg_uuid = assistant_msg_uuid
    if not had_tool_calls:
        state.skip_final_transcript_assistant_row = True
    return assistant_msg_uuid, had_tool_calls


async def _append_and_emit_prompt_plan_interim_assistant_round(
    message: Any,
    *,
    body: str,
    store: MemoryStore,
    transcript_rel: str,
    trace_id: str,
    user_msg_uuid: str,
    langsmith_trace_id: str,
    langsmith_run_id: str,
    interim_output_sink: Any,
    emit_every_round: bool,
    state: _PromptPlanInterimPersistState,
) -> None:
    """Persist one visible interim assistant round, then emit user-visible output."""
    assistant_msg_uuid, had_tool_calls = (
        _append_prompt_plan_interim_transcript_and_update_state(
            message=message,
            store=store,
            transcript_rel=transcript_rel,
            body=body,
            trace_id=trace_id,
            user_msg_uuid=user_msg_uuid,
            state=state,
        )
    )
    await _emit_prompt_plan_interim_output_if_needed(
        interim_output_sink=interim_output_sink,
        emit_every_round=emit_every_round,
        had_tool_calls=had_tool_calls,
        body=body,
        user_msg_uuid=user_msg_uuid,
        trace_id=trace_id,
        langsmith_trace_id=langsmith_trace_id,
        langsmith_run_id=langsmith_run_id,
        round_index=state.round_index,
        assistant_msg_uuid=assistant_msg_uuid,
    )


async def _persist_prompt_plan_interim_assistant(
    message: Any,
    *,
    store: MemoryStore,
    transcript_rel: str,
    trace_id: str,
    user_msg_uuid: str,
    langsmith_trace_id: str,
    langsmith_run_id: str,
    interim_output_sink: Any,
    emit_every_round: bool,
    state: _PromptPlanInterimPersistState,
) -> None:
    state.round_index += 1
    body = resolve_in_turn_assistant_visible_text(message)
    if body is None:
        _warn_prompt_plan_missing_visible_text_with_tool_calls(
            message=message,
            trace_id=trace_id,
            round_index=state.round_index,
        )
        return
    await _append_and_emit_prompt_plan_interim_assistant_round(
        message=message,
        body=body,
        store=store,
        transcript_rel=transcript_rel,
        trace_id=trace_id,
        user_msg_uuid=user_msg_uuid,
        langsmith_trace_id=langsmith_trace_id,
        langsmith_run_id=langsmith_run_id,
        interim_output_sink=interim_output_sink,
        emit_every_round=emit_every_round,
        state=state,
    )


@dataclass
class _PromptPlanOpenAiLoopHandlers:
    """Callbacks for ``resolve_openai_tool_call_loop_async`` in a prompt-plan tool loop."""

    execute_tool_call: Callable[[str, str], Any]
    continue_chat: Callable[[list[dict[str, Any]]], Any]
    after_tool_messages_appended: Callable[[list[dict[str, Any]]], Any]
    on_assistant_message: Callable[[Any], Any]


@dataclass(frozen=True)
class _PromptPlanOpenAiLoopBindContext:
    """Immutable closure inputs for one prompt-plan OpenAI tool loop."""

    store: MemoryStore
    transcript_rel: str
    trace_id: str
    user_msg_uuid: str
    write_allowlist: frozenset[str] | None
    repository_only_store_text: bool
    tool_choice: Any
    high_reasoning: bool
    after_append_hook: Callable[[list[dict[str, Any]]], Any] | None
    llm_client: AsyncLlmClient
    chat_model: str
    langsmith_extra: dict[str, Any]
    interim_output_sink: Any


async def _prompt_plan_openai_loop_execute_tool_call(
    *,
    store: MemoryStore,
    name: str,
    raw_arguments: str,
    write_allowlist: frozenset[str] | None,
    repository_only_store_text: bool,
) -> tuple[str, str | None]:
    return await _prompt_plan_tool_execute(
        store,
        name,
        raw_arguments,
        write_allowlist=write_allowlist,
        repository_only_store_text=repository_only_store_text,
    )


async def _prompt_plan_openai_loop_continue_chat(
    *,
    llm_client: AsyncLlmClient,
    messages_with_tool_results: list[dict[str, Any]],
    acc: _PromptPlanToolLoopAcc,
    tool_choice: Any,
    chat_model: str,
    langsmith_extra: dict[str, Any],
    high_reasoning: bool,
) -> tuple[Any, str | None]:
    return await _prompt_plan_tool_continue_chat(
        llm_client=llm_client,
        messages_with_tool_results=messages_with_tool_results,
        acc=acc,
        tool_choice=tool_choice,
        chat_model=chat_model,
        langsmith_extra=langsmith_extra,
        high_reasoning=high_reasoning,
    )


async def _prompt_plan_openai_loop_after_tool_append(
    *,
    messages_with_tool_results: list[dict[str, Any]],
    acc: _PromptPlanToolLoopAcc,
    after_tool_messages_appended: Callable[[list[dict[str, Any]]], Any] | None,
) -> None:
    await _prompt_plan_refresh_tools_after_append(
        messages_with_tool_results=messages_with_tool_results,
        acc=acc,
        after_tool_messages_appended=after_tool_messages_appended,
    )


async def _prompt_plan_openai_loop_on_assistant_message(
    message: Any,
    *,
    store: MemoryStore,
    transcript_rel: str,
    trace_id: str,
    user_msg_uuid: str,
    acc: _PromptPlanToolLoopAcc,
    interim_output_sink: Any,
    interim_state: _PromptPlanInterimPersistState,
) -> None:
    await _persist_prompt_plan_interim_assistant(
        message,
        store=store,
        transcript_rel=transcript_rel,
        trace_id=trace_id,
        user_msg_uuid=user_msg_uuid,
        langsmith_trace_id=acc.langsmith_trace_id,
        langsmith_run_id=acc.langsmith_run_id,
        interim_output_sink=interim_output_sink,
        emit_every_round=True,
        state=interim_state,
    )


def _prompt_plan_openai_loop_bind_context(
    *,
    store: MemoryStore,
    context: AgenticLoopContext,
    llm_client: AsyncLlmClient,
    interim_output_sink: Any,
    prompt_plan: Any,
    chat_model: str,
    langsmith_extra: dict[str, Any],
    execution: Any,
) -> _PromptPlanOpenAiLoopBindContext:
    return _PromptPlanOpenAiLoopBindContext(
        store=store,
        transcript_rel=context.transcript_rel,
        trace_id=context.trace_id,
        user_msg_uuid=context.user_msg_uuid,
        write_allowlist=execution.write_allowlist,
        repository_only_store_text=context.repository_only_store_text,
        tool_choice=prompt_plan.tool_choice,
        high_reasoning=execution.high_reasoning,
        after_append_hook=context.after_tool_messages_appended,
        llm_client=llm_client,
        chat_model=chat_model,
        langsmith_extra=langsmith_extra,
        interim_output_sink=interim_output_sink,
    )


async def _prompt_plan_bound_execute_tool_call(
    bind: _PromptPlanOpenAiLoopBindContext,
    name: str,
    raw_arguments: str,
) -> tuple[str, str | None]:
    return await _prompt_plan_openai_loop_execute_tool_call(
        store=bind.store,
        name=name,
        raw_arguments=raw_arguments,
        write_allowlist=bind.write_allowlist,
        repository_only_store_text=bind.repository_only_store_text,
    )


async def _prompt_plan_bound_continue_chat(
    bind: _PromptPlanOpenAiLoopBindContext,
    acc: _PromptPlanToolLoopAcc,
    messages_with_tool_results: list[dict[str, Any]],
) -> tuple[Any, str | None]:
    return await _prompt_plan_openai_loop_continue_chat(
        llm_client=bind.llm_client,
        messages_with_tool_results=messages_with_tool_results,
        acc=acc,
        tool_choice=bind.tool_choice,
        chat_model=bind.chat_model,
        langsmith_extra=bind.langsmith_extra,
        high_reasoning=bind.high_reasoning,
    )


async def _prompt_plan_bound_after_tool_messages_appended(
    bind: _PromptPlanOpenAiLoopBindContext,
    acc: _PromptPlanToolLoopAcc,
    messages_with_tool_results: list[dict[str, Any]],
) -> None:
    await _prompt_plan_openai_loop_after_tool_append(
        messages_with_tool_results=messages_with_tool_results,
        acc=acc,
        after_tool_messages_appended=bind.after_append_hook,
    )


async def _prompt_plan_bound_on_assistant_message(
    bind: _PromptPlanOpenAiLoopBindContext,
    acc: _PromptPlanToolLoopAcc,
    interim_state: _PromptPlanInterimPersistState,
    message: Any,
) -> None:
    await _prompt_plan_openai_loop_on_assistant_message(
        message,
        store=bind.store,
        transcript_rel=bind.transcript_rel,
        trace_id=bind.trace_id,
        user_msg_uuid=bind.user_msg_uuid,
        acc=acc,
        interim_output_sink=bind.interim_output_sink,
        interim_state=interim_state,
    )


def _prompt_plan_build_openai_tool_loop_handlers(
    *,
    bind: _PromptPlanOpenAiLoopBindContext,
    acc: _PromptPlanToolLoopAcc,
    interim_state: _PromptPlanInterimPersistState,
) -> _PromptPlanOpenAiLoopHandlers:
    async def execute_tool_call(
        name: str, raw_arguments: str
    ) -> tuple[str, str | None]:
        return await _prompt_plan_bound_execute_tool_call(bind, name, raw_arguments)

    async def continue_chat(
        messages_with_tool_results: list[dict[str, Any]],
    ) -> tuple[Any, str | None]:
        return await _prompt_plan_bound_continue_chat(
            bind, acc, messages_with_tool_results
        )

    async def after_tool_messages_appended(
        messages_with_tool_results: list[dict[str, Any]],
    ) -> None:
        await _prompt_plan_bound_after_tool_messages_appended(
            bind, acc, messages_with_tool_results
        )

    async def on_assistant_message(message: Any) -> None:
        await _prompt_plan_bound_on_assistant_message(
            bind, acc, interim_state, message
        )

    return _PromptPlanOpenAiLoopHandlers(
        execute_tool_call=execute_tool_call,
        continue_chat=continue_chat,
        after_tool_messages_appended=after_tool_messages_appended,
        on_assistant_message=on_assistant_message,
    )


async def _invoke_prompt_plan_openai_tool_call_loop(
    *,
    initial_resp: Any,
    working_messages: list[dict[str, Any]],
    max_tool_call_rounds: int,
    acc: _PromptPlanToolLoopAcc,
    interim_state: _PromptPlanInterimPersistState,
    store: MemoryStore,
    context: AgenticLoopContext,
    llm_client: AsyncLlmClient,
    interim_output_sink: Any,
    prompt_plan: Any,
    chat_model: str,
    langsmith_extra: dict[str, Any],
    execution: Any,
) -> Any:
    bind = _prompt_plan_openai_loop_bind_context(
        store=store,
        context=context,
        llm_client=llm_client,
        interim_output_sink=interim_output_sink,
        prompt_plan=prompt_plan,
        chat_model=chat_model,
        langsmith_extra=langsmith_extra,
        execution=execution,
    )
    handlers = _prompt_plan_build_openai_tool_loop_handlers(
        bind=bind,
        acc=acc,
        interim_state=interim_state,
    )
    return await resolve_openai_tool_call_loop_async(
        response=initial_resp,
        openai_messages=working_messages,
        max_tool_call_rounds=max_tool_call_rounds,
        execute_tool_call=handlers.execute_tool_call,
        continue_chat=handlers.continue_chat,
        build_assistant_tool_call_message=openai_assistant_message_dict,
        insert_system_message=insert_openai_system_message,
        initial_trace_id=acc.langsmith_trace_id or None,
        after_tool_messages_appended=handlers.after_tool_messages_appended,
        on_assistant_message=handlers.on_assistant_message,
    )


async def _run_prompt_plan_openai_tool_call_loop(
    *,
    context: AgenticLoopContext,
    store: MemoryStore,
    llm_client: AsyncLlmClient,
    interim_output_sink: Any,
    max_tool_call_rounds: int,
    initial_resp: Any,
    working_messages: list[dict[str, Any]],
    acc: _PromptPlanToolLoopAcc,
    prompt_plan: Any,
    chat_model: str,
    langsmith_extra: dict[str, Any],
    execution: Any,
) -> tuple[Any, _PromptPlanToolLoopAcc, _PromptPlanInterimPersistState]:
    """OpenAI tool rounds for one in-turn prompt-plan loop."""
    interim_state = _PromptPlanInterimPersistState()
    loop_result = await _invoke_prompt_plan_openai_tool_call_loop(
        initial_resp=initial_resp,
        working_messages=working_messages,
        max_tool_call_rounds=max_tool_call_rounds,
        acc=acc,
        interim_state=interim_state,
        store=store,
        context=context,
        llm_client=llm_client,
        interim_output_sink=interim_output_sink,
        prompt_plan=prompt_plan,
        chat_model=chat_model,
        langsmith_extra=langsmith_extra,
        execution=execution,
    )
    if loop_result.trace_id:
        acc.langsmith_trace_id = loop_result.trace_id
    return loop_result, acc, interim_state


def _in_turn_sync_tool_loop_result_from_prompt_plan_loop(
    *,
    loop_result: Any,
    acc: _PromptPlanToolLoopAcc,
    interim_state: _PromptPlanInterimPersistState,
    chat_model: str,
    t_api: float,
    trace_id: str,
) -> InTurnSyncToolLoopResult:
    final_msg = loop_result.response.choices[0].message
    last_text = (final_msg.content or "").strip()
    approx_ctx_chars = sum(
        len(str(m.get("content") or "")) for m in loop_result.messages
    )
    logger.info(
        "prompt_plan_tool_loop llm_done model={} chat_completions_ms={:.0f} "
        "approx_ctx_chars={} trace_id={}",
        chat_model,
        (time.perf_counter() - t_api) * 1000.0,
        approx_ctx_chars,
        trace_id,
    )
    return InTurnSyncToolLoopResult(
        assistant_text=last_text,
        langsmith_trace_id=acc.langsmith_trace_id,
        langsmith_run_id=acc.langsmith_run_id,
        skip_final_transcript_assistant_row=(
            interim_state.skip_final_transcript_assistant_row
        ),
        last_interim_assistant_msg_uuid=(
            interim_state.last_interim_assistant_msg_uuid
        ),
        loop_persisted_user_transcript=True,
    )


def _prompt_plan_tool_loop_wired_request_messages(
    prompt_plan: PromptPlan,
    user_text: str,
) -> list[dict[str, Any]]:
    """OpenAI wire messages for a prompt-plan tool loop, with runtime system clauses."""
    request_messages = prompt_messages_to_openai_dicts(prompt_plan.messages)
    apply_agentic_loop_runtime_system_clauses(
        openai_messages=request_messages,
        user_text=user_text,
    )
    return request_messages


async def _prompt_plan_tool_loop_through_openai_rounds(
    context: AgenticLoopContext,
    *,
    store: MemoryStore,
    llm_client: AsyncLlmClient,
    interim_output_sink: Any,
    max_tool_call_rounds: int,
    prompt_plan: PromptPlan,
    chat_model: str,
    langsmith_extra: dict[str, Any],
    execution: Any,
) -> tuple[Any, _PromptPlanToolLoopAcc, _PromptPlanInterimPersistState, float]:
    """Initial completion plus OpenAI tool rounds for one prompt-plan in-turn loop."""
    request_messages = _prompt_plan_tool_loop_wired_request_messages(
        prompt_plan,
        context.user_text,
    )
    initial_resp, working_messages, acc, t_api = (
        await _fetch_prompt_plan_initial_completion(
            llm_client=llm_client,
            request_messages=request_messages,
            loop_tools=list(prompt_plan.tools),
            tool_choice=prompt_plan.tool_choice,
            chat_model=chat_model,
            langsmith_extra=langsmith_extra,
            high_reasoning=execution.high_reasoning,
        )
    )
    loop_result, acc, interim_state = await _run_prompt_plan_openai_tool_call_loop(
        context=context,
        store=store,
        llm_client=llm_client,
        interim_output_sink=interim_output_sink,
        max_tool_call_rounds=max_tool_call_rounds,
        initial_resp=initial_resp,
        working_messages=working_messages,
        acc=acc,
        prompt_plan=prompt_plan,
        chat_model=chat_model,
        langsmith_extra=langsmith_extra,
        execution=execution,
    )
    return loop_result, acc, interim_state, t_api


def _prompt_plan_tool_loop_foreground_langsmith_extra(
    context: AgenticLoopContext,
) -> dict[str, Any]:
    """LangSmith extras for one in-turn prompt-plan tool loop."""
    execution = context.execution
    return context.langsmith.turn_slice.foreground_invocation_extra(
        source=execution.foreground_source.value,
        extra_metadata=None,
    )


async def _run_prompt_plan_tool_loop(
    context: AgenticLoopContext,
    *,
    store: MemoryStore,
    llm_client: AsyncLlmClient,
    interim_output_sink,
    max_tool_call_rounds: int,
) -> InTurnSyncToolLoopResult:
    """Single-LLM tool loop using ``PromptPlan`` wire messages owned by this loop.

    TODO(#3629): Stop converting PromptPlan to wire dicts here; pass plan into AsyncLlmClient.
    TODO(#3630): Build langsmith_extra from LlmInvocationContext, not call-site dicts.
    """
    assert context.prompt_plan is not None
    execution = context.execution
    trace_id = context.trace_id
    prompt_plan = context.prompt_plan
    chat_model = llm_client.resolve_model("chat")
    langsmith_extra = _prompt_plan_tool_loop_foreground_langsmith_extra(context)
    loop_result, acc, interim_state, t_api = (
        await _prompt_plan_tool_loop_through_openai_rounds(
            context,
            store=store,
            llm_client=llm_client,
            interim_output_sink=interim_output_sink,
            max_tool_call_rounds=max_tool_call_rounds,
            prompt_plan=prompt_plan,
            chat_model=chat_model,
            langsmith_extra=langsmith_extra,
            execution=execution,
        )
    )
    return _in_turn_sync_tool_loop_result_from_prompt_plan_loop(
        loop_result=loop_result,
        acc=acc,
        interim_state=interim_state,
        chat_model=chat_model,
        t_api=t_api,
        trace_id=trace_id,
    )


@dataclass(frozen=True)
class _ChatOnlyTrackEnvelope:
    """Downlink kind and structured-output schema for one chat-only track."""

    downlink_kind: OutputMessageKind
    response_format: dict[str, Any] | None


@dataclass(frozen=True)
class _ChatOnlyAssistantParse:
    """Parsed assistant body and transcript flags from one chat-only completion."""

    assistant_text: str
    skip_final_transcript_assistant_row: bool
    significance_meta: dict[str, Any] | None
    turn_recall: str | None


def _resolve_chat_only_track_envelope(
    track: CompanionTurnTrack,
) -> _ChatOnlyTrackEnvelope:
    match track:
        case CompanionTurnTrack.INNER_TICK_PROACTIVE_CHAT:
            return _ChatOnlyTrackEnvelope(
                downlink_kind=OutputMessageKind.PROACTIVE,
                response_format=PROACTIVE_CHAT_RESPONSE_FORMAT,
            )
        case CompanionTurnTrack.INNER_TICK_SCHEDULED:
            return _ChatOnlyTrackEnvelope(
                downlink_kind=OutputMessageKind.SCHEDULED,
                response_format=PROACTIVE_CHAT_RESPONSE_FORMAT,
            )
        case CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING:
            return _ChatOnlyTrackEnvelope(
                downlink_kind=OutputMessageKind.USER_REPLY,
                response_format=DUAL_LLM_CHAT_RESPONSE_FORMAT,
            )
        case _:
            return _ChatOnlyTrackEnvelope(
                downlink_kind=OutputMessageKind.USER_REPLY,
                response_format=None,
            )


async def _invoke_chat_only_prompt_plan_llm(
    *,
    llm_client: AsyncLlmClient,
    track: CompanionTurnTrack,
    request_messages: list[dict[str, Any]],
    chat_model: str,
    response_format: dict[str, Any] | None,
    llm_scene: str,
    langsmith_extra: dict[str, Any],
    high_reasoning: bool,
    trace_id: str,
) -> Any:
    match track:
        case CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING:
            greet_cfg = (
                global_config_loaded_from_config_yaml.agent.companion_harness.implicit_sign_on_greeting
            )
            return await llm_client.chat_completion_with_retrial(
                messages=request_messages,
                model=chat_model,
                tools=None,
                tool_choice=None,
                response_format=response_format,
                scene=llm_scene,
                langsmith_extra=langsmith_extra,
                high_reasoning=high_reasoning,
                max_attempts=int(greet_cfg.llm_max_attempts),
                per_attempt_timeout_sec=float(greet_cfg.llm_timeout_sec),
                trace_id=trace_id,
                attempt_log_label="implicit_sign_on_greeting",
            )
        case _:
            return await llm_client.chat_completion(
                messages=request_messages,
                model=chat_model,
                tools=None,
                response_format=response_format,
                langsmith_extra=langsmith_extra,
                high_reasoning=high_reasoning,
                scene=llm_scene,
            )


def _parse_chat_only_proactive_assistant_message(msg: Any) -> _ChatOnlyAssistantParse:
    """Proactive inner-tick tracks: omit transcript row when output_to_user is false."""
    proactive_split = split_proactive_chat_message(msg)
    if proactive_split.output_to_user:
        return _ChatOnlyAssistantParse(
            assistant_text=proactive_split.visible_text,
            skip_final_transcript_assistant_row=False,
            significance_meta=None,
            turn_recall=None,
        )
    return _ChatOnlyAssistantParse(
        assistant_text="",
        skip_final_transcript_assistant_row=True,
        significance_meta=None,
        turn_recall=None,
    )


def _parse_chat_only_greeting_assistant_message(
    msg: Any,
    trace_id: str,
) -> _ChatOnlyAssistantParse:
    """Implicit sign-on greeting under dual-LLM structured envelope."""
    dual_split = split_dual_llm_chat_branch_message(msg)
    if dual_split.output_to_user is False:
        logger.warning(
            "chat_only_prompt_plan dual_llm envelope output_to_user=false "
            "trace_id={} (expected true for greeting)",
            trace_id,
        )
    return _ChatOnlyAssistantParse(
        assistant_text=dual_split.visible_text,
        skip_final_transcript_assistant_row=False,
        significance_meta=dual_split.significance_meta,
        turn_recall=dual_split.turn_recall,
    )


def _parse_chat_only_assistant_message(
    track: CompanionTurnTrack,
    msg: Any,
    trace_id: str,
) -> _ChatOnlyAssistantParse:
    match track:
        case (
            CompanionTurnTrack.INNER_TICK_PROACTIVE_CHAT
            | CompanionTurnTrack.INNER_TICK_SCHEDULED
        ):
            return _parse_chat_only_proactive_assistant_message(msg)
        case CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING:
            return _parse_chat_only_greeting_assistant_message(msg, trace_id)
        case _:
            return _ChatOnlyAssistantParse(
                assistant_text=(msg.content or "").strip(),
                skip_final_transcript_assistant_row=False,
                significance_meta=None,
                turn_recall=None,
            )


def _build_chat_only_prompt_plan_request(
    context: AgenticLoopContext,
) -> tuple[CompanionTurnTrack, list[dict[str, Any]], dict[str, Any]]:
    """OpenAI request messages and LangSmith extra for chat-only tracks."""
    assert context.prompt_plan is not None
    track = context.companion_turn_track
    execution = context.execution
    request_messages = prompt_messages_to_openai_dicts(
        context.prompt_plan.messages
    )
    apply_agentic_loop_runtime_system_clauses(
        openai_messages=request_messages,
        user_text=context.user_text,
    )
    langsmith_extra = context.langsmith.turn_slice.foreground_invocation_extra(
        source=execution.foreground_source.value,
        extra_metadata=None,
    )
    return track, request_messages, langsmith_extra


async def _append_chat_only_visible_assistant_line(
    *,
    track: CompanionTurnTrack,
    envelope: _ChatOnlyTrackEnvelope,
    parsed: _ChatOnlyAssistantParse,
    appender: _UserVisibleOutputAppender,
    trace_id: str,
    langsmith_trace_id: str,
    langsmith_run_id: str,
) -> None:
    if not parsed.assistant_text:
        return
    wire_source = (
        WireAssistantSource.GREETING
        if track == CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING
        else WireAssistantSource.CHAT
    )
    await appender.append_visible_message(
        kind=envelope.downlink_kind,
        text=parsed.assistant_text,
        trace_id=trace_id,
        langsmith_trace_id=langsmith_trace_id,
        langsmith_run_id=langsmith_run_id,
        turn_recall=parsed.turn_recall,
        wire_assistant_source=wire_source,
    )


def _chat_only_prompt_plan_loop_result(
    parsed: _ChatOnlyAssistantParse,
    *,
    langsmith_trace_id: str,
    langsmith_run_id: str,
) -> InTurnSyncToolLoopResult:
    return InTurnSyncToolLoopResult(
        assistant_text=parsed.assistant_text,
        langsmith_trace_id=langsmith_trace_id,
        langsmith_run_id=langsmith_run_id,
        skip_final_transcript_assistant_row=(
            parsed.skip_final_transcript_assistant_row
        ),
        last_interim_assistant_msg_uuid=None,
        loop_persisted_user_transcript=False,
        significance_meta=parsed.significance_meta,
        turn_recall=parsed.turn_recall,
    )


def _chat_only_prompt_plan_langsmith_ids_from_completion(
    resp: Any,
) -> tuple[str, str]:
    return (
        langsmith_trace_id_from_completion(resp) or "",
        langsmith_llm_run_id_from_completion(resp) or "",
    )


def _log_chat_only_prompt_plan_llm_done(
    *,
    chat_model: str,
    t_api: float,
    request_messages: list[dict[str, Any]],
    trace_id: str,
    track: CompanionTurnTrack,
) -> None:
    approx_ctx_chars = sum(
        len(str(m.get("content") or "")) for m in request_messages
    )
    logger.info(
        "chat_only_prompt_plan llm_done model={} chat_completions_ms={:.0f} "
        "approx_ctx_chars={} trace_id={} track={}",
        chat_model,
        (time.perf_counter() - t_api) * 1000.0,
        approx_ctx_chars,
        trace_id,
        track.value,
    )


async def _finalize_chat_only_prompt_plan_after_llm(
    *,
    context: AgenticLoopContext,
    track: CompanionTurnTrack,
    request_messages: list[dict[str, Any]],
    chat_model: str,
    envelope: _ChatOnlyTrackEnvelope,
    resp: Any,
    t_api: float,
    appender: _UserVisibleOutputAppender,
) -> InTurnSyncToolLoopResult:
    langsmith_trace_acc, langsmith_llm_run_acc = (
        _chat_only_prompt_plan_langsmith_ids_from_completion(resp)
    )
    parsed = _parse_chat_only_assistant_message(
        track,
        resp.choices[0].message,
        context.trace_id,
    )
    _log_chat_only_prompt_plan_llm_done(
        chat_model=chat_model,
        t_api=t_api,
        request_messages=request_messages,
        trace_id=context.trace_id,
        track=track,
    )
    await _append_chat_only_visible_assistant_line(
        track=track,
        envelope=envelope,
        parsed=parsed,
        appender=appender,
        trace_id=context.trace_id,
        langsmith_trace_id=langsmith_trace_acc,
        langsmith_run_id=langsmith_llm_run_acc,
    )
    return _chat_only_prompt_plan_loop_result(
        parsed,
        langsmith_trace_id=langsmith_trace_acc,
        langsmith_run_id=langsmith_llm_run_acc,
    )


async def _run_chat_only_prompt_plan(
    context: AgenticLoopContext,
    *,
    llm_client: AsyncLlmClient,
    appender: _UserVisibleOutputAppender,
) -> InTurnSyncToolLoopResult:
    """Single chat completion (no tools) for greeting and inner-tick chat-only tracks.

    Mirrors the legacy single-shot contract per track: greeting completes under the
    dual-LLM structured envelope (significance + turn_recall), proactive and
    scheduled complete under the proactive envelope (``output_to_user`` may silence
    the turn), matching each track's structured-output prompt contract.
    """
    assert context.prompt_plan is not None
    track, request_messages, langsmith_extra = (
        _build_chat_only_prompt_plan_request(context)
    )
    execution = context.execution
    chat_model = llm_client.resolve_model("chat")
    envelope = _resolve_chat_only_track_envelope(track)
    t_api = time.perf_counter()
    resp = await _invoke_chat_only_prompt_plan_llm(
        llm_client=llm_client,
        track=track,
        request_messages=request_messages,
        chat_model=chat_model,
        response_format=envelope.response_format,
        llm_scene=execution.llm_scene.value,
        langsmith_extra=langsmith_extra,
        high_reasoning=execution.high_reasoning,
        trace_id=context.trace_id,
    )
    return await _finalize_chat_only_prompt_plan_after_llm(
        context=context,
        track=track,
        request_messages=request_messages,
        chat_model=chat_model,
        envelope=envelope,
        resp=resp,
        t_api=t_api,
        appender=appender,
    )


def _dual_llm_foreground_chat_input_from_agentic_context(
    *,
    context: AgenticLoopContext,
    llm_client: LlmClient,
    chat_msgs: list[dict[str, Any]],
    tool_msgs: list[dict[str, Any]],
) -> DualLlmForegroundChatInput:
    execution = context.execution
    chat_model = llm_client.resolve_model("chat")
    return DualLlmForegroundChatInput(
        llm_client=llm_client,
        chat_msgs=chat_msgs,
        tool_msgs=tool_msgs,
        chat_model=chat_model,
        langsmith_slice=context.langsmith.turn_slice,
        foreground_scene=execution.llm_scene.value,
        high_reasoning=execution.high_reasoning,
        trace_id=context.trace_id,
        skip_foreground_envelope=execution.skip_foreground_envelope,
        langsmith_trace_id=context.langsmith.trace_id,
        langsmith_run_id=context.langsmith.run_id,
    )


async def _append_dual_llm_foreground_visible_reply(
    *,
    fg_result: DualLlmForegroundChatResult,
    appender: _UserVisibleOutputAppender,
    trace_id: str,
) -> None:
    fg_text = fg_result.assistant_text.strip()
    if not fg_text:
        return
    await appender.append_visible_message(
        kind=OutputMessageKind.USER_REPLY,
        text=fg_text,
        trace_id=trace_id,
        langsmith_trace_id=fg_result.langsmith_trace_id,
        langsmith_run_id=fg_result.langsmith_run_id,
        turn_recall=fg_result.turn_recall,
        tool_background_started=bool(fg_result.tool_msgs_for_bg),
    )


async def _run_dual_llm_foreground_phase(
    *,
    context: AgenticLoopContext,
    llm_client: LlmClient,
    appender: _UserVisibleOutputAppender,
) -> DualLlmForegroundChatResult:
    """Foreground dual-LLM envelope chat and optional user-visible foreground line."""
    assert (
        context.dual_llm_chat_msgs is not None
        and context.dual_llm_tool_msgs is not None
    )
    chat_msgs = list(context.dual_llm_chat_msgs)
    tool_msgs = list(context.dual_llm_tool_msgs)
    apply_agentic_loop_runtime_system_clauses(
        openai_messages=chat_msgs,
        user_text=context.user_text,
    )
    fg_input = _dual_llm_foreground_chat_input_from_agentic_context(
        context=context,
        llm_client=llm_client,
        chat_msgs=chat_msgs,
        tool_msgs=tool_msgs,
    )
    fg_result = await run_dual_llm_foreground_chat(fg_input)
    await _append_dual_llm_foreground_visible_reply(
        fg_result=fg_result,
        appender=appender,
        trace_id=context.trace_id,
    )
    return fg_result


def _dual_llm_tool_background_kickoff_inputs(
    *,
    context: AgenticLoopContext,
    llm_client: LlmClient,
    event_sink: _DomainToolBackgroundAppendSink,
    fg_result: DualLlmForegroundChatResult,
) -> _ToolBackgroundLoopKickoffInputs:
    assert context.companion_turn_track is not None
    execution = context.execution
    tool_model = llm_client.resolve_model("tool")
    return _ToolBackgroundLoopKickoffInputs(
        tool_model=tool_model,
        user_msg_uuid=context.user_msg_uuid,
        trace_id=context.trace_id,
        tools=list(context.openai_tools),
        on_event=event_sink,
        execute_tool_call_fn=execute_tool_call,
        chat_completion_sync=llm_client.chat_completions_sync,
        write_allowlist=execution.write_allowlist,
        repository_only_store_text=context.repository_only_store_text,
        suppress_user_delivery=execution.suppresses_user_delivery,
        skip_finish_envelope_routing=execution.skip_tool_bg_finish_routing,
        activity_label=execution.tool_bg_activity_label,
        llm_round_timeout_sec=llm_client.config.async_chat_front_timeout_sec,
        runtime_context=context.runtime_context,
        langsmith_slice=context.langsmith.turn_slice,
        companion_turn_track=context.companion_turn_track,
        force_tools_first_round=fg_result.force_tools_first_round,
    )


async def _run_dual_llm_tool_background_phase(
    *,
    store: MemoryStore,
    context: AgenticLoopContext,
    llm_client: LlmClient,
    appender: _UserVisibleOutputAppender,
    fg_result: DualLlmForegroundChatResult,
) -> bool:
    """Tool-path background loop; returns whether tool background was started."""
    event_sink = _DomainToolBackgroundAppendSink(
        appender=appender,
        trace_id=context.trace_id,
    )
    tool_background_started = bool(fg_result.tool_msgs_for_bg)
    kickoff_inputs = _dual_llm_tool_background_kickoff_inputs(
        context=context,
        llm_client=llm_client,
        event_sink=event_sink,
        fg_result=fg_result,
    )
    await run_tool_background_loop(
        memory_store=store,
        request_messages=list(fg_result.tool_msgs_for_bg),
        client=llm_client.sync_client_for_route("tool"),
        kickoff_inputs=kickoff_inputs,
    )
    await event_sink.flush()
    return tool_background_started


async def _run_single_llm_turn_sync_loop(
    context: AgenticLoopContext,
    *,
    store: MemoryStore,
    llm_client: AsyncLlmClient,
    appender: _UserVisibleOutputAppender,
) -> InTurnSyncToolLoopResult:
    """Run chat-only or tool-loop path for one single-LLM agentic turn."""

    execution = context.execution

    async def _emit_user_reply(interim: InTurnInterimOutput) -> None:
        await appender.append_visible_message(
            kind=OutputMessageKind.USER_REPLY,
            text=interim.text,
            trace_id=interim.trace_id,
            langsmith_trace_id=interim.langsmith_trace_id,
            langsmith_run_id=interim.langsmith_run_id,
        )

    if execution.max_tool_call_rounds == 0:
        return await _run_chat_only_prompt_plan(
            context,
            llm_client=llm_client,
            appender=appender,
        )
    return await _run_prompt_plan_tool_loop(
        context,
        store=store,
        llm_client=llm_client,
        interim_output_sink=(
            None if execution.suppresses_user_delivery else _emit_user_reply
        ),
        max_tool_call_rounds=execution.max_tool_call_rounds,
    )


def _user_visible_output_appender_for_turn(
    *,
    store: MemoryStore,
    context: AgenticLoopContext,
) -> _UserVisibleOutputAppender:
    """Outbound queue appender with image-asset baseline for one agentic turn."""
    return _UserVisibleOutputAppender(
        output_queue=context.output_queue,
        batch=context.user_message_batch,
        store=store,
        image_asset_baseline=len(list_image_asset_records(store)),
    )


def _agentic_loop_output_from_foreground(
    *,
    assistant_text: str,
    significance_meta: dict[str, Any] | None,
    turn_recall: str | None,
    langsmith_trace_id: str,
    langsmith_run_id: str,
    skip_final_transcript_assistant_row: bool,
    tool_background_started: bool,
    last_interim_assistant_msg_uuid: str | None,
    appender: _UserVisibleOutputAppender,
) -> AgenticLoopOutput:
    """Assemble loop output after foreground (and optional tool-bg) work."""
    return AgenticLoopOutput(
        assistant_text=assistant_text,
        significance_meta=significance_meta,
        turn_recall=turn_recall,
        langsmith_trace_id=langsmith_trace_id,
        langsmith_run_id=langsmith_run_id,
        skip_final_transcript_assistant_row=skip_final_transcript_assistant_row,
        tool_background_started=tool_background_started,
        last_interim_assistant_msg_uuid=last_interim_assistant_msg_uuid,
        output_message_ids=tuple(appender.persisted_ids),
    )


def _agentic_loop_output_from_in_turn_sync(
    sync_result: InTurnSyncToolLoopResult,
    appender: _UserVisibleOutputAppender,
) -> AgenticLoopOutput:
    """Map in-turn sync tool-loop result to queue-served turn output."""
    return _agentic_loop_output_from_foreground(
        assistant_text=sync_result.assistant_text,
        significance_meta=sync_result.significance_meta,
        turn_recall=sync_result.turn_recall,
        langsmith_trace_id=sync_result.langsmith_trace_id,
        langsmith_run_id=sync_result.langsmith_run_id,
        skip_final_transcript_assistant_row=sync_result.skip_final_transcript_assistant_row,
        tool_background_started=False,
        last_interim_assistant_msg_uuid=sync_result.last_interim_assistant_msg_uuid,
        appender=appender,
    )


class AgenticLoop:
    """Executes one queue-served user turn for bootstrap or settled chat.

    Single-model path runs in-turn tool rounds and streams each non-empty
    assistant line to the outbound queue immediately. Dual-model path runs
    foreground chat then optional background tool work with the same outbound
    streaming policy. Intended for turns that already have outbound queue and
    inbound batch correlation attached by the turn executor.

    TODO(#3456): User chat must not go silent while tools execute; deliver interim
    chat when the model omits content on tool rounds.

    TODO(#3470): Bootstrap outbound lines during tools should read like natural
    chat while working, not serial status broadcasts.

    TODO(#3402): Replace bootstrap-named interim callback types with a neutral
    per-round visible-text sink shared by queue and non-queue paths. Non-queue
    bootstrap is not a target for this sink (#3466 backup-only).
    """

    def __init__(
        self,
        *,
        store: MemoryStore,
        llm_client: AsyncLlmClient,
        legacy_llm_client: LlmClient,
    ) -> None:
        """Bind stable agent dependencies used across loop runs."""
        self.store = store
        self.llm_client = llm_client
        self.legacy_llm_client = legacy_llm_client

    async def run_single_llm_turn(
        self, *, context: AgenticLoopContext
    ) -> AgenticLoopOutput:
        """Execute one single-LLM turn; each non-empty assistant ``content`` → ``OutputQueue``."""
        _append_user_transcript_row(store=self.store, context=context)
        appender = _user_visible_output_appender_for_turn(
            store=self.store,
            context=context,
        )

        if context.prompt_plan is None:
            raise RuntimeError(
                "run_single_llm_turn requires prompt_plan; "
                "build context via PromptBuilder before invoking AgenticLoop"
            )
        sync_result = await _run_single_llm_turn_sync_loop(
            context,
            store=self.store,
            llm_client=self.llm_client,
            appender=appender,
        )
        return _agentic_loop_output_from_in_turn_sync(sync_result, appender)

    async def run_dual_llm_turn(
        self, *, context: AgenticLoopContext
    ) -> AgenticLoopOutput:
        """Execute one dual-LLM turn; foreground and tool-leg user-visible text → ``OutputQueue``."""
        assert (
            context.dual_llm_chat_msgs is not None
            and context.dual_llm_tool_msgs is not None
        )
        _append_user_transcript_row(store=self.store, context=context)
        appender = _user_visible_output_appender_for_turn(
            store=self.store,
            context=context,
        )
        fg_result = await _run_dual_llm_foreground_phase(
            context=context,
            llm_client=self.legacy_llm_client,
            appender=appender,
        )
        tool_background_started = await _run_dual_llm_tool_background_phase(
            store=self.store,
            context=context,
            llm_client=self.legacy_llm_client,
            appender=appender,
            fg_result=fg_result,
        )
        return _agentic_loop_output_from_foreground(
            assistant_text=fg_result.assistant_text,
            significance_meta=fg_result.significance_meta,
            turn_recall=fg_result.turn_recall,
            langsmith_trace_id=fg_result.langsmith_trace_id,
            langsmith_run_id=fg_result.langsmith_run_id,
            skip_final_transcript_assistant_row=False,
            tool_background_started=tool_background_started,
            last_interim_assistant_msg_uuid=None,
            appender=appender,
        )
