"""Pydantic 模型：消息、人格包、控制面元数据。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from loguru import logger
from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from app.core.companion_harness.experience_profile.context_mode import (
    experience_profile_injects_private_memory,
    normalize_experience_profile_id,
)
from app.core.companion_harness.experience_profile.experience_directives import (
    ExperienceDirectives,
    context_mode_for_session_intent,
    repair_context_json_dict,
)
from app.core.companion_harness.prompting.bundle import PromptBundle

from .utc import local_date_str
from app.core.companion_harness.memory.memory_store_scope import (
    DEFAULT_MEMORY_STORE_SCOPE_PATHS,
    ensure_template_seeded_core_documents_in_store,
    load_template_seed_text,
)
from app.core.companion_harness.memory.memory_store_path_constants import (
    ABOUT_MD_REL,
    CHANNELS_MD_REL,
    COMPANIONSHIP_MD_REL,
    CONTEXT_JSON_REL,
    HARNESS_MD_REL,
    IDENTITY_MD_REL,
    LIVING_SPHERE_MD_REL,
    MEMORY_MD_REL,
    OUTPUT_FORMAT_IM_DM_MD_REL,
    SIGNIFICANCE_PERCEPTION_MD_REL,
    SOUL_MD_REL,
    STYLE_MD_REL,
    TECHNO_CORE_MD_REL,
    TOOLS_MD_REL,
    TRANSCRIPT_INNER_TICK_JSONL_REL,
    TRANSCRIPT_JSONL_REL,
    USER_MD_REL,
)

if TYPE_CHECKING:
    from app.core.companion_harness.memory.memory_store import MemoryStore

AssistantTurnSource = Literal["chat", "inner_tick", "greeting"]

AI_PRIVATE_SPLICE_MANIFEST_SOURCE = "ai_private_splice_manifest"
AI_PRIVATE_HYDRATED_SOURCE = "ai_private"


def user_visible_assistant_text(text: str) -> str | None:
    """Return stripped assistant copy for the human, or None when blank."""
    stripped = text.strip()
    if not stripped:
        return None
    return stripped


class TranscriptProjection(StrEnum):
    """Which ``transcript.jsonl`` rows a consumer sees (conversation projection region).

    Target: projected transcript — not literal replay. Old turns migrate into memory
    slices; ephemeral/synthetic turns (e.g. proactive eliciting message) drop after use.
    Extend modes (e.g. PROMPT_LLM) when wiring tiered retrieval (#3714, #3523).

    **Today**: ``FULL`` returns all parsed rows; ``USER_VISIBLE`` filters UI/history views.

    TODO(conversation-projection): Add PROMPT_LLM mode; drop ephemeral synthetic turns (#3714).
    """

    FULL = "full"
    USER_VISIBLE = "user_visible"


class InnerTickActivity(StrEnum):
    """Idle poll activities serialized on presence ``turn_lock``.

    ``MONOLOG``, ``PROACTIVE_CHAT``, and ``AUTONOMY`` are synthetic **turns**
    (``run_turn``, ``CompanionTurnResult``, optional delivery). ``DREAMING`` is a **memory batch** only
    (``consolidate_memory_during_dreaming``; observability via ``dreaming_observability`` and
    ``inner_tick_activity=dreaming`` on LangSmith / runtime events — not ``CompanionTurnResult``).

    Poll order per wake: proactive → scheduled → autonomy → monolog → dreaming
    (at most one fires; see ``inner_tick_poll`` TODO inner-tick-poll-multi-track / #3273).
    TODO(#3601): ``INNER_TICK_SCHEDULED`` currently maps here as ``PROACTIVE_CHAT``; split
    activity for clean track separation (scheduled reminder vs idle proactive).

    ``AUTONOMY`` reads/writes ``LIFE_CURRENTS.md`` with an open tool set; never delivers
    client-visible NL or images (see ``inner_tick_activity_suppresses_user_delivery``).
    ``MONOLOG`` (awake inner-tick turn) still uses a restricted tool set today;
    ``TODO(narrow-monolog)`` targets ai_private / transcript reorg only (#3375).
    ``DREAMING`` (sleeping batch, not a turn) **rolls up the whole day**: user-visible
    chat plus scheduled / proactive on ``transcript.jsonl``, and silent ``AUTONOMY`` /
    ``MONOLOG`` traces — into MemoryDoc curation (``TODO(dreaming-day-rollup)``: — #3376
    inner-tick / ai_private / LIFE_CURRENTS not yet merged; #3343 curator, #3366 reflection).
    """

    MONOLOG = "monolog"
    PROACTIVE_CHAT = "proactive_chat"
    AUTONOMY = "autonomy"
    DREAMING = "dreaming"


def inner_tick_activity_suppresses_user_delivery(
    inner_tick_activity: InnerTickActivity,
) -> bool:
    """True when inner-tick ``tool_background`` must not push NL or images to the client.

    TODO(cross-track-image-delivery): AUTONOMY may generate_images silently; proactive — #3285
    / user-chat need a coherent path to reference or deliver those assets. #3285 #3468
    """
    return inner_tick_activity == InnerTickActivity.AUTONOMY


class InnerTickThrottleKind(StrEnum):
    """Which inner-tick throttle counter glue should update after a kernel fire."""

    MONOLOG = "monolog"
    AUTONOMY = "autonomy"


class InnerTickKind(StrEnum):
    """Canonical identity of one awake inner-tick turn; value is the wire/log token.

    Binds the otherwise-parallel MONOLOG/AUTONOMY/... members spread across
    ``CompanionTurnTrack``, ``InnerTickActivity``, ``InnerTickThrottleKind``,
    and ``OutputMessageKind``.
    """

    MONOLOG = "monolog"
    AUTONOMY = "autonomy"
    PROACTIVE_CHAT = "proactive_chat"
    SCHEDULED = "scheduled"


class CompanionTurnTrack(StrEnum):
    """Active production turn entry tracks (1:1 with ``build_system_messages_for_*``).

    Newer prompt assembly code may still model phase-specific user-turn slices
    separately, but runtime routing uses these concrete production tracks.
    """

    USER_CHAT = "user_chat"
    USER_CHAT_BOOTSTRAP = "user_chat_bootstrap"
    IMPLICIT_SIGN_ON_GREETING = "implicit_sign_on_greeting"
    INNER_TICK_PROACTIVE_CHAT = "inner_tick_proactive_chat"
    INNER_TICK_SCHEDULED = "inner_tick_scheduled"
    INNER_TICK_MONOLOG = "inner_tick_monolog"
    INNER_TICK_AUTONOMY = "inner_tick_autonomy"


PresenceSignal = Literal["repl_online", "repl_offline"]

INNER_TICK_SYNTHETIC_USER_TEXT = (
    "（内在节拍：用户此刻没有键入新内容。这不是请你「对用户接话」的聊天轮，而是一次短时的内在处理——"
    "像在活人头脑里持续活动的那一小团注意：整理刚才的对话与场景印象，掂量哪些值得写入长期材料，"
    "以及在上下文变沉时考虑是否要通过工作区工具做核对、归档或压缩式整理；"
    "同时根据当前对话里的场景与节拍，**轻推下一拍**（一个自然的小进展、未决事的微小落地或情绪上的细微位移），"
    "若上文已自然收束或明显该换景，可**软转场**进入下一情境，避免生硬重开一局。"
    "请结合上文与「内在活动（ai_private）」行事；不要向用户解释本机制，不要提系统、节拍、等待。）"
)

MONOLOG_INNER_TICK_CHAT_HISTORY_USER_MARKER = "（内在节拍）"


class CompanionTurnResult(BaseModel):
    """One companion kernel turn: visible assistant text plus optional significance scores."""

    assistant_text: str = ""
    significance_perception: dict[str, Any] | None = Field(
        default=None,
        description=(
            "When foreground chat used the dual JSON envelope, parsed importance triple "
            "(importance_round, importance_user_message, importance_assistant_message). "
            "Propagated to transcript JSONL and API meta_data; optional consumer: memory extraction. "
            "See dual_llm_chat_branch_envelope module docstring."
        ),
    )
    turn_recall: str | None = Field(
        default=None,
        description=(
            "Ephemeral Turn Brief from dual-LLM envelope ``turn_recall`` when non-empty; "
            "plumbed in Phase A (#3342), prompt + curator activation in Phase B (#3343)."
        ),
    )
    user_msg_uuid: str = ""
    assistant_msg_uuid: str = Field(
        default="",
        description=(
            "Stable id for this assistant reply; matches transcript.jsonl assistant row "
            "`uuid` and API/WS `meta_data.assistant_msg_uuid`."
        ),
    )
    trace_id: str = ""
    langsmith_trace_id: str = ""
    langsmith_run_id: str = ""
    tool_background_started: bool = Field(
        default=False,
        description=(
            "True when the turn's tool phase was started (AgenticLoop inline "
            "run_tool_background_loop). WebSocket foreground preset correlation is "
            "retained until a tool_bg downstream frame is emitted. Successful companion "
            "assistant frames mirror this as meta_data.tool_background_started on the "
            "HTTP/WS payload."
        ),
    )
    output_message_ids: tuple[str, ...] = Field(
        default_factory=tuple,
        description="OutputQueue message ids appended during AgenticLoop queue-serving turns.",
    )
    assistant_source: AssistantTurnSource = "chat"
    inner_tick_activity: str | None = Field(
        default=None,
        description=(
            "When this turn is an inner-tick synthetic round, ``InnerTickActivity`` value "
            "(``proactive_chat`` / ``monolog``); mirrored to API/WS "
            "``meta_data.inner_tick_activity``. ``dreaming`` is never set here — see "
            "``dreaming_observability`` runtime events. ``None`` for normal user chat."
        ),
    )
    turn_start_context_mode: str = Field(
        default="",
        description=(
            "context.json experience profile id at the start of this turn "
            "(before tool mutations); mirrored to WS/HTTP assistant meta_data.context_mode."
        ),
    )
    transcript_compaction: dict[str, Any] | None = Field(
        default=None,
        description=(
            "When transcript window compaction ran for this turn (non-inner-tick, feature on), "
            "summary dict: did_compact, reason, char counts, max_context_chars, compaction_count; "
            "mirrored to WS meta_data.transcript_compaction."
        ),
    )
    transcript_user_content: str = Field(
        default="",
        description=(
            "Exact ``content`` written to the user transcript row for this turn (API/chat_history "
            "should mirror this for proactive chat parity)."
        ),
    )


class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str
    ts: str = Field(validation_alias=AliasChoices("ts", "timestamp"))
    uuid: str | None = None
    trace_id: str | None = None
    reply_to: str | None = None
    inner_tick_kind: InnerTickKind | None = None
    presence: PresenceSignal | None = None
    source: str | None = None
    ai_private_thought_uuids: list[str] | None = Field(
        default=None,
        description="Manifest row only: thought UUIDs spliced on the following assistant turn.",
    )
    anchor_user_msg_uuid: str | None = Field(
        default=None,
        description="Manifest row only: last real user message uuid at splice time.",
    )
    significance_perception: dict[str, Any] | None = Field(
        default=None,
        description="Dual-LLM envelope importance metadata on assistant rows.",
    )
    turn_recall: str | None = Field(
        default=None,
        description="Ephemeral Turn Brief on assistant rows (#3342).",
    )


def is_ai_private_splice_manifest(row: ChatMessage) -> bool:
    """True for transcript.jsonl manifest index rows (not user-visible chat)."""
    return row.source == AI_PRIVATE_SPLICE_MANIFEST_SOURCE


def is_transcript_row_user_visible(row: ChatMessage) -> bool:
    """Filter manifest and synthetic proactive user rows from chat history / UI paths."""
    if is_ai_private_splice_manifest(row):
        return False
    if (
        row.role == "user"
        and row.inner_tick_kind == InnerTickKind.PROACTIVE_CHAT
    ):
        return False
    return True


_OPTIONAL_DOC_MAX_CHARS = 64_000
_MEMORY_DAILY_GIST_INJECT_MAX_CHARS = 12_000
OUTPUT_FORMAT_IM_DM_MD = OUTPUT_FORMAT_IM_DM_MD_REL


def _read_memory_document_optional(
    store: MemoryStore,
    relative_path: str,
    *,
    max_chars: int | None = None,
) -> str:
    text = store.read_document_if_exists(relative_path)
    if text is None:
        return ""
    if max_chars is not None and len(text) > max_chars:
        return text[: max_chars - 1] + "..."
    return text


def _read_memory_document_required(
    store: MemoryStore, relative_path: str
) -> str:
    return store.read_document(relative_path)


def _template_doc_truncated(relative_path: str, *, max_chars: int) -> str:
    # TODO(static-prompt-slice-memstore): Replace with MemoryStore reads for static prompt — #3506
    # slices (ABOUT, HARNESS, TOOLS, SIGNIFICANCE_PERCEPTION, OUTPUT_FORMAT_IM_DM). #3506
    text = load_template_seed_text(relative_path).strip()
    if max_chars > 0 and len(text) > max_chars:
        return text[: max_chars - 1] + "..."
    return text


class ContextMeta(BaseModel):
    """Contextual metadata for prompt assembly and runtime.

    They are not directly affect the behavior of the companion, but are used to
    adjust the behavior of the companion based on secondary context, like Channel kind
    on WeChat/Weixin or Telegram etc.
    """

    context_mode: str = Field(
        default="intimate",
        description=(
            "Experience profile id (canonical); JSON field name remains context_mode "
            "for persistence."
        ),
    )
    user_id: str = Field(default="", description="Paired human user id.")
    companion_id: str = Field(
        default="", description="Paired companion agent id."
    )
    chat_id: str = Field(default="", description="Active chat session id.")
    workspace_bootstrap_user_interactive_completed: bool = Field(
        default=True,
        description=(
            "When true, skip interactive-bootstrap injection (default for legacy "
            "context.json without this key)."
        ),
    )
    companion_ws_session_system_written: bool = Field(
        default=True,
        description=(
            "When true, skip inserting the one-shot WS companion session system line "
            "(default for legacy / non-interactive)."
        ),
    )
    profile_collection_required: bool = Field(
        default=False,
        description=(
            "Telegram paid-ad cohort: bootstrap should collect user profile "
            "identity fields. Set at channel provision."
        ),
    )
    experience_directives: ExperienceDirectives = Field(
        default_factory=ExperienceDirectives,
        description=(
            "Real-time session experience overlays: intent (what user wants) and "
            "optional tone. Mapped to harness context_mode on persist."
        ),
    )

    @field_validator("context_mode")
    @classmethod
    def _validate_context_mode(cls, v: str) -> str:
        return normalize_experience_profile_id(v)

    @model_validator(mode="after")
    def _experience_intent_matches_context_mode(self) -> ContextMeta:
        intent = self.experience_directives.intent
        if intent is None:
            return self
        expected = context_mode_for_session_intent(intent)
        if self.context_mode != expected:
            raise ValueError(
                "context_mode "
                f"{self.context_mode!r} does not match experience_directives.intent "
                f"{intent.value!r} (expected {expected!r})"
            )
        return self


def _read_prompt_bundle_memory_injection_slices(
    store: MemoryStore,
    *,
    meta: ContextMeta,
    day: str,
) -> tuple[str, str]:
    """Return ``(memory_md, memory_daily_today_md)`` honoring private-memory injection rules."""
    inject_private = experience_profile_injects_private_memory(meta.context_mode)
    memory_long = _read_memory_document_required(store, MEMORY_MD_REL)
    daily_md = ""
    if inject_private:
        daily_md = _read_memory_document_optional(
            store,
            DEFAULT_MEMORY_STORE_SCOPE_PATHS.memory_daily_gist(day),
            max_chars=_MEMORY_DAILY_GIST_INJECT_MAX_CHARS,
        )
    else:
        memory_long = ""
    return memory_long, daily_md


def _prompt_bundle_required_persona_from_store(
    store: MemoryStore,
) -> tuple[str, str, str, str, str, str]:
    """Load fixed persona MemDocs required on every prompt bundle."""
    return (
        _read_memory_document_required(store, IDENTITY_MD_REL),
        _read_memory_document_required(store, SOUL_MD_REL),
        _read_memory_document_required(store, STYLE_MD_REL),
        _read_memory_document_required(store, USER_MD_REL),
        _read_memory_document_required(store, CHANNELS_MD_REL),
        _read_memory_document_required(store, COMPANIONSHIP_MD_REL),
    )


def _prompt_bundle_optional_world_and_templates(
    store: MemoryStore,
) -> tuple[str, str, str, str, str, str, str]:
    """Load optional world MemDocs and harness template slices."""
    techno = _read_memory_document_optional(store, TECHNO_CORE_MD_REL)
    living = _read_memory_document_optional(store, LIVING_SPHERE_MD_REL)
    tools_md = _template_doc_truncated(
        TOOLS_MD_REL, max_chars=_OPTIONAL_DOC_MAX_CHARS
    )
    harness_md = _template_doc_truncated(
        HARNESS_MD_REL, max_chars=_OPTIONAL_DOC_MAX_CHARS
    )
    about_md = _template_doc_truncated(
        ABOUT_MD_REL, max_chars=_OPTIONAL_DOC_MAX_CHARS
    )
    significance = _template_doc_truncated(
        SIGNIFICANCE_PERCEPTION_MD_REL, max_chars=_OPTIONAL_DOC_MAX_CHARS
    )
    output_format = _template_doc_truncated(
        OUTPUT_FORMAT_IM_DM_MD_REL,
        max_chars=_OPTIONAL_DOC_MAX_CHARS,
    )
    return techno, living, tools_md, harness_md, about_md, significance, output_format


def _assemble_prompt_bundle(
    *,
    identity: str,
    soul: str,
    style_md: str,
    user_md: str,
    memory_long: str,
    techno_core_md: str,
    living_sphere_md: str,
    tools_md: str,
    harness_md: str,
    about_md: str,
    channels_md: str,
    companionship_md: str,
    significance_perception_md: str,
    output_format_im_dm_md: str,
    daily_md: str,
) -> PromptBundle:
    """Materialize ``PromptBundle`` from already-loaded MemDoc bodies."""
    return PromptBundle(
        identity=identity,
        soul=soul,
        style_md=style_md,
        user_md=user_md,
        memory_md=memory_long,
        techno_core_md=techno_core_md,
        living_sphere_md=living_sphere_md,
        tools_md=tools_md,
        harness_md=harness_md,
        about_md=about_md,
        channels_md=channels_md,
        companionship_md=companionship_md,
        significance_perception_md=significance_perception_md,
        output_format_im_dm_md=output_format_im_dm_md,
        memory_daily_today_md=daily_md,
    )


@dataclass(frozen=True)
class _PromptBundleLoadedMemDocs:
    """MemDoc bodies loaded from store before ``PromptBundle`` materialization."""

    identity: str
    soul: str
    style_md: str
    user_md: str
    memory_long: str
    techno_core_md: str
    living_sphere_md: str
    tools_md: str
    harness_md: str
    about_md: str
    channels_md: str
    companionship_md: str
    significance_perception_md: str
    output_format_im_dm_md: str
    daily_md: str


def _prompt_bundle_loaded_memdocs(
    *,
    identity: str,
    soul: str,
    style_md: str,
    user_md: str,
    channels_md: str,
    companionship_md: str,
    memory_long: str,
    daily_md: str,
    techno_core_md: str,
    living_sphere_md: str,
    tools_md: str,
    harness_md: str,
    about_md: str,
    significance_perception_md: str,
    output_format_im_dm_md: str,
) -> _PromptBundleLoadedMemDocs:
    return _PromptBundleLoadedMemDocs(
        identity=identity,
        soul=soul,
        style_md=style_md,
        user_md=user_md,
        memory_long=memory_long,
        techno_core_md=techno_core_md,
        living_sphere_md=living_sphere_md,
        tools_md=tools_md,
        harness_md=harness_md,
        about_md=about_md,
        channels_md=channels_md,
        companionship_md=companionship_md,
        significance_perception_md=significance_perception_md,
        output_format_im_dm_md=output_format_im_dm_md,
        daily_md=daily_md,
    )


@dataclass(frozen=True)
class _PromptBundlePersonaWorldSlices:
    """Persona and world MemDoc bodies for one prompt-bundle assembly pass."""

    identity: str
    soul: str
    style_md: str
    user_md: str
    channels_md: str
    companionship_md: str
    techno_core_md: str
    living_sphere_md: str
    tools_md: str
    harness_md: str
    about_md: str
    significance_perception_md: str
    output_format_im_dm_md: str


def _load_prompt_bundle_persona_world_slices(
    store: MemoryStore,
) -> _PromptBundlePersonaWorldSlices:
    """Load required persona and optional world/template MemDoc bodies."""
    identity, soul, style_md, user_md, channels_md, companionship_md = (
        _prompt_bundle_required_persona_from_store(store)
    )
    (
        techno_core_md,
        living_sphere_md,
        tools_md,
        harness_md,
        about_md,
        significance_perception_md,
        output_format_im_dm_md,
    ) = _prompt_bundle_optional_world_and_templates(store)
    return _PromptBundlePersonaWorldSlices(
        identity=identity,
        soul=soul,
        style_md=style_md,
        user_md=user_md,
        channels_md=channels_md,
        companionship_md=companionship_md,
        techno_core_md=techno_core_md,
        living_sphere_md=living_sphere_md,
        tools_md=tools_md,
        harness_md=harness_md,
        about_md=about_md,
        significance_perception_md=significance_perception_md,
        output_format_im_dm_md=output_format_im_dm_md,
    )


def _prompt_bundle_loaded_memdocs_from_persona_world_and_memory(
    *,
    persona_world: _PromptBundlePersonaWorldSlices,
    memory_long: str,
    daily_md: str,
) -> _PromptBundleLoadedMemDocs:
    """Merge persona/world MemDoc bodies with memory-injection slices."""
    return _prompt_bundle_loaded_memdocs(
        identity=persona_world.identity,
        soul=persona_world.soul,
        style_md=persona_world.style_md,
        user_md=persona_world.user_md,
        channels_md=persona_world.channels_md,
        companionship_md=persona_world.companionship_md,
        memory_long=memory_long,
        daily_md=daily_md,
        techno_core_md=persona_world.techno_core_md,
        living_sphere_md=persona_world.living_sphere_md,
        tools_md=persona_world.tools_md,
        harness_md=persona_world.harness_md,
        about_md=persona_world.about_md,
        significance_perception_md=persona_world.significance_perception_md,
        output_format_im_dm_md=persona_world.output_format_im_dm_md,
    )


def _gather_prompt_bundle_memdoc_slices_from_store(
    store: MemoryStore,
    *,
    meta: ContextMeta,
    day: str,
) -> _PromptBundleLoadedMemDocs:
    """Load persona, memory injection, and world MemDoc bodies for one assembly pass."""
    memory_long, daily_md = _read_prompt_bundle_memory_injection_slices(
        store,
        meta=meta,
        day=day,
    )
    persona_world = _load_prompt_bundle_persona_world_slices(store)
    return _prompt_bundle_loaded_memdocs_from_persona_world_and_memory(
        persona_world=persona_world,
        memory_long=memory_long,
        daily_md=daily_md,
    )


def _load_prompt_bundle_memdocs_from_store(
    store: MemoryStore,
    *,
    meta: ContextMeta,
) -> _PromptBundleLoadedMemDocs:
    """Read all MemDoc slices required for one ``PromptBundle`` assembly."""
    ensure_template_seeded_core_documents_in_store(store)
    return _gather_prompt_bundle_memdoc_slices_from_store(
        store,
        meta=meta,
        day=local_date_str(),
    )


def load_prompt_bundle(
    store: MemoryStore,
    *,
    meta: ContextMeta | None = None,
) -> PromptBundle:
    """从 MemoryStore 读取组装 PromptBundle 所需的语义文档。

    **Projection note (target)**: eager read of fixed persona paths — to be replaced by
    ``memory.retrieval.select_slices_for_turn`` + ``prompting.projection`` (#3523, #3521).
    **Today**: all listed MemDocs loaded every turn regardless of relevance.

    私人记忆两层（见 ``memory_taxonomy``）：``memory/daily/<日期>.md`` daily gist（dreaming 写入），
    ``MEMORY.md`` semantic 语义记忆。
    未启用私人记忆的体验配置时不读取日程路径且将 ``MEMORY.md`` 注入留空。"""
    m = meta if meta is not None else ContextMeta()
    loaded = _load_prompt_bundle_memdocs_from_store(store, meta=m)
    return _assemble_prompt_bundle(
        identity=loaded.identity,
        soul=loaded.soul,
        style_md=loaded.style_md,
        user_md=loaded.user_md,
        memory_long=loaded.memory_long,
        techno_core_md=loaded.techno_core_md,
        living_sphere_md=loaded.living_sphere_md,
        tools_md=loaded.tools_md,
        harness_md=loaded.harness_md,
        about_md=loaded.about_md,
        channels_md=loaded.channels_md,
        companionship_md=loaded.companionship_md,
        significance_perception_md=loaded.significance_perception_md,
        output_format_im_dm_md=loaded.output_format_im_dm_md,
        daily_md=loaded.daily_md,
    )


def load_context_meta(*, store: MemoryStore) -> ContextMeta:
    body = store.read_document_if_exists(CONTEXT_JSON_REL)
    if body is not None and body.strip():
        try:
            raw = json.loads(body)
        except json.JSONDecodeError as e:
            raise ValueError(
                "context.json: invalid JSON in memory store"
            ) from e
        return ContextMeta.model_validate(repair_context_json_dict(raw))
    return ContextMeta()


def load_transcript_text(
    text: str, *, log_label: str = "transcript"
) -> list[ChatMessage]:
    out: list[ChatMessage] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("{}: transcript skipped non-json line", log_label)
            continue
        if not isinstance(raw, dict):
            logger.warning(
                "{}: transcript skipped non-object json line", log_label
            )
            continue
        try:
            out.append(ChatMessage.model_validate(raw))
        except ValidationError:
            logger.warning(
                "{}: transcript skipped invalid ChatMessage row (first 240 chars): {!r}",
                log_label,
                line[:240],
            )
            continue
    return out


def transcript_without_trailing_presence_signals(
    msgs: list[ChatMessage],
) -> list[ChatMessage]:
    i = len(msgs)
    while (
        i > 0
        and msgs[i - 1].role == "user"
        and msgs[i - 1].presence is not None
    ):
        i -= 1
    return msgs[:i]


def _read_transcript_rows_from_store(
    store: MemoryStore, relative_path: str
) -> list[ChatMessage]:
    body = store.read_document_if_exists(relative_path)
    if body is None:
        return []
    return load_transcript_text(body)


def transcript_rows_user_visible(rows: list[ChatMessage]) -> list[ChatMessage]:
    """Rows suitable for chat history mirroring and user-facing transcript views."""
    return [row for row in rows if is_transcript_row_user_visible(row)]


def load_transcript_projection_from_store(
    store: MemoryStore,
    relative_path: str,
    projection: TranscriptProjection,
) -> list[ChatMessage]:
    """Load transcript JSONL with an explicit consumer projection."""
    rows = _read_transcript_rows_from_store(store, relative_path)
    match projection:
        case TranscriptProjection.FULL:
            return rows
        case TranscriptProjection.USER_VISIBLE:
            return transcript_rows_user_visible(rows)


def load_transcript_from_store(
    store: MemoryStore, relative_path: str
) -> list[ChatMessage]:
    """Load full transcript JSONL (LLM context, compaction, proactive rhythm)."""
    return load_transcript_projection_from_store(
        store, relative_path, TranscriptProjection.FULL
    )


# 近期对话窗口
TRANSCRIPT_WINDOW_MAX_MESSAGES: int = 20


def transcript_for_llm_turn(
    loaded: list[ChatMessage], *, max_messages: int | None = None
) -> list[ChatMessage]:
    """组装送入本轮 chat.completions 的历史消息尾部窗口。"""
    cap = (
        max_messages
        if max_messages is not None
        else TRANSCRIPT_WINDOW_MAX_MESSAGES
    )
    if cap < 1:
        cap = TRANSCRIPT_WINDOW_MAX_MESSAGES
    if len(loaded) <= cap:
        return loaded
    return loaded[-cap:]


def merge_transcripts_by_ts(
    main_rows: list[ChatMessage], inner_rows: list[ChatMessage]
) -> list[ChatMessage]:
    """Chronological merge; equal ``ts`` sorts main-before-inner then original index."""
    tagged: list[tuple[str, int, int, ChatMessage]] = []
    for i, m in enumerate(main_rows):
        tagged.append((m.ts or "", 0, i, m))
    for j, m in enumerate(inner_rows):
        tagged.append((m.ts or "", 1, j, m))
    tagged.sort(key=lambda x: (x[0], x[1], x[2]))
    return [t[3] for t in tagged]


# TODO(structural-simplicity): Extract shared monolog/autonomy vs main-track partition
# for path + load policy (distinct from inner_tick_kind_for_track proactive/scheduled). — #3516


def companion_turn_transcript_loaded_messages(
    store: MemoryStore,
    *,
    rel_main_transcript: str,
    rel_inner_tick_transcript: str,
    track: CompanionTurnTrack,
) -> list[ChatMessage]:
    """Transcript rows for assembling this turn's messages list.

    Monolog and autonomy inner-tick tracks merge main and inner JSONL for LLM
    context. User chat, bootstrap, greeting, proactive, and scheduled tracks
    load main transcript only.
    """
    raw_main = load_transcript_projection_from_store(
        store, rel_main_transcript, TranscriptProjection.FULL
    )
    raw_inner = load_transcript_projection_from_store(
        store, rel_inner_tick_transcript, TranscriptProjection.FULL
    )
    match track:
        case (
            CompanionTurnTrack.INNER_TICK_MONOLOG
            | CompanionTurnTrack.INNER_TICK_AUTONOMY
        ):
            return merge_transcripts_by_ts(raw_main, raw_inner)
        case (
            CompanionTurnTrack.USER_CHAT
            | CompanionTurnTrack.USER_CHAT_BOOTSTRAP
            | CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING
            | CompanionTurnTrack.INNER_TICK_PROACTIVE_CHAT
            | CompanionTurnTrack.INNER_TICK_SCHEDULED
        ):
            return raw_main
        case _ as unexpected:
            raise AssertionError(
                f"unexpected CompanionTurnTrack for transcript load: {unexpected!r}"
            )


def transcript_relative_path_for_turn_persistence(
    *,
    track: CompanionTurnTrack,
) -> str:
    """Scope-relative JSONL path for run_turn user/assistant transcript appends."""
    match track:
        case (
            CompanionTurnTrack.INNER_TICK_MONOLOG
            | CompanionTurnTrack.INNER_TICK_AUTONOMY
        ):
            # TODO(rename-memory-doc): split monolog vs autonomy JSONL paths (see memory_store_scope). — #3817
            return TRANSCRIPT_INNER_TICK_JSONL_REL
        case (
            CompanionTurnTrack.USER_CHAT
            | CompanionTurnTrack.USER_CHAT_BOOTSTRAP
            | CompanionTurnTrack.IMPLICIT_SIGN_ON_GREETING
            | CompanionTurnTrack.INNER_TICK_PROACTIVE_CHAT
            | CompanionTurnTrack.INNER_TICK_SCHEDULED
        ):
            return TRANSCRIPT_JSONL_REL
        case _ as unexpected:
            raise AssertionError(
                f"unexpected CompanionTurnTrack for transcript path: {unexpected!r}"
            )
