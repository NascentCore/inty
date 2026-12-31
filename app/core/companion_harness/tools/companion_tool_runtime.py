"""Companion tool runtime: schemas, dispatch, and ``execute_tool_call`` for the REPL/Companion Harness.

Persisted companion documents and transcript go through MemoryStore; tool paths align with
``memory_store_document_mapping``.

Helper functions for executing tools in the companion harness.

TODO(companion-channel-tools): Dispatch channel-specific tools via adapter layer / agent row — #3362
  writes (e.g. companion_set_status_line) using turn runtime_context — #3362
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from collections.abc import Iterable
from typing import Any

from pydantic import ValidationError

from app.core.companion_harness.tools.registry import ToolRegistry
from app.core.companion_harness.tools.dispatchers.media import (
    parse_optional_positive_int,
    parse_optional_strength,
)
from app.core.companion_harness.tools.dispatchers.memory_store import (
    dispatch_memory_store_tool,
)

from app.core.companion_harness.companion.ai_private_prompt import (
    append_ai_private_thought,
)
from app.core.companion_harness.companion.bootstrap import (
    CompanionRecordUserProfileToolInput,
    CompanionSetExperienceProfileToolInput,
    tool_companion_bootstrap_user_interactive_complete,
    tool_companion_set_experience_profile,
)
from app.db.session import AsyncSessionLocal
from app.schemas.user import UserProfileSnapshot
from app.services.user_profile_persistence import persist_user_profile_snapshot
from app.core.companion_harness.companion.models import (
    ChatMessage,
)
from app.core.companion_harness.companion.schedule_queue import (
    add_schedule_task,
)
from app.core.companion_harness.memory.memory_store import (
    MemoryStore,
    normalize_memory_store_relative_path,
)
from app.core.companion_harness.memory.memory_store_document_mapping import (
    parse_memory_store_relative_path,
)
from app.core.companion_harness.companion.llm_runtime_events import (
    companion_llm_runtime_event_bind_ctx,
)
from app.living_sphere.models import (
    LIVING_SPHERE_RECORD_UPDATE_TOOL_NAME,
    LivingSphereUpdate,
)
from app.techno_core.models import (
    Sphere,
    TechnoCoreEvent,
    TECHNO_CORE_RECORD_EVENT_TOOL_NAME,
    Visibility,
)

from .companion_user_feedback import (
    COMPANION_RECORD_USER_FEEDBACK_TOOL_NAME,
    tool_companion_record_user_feedback,
)
from .fal_z_image_tool import (
    MAX_NUM_IMAGES_PER_CALL,
    run_generate_image_z_image_turbo,
    run_modify_image_z_image_turbo,
)
from .google_web_search import run_google_web_search
from .image_gate import (
    current_persona_revision_id,
    find_latest_asset_by_local_relative_path,
    list_image_asset_records,
)
from .companion_tool_definitions import (
    AI_PRIVATE_APPEND_TOOL_NAME,
    COMPANION_LLM_TOOLS,
    COMPANION_LLM_TOOLS_BY_NAME,
    BOOTSTRAP_TRACK_TOOL_NAMES,
    CompanionToolName,
    INNER_TICK_AUTONOMY_TOOL_NAMES,
    INNER_TICK_TOOL_NAMES,
    MEMORY_STORE_READ_DOCUMENT_MAX_CHARS_CAP,
    REPL_DESCRIPTION_OVERRIDES,
    REPL_DESCRIPTION_OVERRIDES_AUTONOMY,
    REPL_DESCRIPTION_OVERRIDES_BOOTSTRAP,
    TOOL_NAMES_APPENDED,
    TOOL_NAMES_NON_BOOTSTRAP_TAIL,
    TOOL_NAMES_SHARED_HEAD,
    TOOL_TAG_GENERATION,
    _EMPTY_DESCRIPTION_OVERRIDES,
    openai_tools_for_names,
)
from app.core.companion_harness.memory.memory_store_path_constants import (
    LIVING_SPHERE_UPDATES_JSONL_REL,
    TECHNO_CORE_EVENTS_JSONL_REL,
    TRANSCRIPT_INNER_TICK_JSONL_REL,
    TRANSCRIPT_JSONL_REL,
    USER_MD_REL,
)
from app.core.companion_harness.memory.user_md_identity import (
    USER_PROFILE_SECTION,
    UserIdentityFieldLabel,
    fill_user_md_identity_fields,
)
from .openai_tools_prepare import prepare_openai_tools_for_chat_completions
from .read_web_page import run_read_web_page


def _companion_tool_validation_error_message(exc: ValidationError) -> str:
    detail = "; ".join(
        f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
        for err in exc.errors()
    )
    return f"ERROR: {detail}"


# GENERATION: 成功产出应对用户可见的交付物时, async tool_background **必须**下行到客户端;
# 是否附加 NL 由统一收尾信封中的 ``output_to_user`` 与产物回填共同决定（见 tool_background）。
# ``TOOL_TAG_GENERATION`` / memory-store caps / allowlist: ``companion_tool_definitions``.


# TODO(narrow-monolog): ``ai_private.jsonl`` append tool for MONOLOG inner-tick; drop — #3375
# UPDATE_USER_MD / memory_store_* / techno_core from INNER_TICK_TOOL_NAMES (MemoryDoc → DREAMING #3375).


def _latest_generated_image_http_url_from_index(
    store: MemoryStore,
) -> str | None:
    for row in reversed(list_image_asset_records(store)):
        u = str(row.get("gcs_http_url") or "").strip()
        if u.startswith("http://") or u.startswith("https://"):
            return u
    return None


def _is_orm_mapped_store_relative_path(relative_path: str) -> bool:
    rel = (relative_path or "").strip().replace("\\", "/")
    try:
        parse_memory_store_relative_path(rel)
    except ValueError:
        return False
    return True


def _list_dir_prefix_for_store_query(rel_dir: str) -> str:
    """Treat Path.relative_to(workspace) of '.' or '' as workspace root for DB prefix matching."""
    s = rel_dir.strip().replace("\\", "/").rstrip("/")
    if s in (".", ""):
        return ""
    return s


def _tool_rel_posix_from_arg(relative_path: str) -> str:
    s = (relative_path or "").strip().replace("\\", "/")
    if s in (".", ""):
        return ""
    return normalize_memory_store_relative_path(s)


def _list_dir_extra_names_from_store(
    store: MemoryStore, rel_dir: str
) -> set[str]:
    paths = store.iter_stored_relative_paths()
    prefix = _list_dir_prefix_for_store_query(rel_dir)
    pfx = f"{prefix}/" if prefix else ""
    out: set[str] = set()
    for sp in paths:
        sp = sp.strip().replace("\\", "/")
        if prefix:
            if not sp.startswith(pfx):
                continue
            rest = sp[len(pfx) :]
        else:
            rest = sp
        if not rest:
            continue
        if "/" in rest:
            out.add(rest.split("/")[0] + "/")
        else:
            out.add(rest)
    return out


_BASE_TOOL_REGISTRY = ToolRegistry(
    tuple(tool.name.value for tool in COMPANION_LLM_TOOLS)
)


def tool_has_tag(tool_name: str, tag: str) -> bool:
    """Return whether a tool declares a given behavior tag."""
    try:
        name = CompanionToolName(tool_name)
    except ValueError:
        return False
    tool = COMPANION_LLM_TOOLS_BY_NAME.get(name)
    if tool is None:
        return False
    return tag in tool.tags


def tool_requires_client_delivery_on_success(tool_name: str) -> bool:
    """True when the tool produces user-visible artifacts that must reach the client if successful."""
    return tool_has_tag(tool_name, TOOL_TAG_GENERATION)


def round_includes_generation_tool(tool_names: Iterable[str]) -> bool:
    return any(tool_requires_client_delivery_on_success(n) for n in tool_names)


def _append_identity_bullets_to_user_md(
    text: str,
    bullets: list[str],
) -> str:
    """Append custom-label bullets under «身份信息»; create section at EOF when missing."""
    lines = text.splitlines()
    if USER_PROFILE_SECTION not in lines:
        block = "\n\n" + USER_PROFILE_SECTION + "\n\n" + "\n".join(bullets)
        return text.rstrip() + block + "\n"
    idx = lines.index(USER_PROFILE_SECTION)
    j = idx + 1
    while j < len(lines) and lines[j].strip() == "":
        j += 1
    insert_at = j
    while insert_at < len(lines) and not lines[insert_at].startswith("## "):
        insert_at += 1
    for k, bullet in enumerate(bullets):
        lines.insert(insert_at + k, bullet)
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class _UserMdToolItemPartition:
    """Validated USER.md tool items split into template slots vs custom bullets."""

    inline_values: dict[str, str]
    append_bullets: list[str]


def _partition_user_md_tool_items(
    items: list[dict[str, Any]],
    *,
    record_date_iso: str,
) -> _UserMdToolItemPartition:
    """Classify tool items into known identity fields or dated custom bullets."""
    inline_values: dict[str, str] = {}
    append_bullets: list[str] = []
    known_labels = {member.value for member in UserIdentityFieldLabel}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        label = str(raw.get("label", "")).strip()
        value = str(raw.get("value", "")).strip()
        if not label or not value:
            continue
        if label in known_labels:
            inline_values[label] = value
        else:
            append_bullets.append(f"- {label}：{value}（记录日期 {record_date_iso}）")
    return _UserMdToolItemPartition(
        inline_values=inline_values,
        append_bullets=append_bullets,
    )


def _user_md_tool_success_message(partition: _UserMdToolItemPartition) -> str:
    parts: list[str] = []
    if partition.inline_values:
        parts.append(f"filled {len(partition.inline_values)} template slot(s)")
    if partition.append_bullets:
        parts.append(f"appended {len(partition.append_bullets)} line(s)")
    return f"OK {'; '.join(parts)} in {USER_MD_REL}"


def tool_update_user_md(store: MemoryStore, items: list[dict[str, Any]]) -> str:
    """
    Write user-volunteered basic information in the "Identity Information" section of USER.md.
    Known template fields (name/gender/age/etc.) are filled inline; other labels are appended as dated bullets.
    items: each entry contains label and value (both non-empty short text).
    """
    rel = USER_MD_REL
    prev = store.read_document_if_exists(rel)
    if prev is None:
        return f"ERROR: missing {USER_MD_REL!r}"
    partition = _partition_user_md_tool_items(
        items,
        record_date_iso=date.today().isoformat(),
    )
    if not partition.inline_values and not partition.append_bullets:
        return "ERROR: no valid items (need label and value for each entry)"
    merged = prev
    if partition.inline_values:
        merged = fill_user_md_identity_fields(merged, partition.inline_values)
    if partition.append_bullets:
        merged = _append_identity_bullets_to_user_md(merged, partition.append_bullets)
    store.write_document(rel, merged)
    return _user_md_tool_success_message(partition)


def tool_memory_store_list_paths(
    store: MemoryStore,
    relative_path: str,
    *,
    repository_only_store_text: bool = False,
) -> str:
    """列出目录下的直接子项（文件与目录名）；目录名以 / 结尾；仅来自 MemoryStore。"""
    _ = repository_only_store_text
    rel_dir_raw = _tool_rel_posix_from_arg(relative_path)
    list_prefix = _list_dir_prefix_for_store_query(rel_dir_raw)
    lines = _list_dir_extra_names_from_store(store, list_prefix)
    ordered = sorted(lines, key=lambda s: s.lower())
    return "\n".join(ordered) if ordered else "(empty)"


def _parse_optional_max_chars(raw: Any) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("max_chars must be a positive integer or omitted")
    n: int
    if isinstance(raw, int):
        n = raw
    elif isinstance(raw, float) and raw.is_integer():
        n = int(raw)
    else:
        raise ValueError("max_chars must be a positive integer or omitted")
    if n < 1:
        raise ValueError("max_chars must be at least 1")
    if n > MEMORY_STORE_READ_DOCUMENT_MAX_CHARS_CAP:
        raise ValueError(
            f"max_chars must be at most {MEMORY_STORE_READ_DOCUMENT_MAX_CHARS_CAP}"
        )
    return n


def tool_memory_store_read_document(
    store: MemoryStore,
    relative_path: str,
    max_chars: int | None = None,
    *,
    repository_only_store_text: bool = False,
) -> str:
    _ = repository_only_store_text
    rel = _tool_rel_posix_from_arg(relative_path)
    st = store
    if not _is_orm_mapped_store_relative_path(rel):
        return f"ERROR: path is not a persisted companion document: {relative_path!r}"
    body = st.read_document_if_exists(rel)
    if body is None:
        return f"ERROR: not a file: {relative_path!r}"
    if max_chars is None:
        return body
    if len(body) <= max_chars:
        return body
    return (
        body[:max_chars]
        + "\n…[truncated: prefix only; file is longer than max_chars]"
    )


def _transcript_jsonl_validate_for_tool_write(content: str) -> str | None:
    if not content.strip():
        return None
    for i, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as e:
            return f"ERROR: transcript JSONL line {i} is not valid JSON: {e}"
        try:
            ChatMessage.model_validate(raw)
        except ValidationError as e:
            return (
                f"ERROR: transcript JSONL line {i} must be JSON with "
                f'role ("user"|"assistant"|"system"), content (string), '
                f"ts (ISO8601 UTC, e.g. ...Z). Example: "
                f'{{"role":"system","content":"marker","ts":"2026-01-01T00:00:00Z"}}. '
                f"Details: {e}"
            )
    return None


def tool_memory_store_write_document(
    store: MemoryStore,
    relative_path: str,
    content: str,
    *,
    repository_only_store_text: bool = False,
) -> str:
    _ = repository_only_store_text
    rel = _tool_rel_posix_from_arg(relative_path)
    st = store
    if not _is_orm_mapped_store_relative_path(rel):
        return f"ERROR: cannot write {relative_path!r} (not a persisted companion document)"
    if rel in (TRANSCRIPT_JSONL_REL, TRANSCRIPT_INNER_TICK_JSONL_REL):
        v_err = _transcript_jsonl_validate_for_tool_write(content)
        if v_err is not None:
            return v_err
    st.write_document(rel, content)
    return f"OK wrote {len(content)} chars to {relative_path}"


def tool_memory_store_mkdir(store: MemoryStore, relative_path: str) -> str:
    _ = store, relative_path
    return "OK mkdir (logical prefix only; companion MemoryStore has no host filesystem dirs)"


# TODO(world-engine-experience-feedback): Read ``techno_core_events.jsonl`` and — #3710
# feed autonomy experience back into companion hidden state (epic #3700).


def _techno_core_record_event_parse_visibility(
    raw_vis: Any,
) -> tuple[str | None, Visibility]:
    """Parse optional ``visibility`` tool argument; default PRIVATE when omitted."""
    if raw_vis is None:
        return None, Visibility.PRIVATE
    if not isinstance(raw_vis, str):
        return "ERROR: visibility must be a string or omitted", Visibility.PRIVATE
    try:
        return None, Visibility(raw_vis.strip())
    except ValueError:
        return f"ERROR: invalid visibility {raw_vis!r}", Visibility.PRIVATE


def _techno_core_record_event_parse_required(
    store: MemoryStore, arguments: dict[str, Any]
) -> tuple[str | None, Sphere | None, str | None, Visibility | None]:
    raw_sphere = arguments.get("sphere")
    raw_summary = arguments.get("summary")
    if not isinstance(raw_sphere, str):
        return "ERROR: sphere must be a string", None, None, None
    if not isinstance(raw_summary, str):
        return "ERROR: summary must be a string", None, None, None
    try:
        sphere = Sphere(raw_sphere.strip())
    except ValueError:
        return f"ERROR: invalid sphere {raw_sphere!r}", None, None, None

    vis_err, visibility = _techno_core_record_event_parse_visibility(
        arguments.get("visibility")
    )
    if vis_err is not None:
        return vis_err, None, None, None

    cid = store.scope.companion_id.strip()
    if not cid:
        return (
            f"ERROR: missing companion scope for {TECHNO_CORE_RECORD_EVENT_TOOL_NAME}",
            None,
            None,
            None,
        )
    return None, sphere, raw_summary, visibility


def _techno_core_record_event_optional_fields(
    arguments: dict[str, Any],
) -> tuple[str | None, dict[str, Any]]:
    optional: dict[str, Any] = {}
    raw_ev = arguments.get("emotional_valence")
    if raw_ev is not None:
        if not isinstance(raw_ev, str):
            return "ERROR: emotional_valence must be a string or omitted", optional
        optional["emotional_valence"] = raw_ev

    raw_sal = arguments.get("salience")
    if raw_sal is not None:
        if type(raw_sal) is not int or isinstance(raw_sal, bool):
            return "ERROR: salience must be an integer 1..10 or omitted", optional
        optional["salience"] = raw_sal

    raw_ls = arguments.get("related_living_sphere")
    if raw_ls is not None:
        if not isinstance(raw_ls, str):
            return "ERROR: related_living_sphere must be a string or omitted", optional
        optional["related_living_sphere"] = raw_ls

    return None, optional


def _techno_core_record_event_ev_kwargs(
    store: MemoryStore, arguments: dict[str, Any]
) -> tuple[str | None, dict[str, Any] | None]:
    err, sphere, raw_summary, visibility = _techno_core_record_event_parse_required(
        store,
        arguments,
    )
    if err is not None:
        return err, None
    assert sphere is not None
    assert raw_summary is not None
    assert visibility is not None

    err, optional = _techno_core_record_event_optional_fields(arguments)
    if err is not None:
        return err, None

    uid = store.scope.user_id.strip()
    ev_kwargs: dict[str, Any] = {
        "sphere": sphere,
        "actor_companion_id": store.scope.companion_id.strip(),
        "summary": raw_summary,
        "visibility": visibility,
        "source": "inner_tick",
        "related_user_id": uid or None,
        **optional,
    }
    return None, ev_kwargs


def tool_techno_core_record_event(
    store: MemoryStore, arguments: dict[str, Any]
) -> str:
    """Append one ``TechnoCoreEvent`` line to ``techno_core_events.jsonl`` (LivingSphere / TechnoCore autonomy)."""
    err, ev_kwargs = _techno_core_record_event_ev_kwargs(store, arguments)
    if err is not None:
        return err
    assert ev_kwargs is not None
    try:
        event = TechnoCoreEvent.model_validate(ev_kwargs)
    except ValidationError as exc:
        return f"ERROR: {exc}"

    store.append_jsonl_record(
        TECHNO_CORE_EVENTS_JSONL_REL,
        event.model_dump(mode="json"),
    )
    return f"OK recorded techno_core event_id={event.event_id}"


def _living_sphere_chat_tool_ev_kwargs(change_request: str) -> dict[str, Any]:
    ev_kwargs: dict[str, Any] = {
        "change_request": change_request,
        "source": "chat_tool",
    }
    bind = companion_llm_runtime_event_bind_ctx.get()
    if bind is None:
        return ev_kwargs
    trace = bind.trace_id.strip()
    if trace:
        ev_kwargs["trace_id"] = trace
    um = bind.user_msg_uuid.strip()
    if um:
        ev_kwargs["user_msg_uuid"] = um
    return ev_kwargs


def tool_living_sphere_record_update(
    store: MemoryStore, arguments: dict[str, Any]
) -> str:
    """Append one LivingSphere change intent to ``living_sphere_updates.jsonl``."""
    raw_change = arguments.get("change_request")
    if not isinstance(raw_change, str):
        return "ERROR: change_request must be a string"
    cid = store.scope.companion_id.strip()
    if not cid:
        return f"ERROR: missing companion scope for {LIVING_SPHERE_RECORD_UPDATE_TOOL_NAME}"
    ev_kwargs = _living_sphere_chat_tool_ev_kwargs(raw_change)
    try:
        update = LivingSphereUpdate.model_validate(ev_kwargs)
    except ValidationError as exc:
        return f"ERROR: {exc}"
    store.append_jsonl_record(
        LIVING_SPHERE_UPDATES_JSONL_REL,
        update.model_dump(mode="json"),
    )
    return f"OK recorded update_id={update.update_id}"


def tool_ai_private_append(
    store: MemoryStore, arguments: dict[str, Any]
) -> str:
    """Append one monolog line to ``ai_private.jsonl``."""
    raw_text = arguments.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return "ERROR: text must be a non-empty string"
    raw_after = arguments.get("after_user_msg_uuid")
    after_uuid: str | None = None
    if raw_after is not None:
        if not isinstance(raw_after, str):
            return "ERROR: after_user_msg_uuid must be a string"
        stripped = raw_after.strip()
        if stripped:
            after_uuid = stripped
    thought = append_ai_private_thought(
        store,
        text=raw_text,
        after_user_msg_uuid=after_uuid,
    )
    return f"OK recorded ai_private uuid={thought.uuid}"


def tool_schedule_task(
    store: MemoryStore, exec_time_utc: str, task_text: str
) -> str:
    task_id = add_schedule_task(
        store,
        exec_time_utc=exec_time_utc,
        task_text=task_text,
    )
    return (
        "OK scheduled task "
        f"id={task_id} exec_time_utc={exec_time_utc} text={task_text.strip()}"
    )


def build_openai_bootstrap_track_tools() -> list[dict[str, Any]]:
    """USER_CHAT_BOOTSTRAP track: MemoryStore read/write, experience profile, bootstrap complete."""
    return prepare_openai_tools_for_chat_completions(
        openai_tools_for_names(
            BOOTSTRAP_TRACK_TOOL_NAMES,
            description_overrides=REPL_DESCRIPTION_OVERRIDES_BOOTSTRAP,
        )
    )


def build_openai_repl_tools() -> list[dict[str, Any]]:
    """
    伴侣对话轮：用户档案追加、LivingSphere/TechnoCore 事件落库、工作区文档读写（写入仅限 MEMORY_STORE_WRITE_DOCUMENT_ALLOWLIST）。

    Bootstrap track uses ``build_openai_bootstrap_track_tools`` instead.
    """
    out = openai_tools_for_names(
        TOOL_NAMES_SHARED_HEAD + TOOL_NAMES_NON_BOOTSTRAP_TAIL,
        description_overrides=REPL_DESCRIPTION_OVERRIDES,
    )
    out.extend(
        openai_tools_for_names(
            TOOL_NAMES_APPENDED,
            description_overrides=_EMPTY_DESCRIPTION_OVERRIDES,
        )
    )
    return prepare_openai_tools_for_chat_completions(out)


def build_openai_repl_tools_inner_tick() -> list[dict[str, Any]]:
    """MONOLOG inner tick: ``ai_private.jsonl`` append only."""
    return prepare_openai_tools_for_chat_completions(
        openai_tools_for_names(
            INNER_TICK_TOOL_NAMES,
            description_overrides=_EMPTY_DESCRIPTION_OVERRIDES,
        )
    )


def build_openai_repl_tools_inner_tick_autonomy() -> list[dict[str, Any]]:
    """
    AUTONOMY 内在节拍：开放工具集让 Inty 真的去做 LIFE_CURRENTS.md 里的中期主题与当日兴致。

    含联网（google_web_search / read_web_page）、生图/改图、LivingSphere/TechnoCore 事件，
    与 MemoryStore 整文件读写（AUTONOMY 写入仅限 ``MEMORY_STORE_WRITE_DOCUMENT_ALLOWLIST_AUTONOMY``，
    即 ``LIFE_CURRENTS.md``  alone）。

    故意不含 ``schedule_task``（面向用户预约）与 ``companion_set_experience_profile``
    （切换会话模式），因为这两者会产生用户可见副作用，违背 autonomy "不向用户发任何消息"。
    """
    return prepare_openai_tools_for_chat_completions(
        openai_tools_for_names(
            INNER_TICK_AUTONOMY_TOOL_NAMES,
            description_overrides=REPL_DESCRIPTION_OVERRIDES_AUTONOMY,
        )
    )


def _memory_store_write_document_allowlist_reject(
    store: MemoryStore, relative_path: str, write_allowlist: frozenset[str]
) -> str | None:
    """若不允许写入则返回错误信息字符串，否则 None。"""
    _ = store
    try:
        rel_posix = _tool_rel_posix_from_arg(relative_path)
    except ValueError as exc:
        return f"ERROR: {exc}"
    if rel_posix not in write_allowlist:
        return (
            "ERROR: memory_store_write_document only allows: "
            + ", ".join(sorted(write_allowlist))
            + f"; got {rel_posix!r}"
        )
    return None


def _parse_optional_positive_int_arg(
    raw: Any,
    *,
    field_name: str,
) -> tuple[int | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, bool):
        return None, f"{field_name} must be a positive integer or omitted"
    if isinstance(raw, int):
        return raw, None
    if isinstance(raw, float) and raw.is_integer():
        return int(raw), None
    return None, f"{field_name} must be a positive integer or omitted"


def _dispatch_schedule_task(
    store: MemoryStore,
    arguments: dict[str, Any],
) -> str:
    raw_exec_time = arguments.get("exec_time_utc")
    raw_task_text = arguments.get("task_text")
    if not isinstance(raw_exec_time, str):
        return "ERROR: exec_time_utc must be a string"
    if not isinstance(raw_task_text, str):
        return "ERROR: task_text must be a string"
    try:
        return tool_schedule_task(
            store,
            exec_time_utc=raw_exec_time,
            task_text=raw_task_text,
        )
    except ValueError as exc:
        return f"ERROR: {exc}"


def _dispatch_companion_set_experience_profile(
    store: MemoryStore,
    arguments: dict[str, Any],
) -> str:
    try:
        tool_input = CompanionSetExperienceProfileToolInput.model_validate(
            arguments
        )
    except ValidationError as exc:
        return _companion_tool_validation_error_message(exc)
    return tool_companion_set_experience_profile(store, tool_input)


async def _dispatch_google_web_search(arguments: dict[str, Any]) -> str:
    raw_q = arguments.get("query")
    if not isinstance(raw_q, str):
        return "ERROR: query must be a string"
    n_opt, err = _parse_optional_positive_int_arg(
        arguments.get("num_results"),
        field_name="num_results",
    )
    if err:
        return f"ERROR: {err}"
    return await run_google_web_search(query=raw_q, num_results=n_opt)


async def _dispatch_read_web_page(
    store: MemoryStore,
    arguments: dict[str, Any],
) -> str:
    raw_u = arguments.get("url")
    if not isinstance(raw_u, str):
        return "ERROR: url must be a string"
    mb_opt, err = _parse_optional_positive_int_arg(
        arguments.get("max_bullets"),
        field_name="max_bullets",
    )
    if err:
        return f"ERROR: {err}"
    return await run_read_web_page(store, url=raw_u, max_bullets=mb_opt)


def _parse_generate_image_prompt_argument(
    arguments: dict[str, Any],
) -> tuple[str, str | None]:
    prompt = arguments.get("prompt")
    if not isinstance(prompt, str):
        return "", "ERROR: prompt must be a string"
    if not prompt.strip():
        return "", "ERROR: prompt must be non-empty"
    return prompt, None


def _parse_generate_image_optional_size_and_counts(
    arguments: dict[str, Any],
) -> tuple[str | None, int | None, int | None, str | None]:
    image_size = arguments.get("image_size")
    if image_size is not None and not isinstance(image_size, str):
        return None, None, None, "ERROR: image_size must be a string or omitted"
    image_size_s = image_size.strip() if isinstance(image_size, str) else None
    if image_size_s == "":
        image_size_s = None
    n_steps, err = parse_optional_positive_int(
        arguments.get("num_inference_steps"),
        field_name="num_inference_steps",
    )
    if err:
        return None, None, None, f"ERROR: {err}"
    n_img, err2 = parse_optional_positive_int(
        arguments.get("num_images"), field_name="num_images"
    )
    if err2:
        return None, None, None, f"ERROR: {err2}"
    if n_img is not None and n_img > MAX_NUM_IMAGES_PER_CALL:
        return (
            None,
            None,
            None,
            (
                "ERROR: num_images must be at most "
                f"{MAX_NUM_IMAGES_PER_CALL} per generate_image call"
            ),
        )
    return image_size_s, n_steps, n_img, None


def _parse_generate_image_tool_arguments(
    arguments: dict[str, Any],
) -> tuple[str, str | None, int | None, int | None, str | None]:
    """Normalize generate_image args; return (prompt, image_size, n_steps, n_img, error)."""
    prompt, prompt_err = _parse_generate_image_prompt_argument(arguments)
    if prompt_err is not None:
        return "", None, None, None, prompt_err
    image_size_s, n_steps, n_img, opt_err = (
        _parse_generate_image_optional_size_and_counts(arguments)
    )
    if opt_err is not None:
        return "", None, None, None, opt_err
    return prompt, image_size_s, n_steps, n_img, None


async def _dispatch_generate_image(
    store: MemoryStore,
    arguments: dict[str, Any],
) -> str:
    prompt, image_size_s, n_steps, n_img, arg_error = (
        _parse_generate_image_tool_arguments(arguments)
    )
    if arg_error is not None:
        return arg_error
    from loguru import logger

    t_img = time.perf_counter()
    out = await run_generate_image_z_image_turbo(
        store,
        prompt=prompt,
        image_size=image_size_s,
        num_inference_steps=n_steps,
        num_images=n_img,
        persona_revision_id=current_persona_revision_id(store),
    )
    logger.info(
        "tool generate_image wall_ms={:.0f} scope={} ok={}",
        (time.perf_counter() - t_img) * 1000.0,
        store.scope.registry_key(),
        not out.startswith("ERROR:"),
    )
    return out


def _parse_modify_image_source_arguments(
    arguments: dict[str, Any],
) -> tuple[str, str, str | None]:
    """Normalize modify_image source args; return (path_s, url_s, error_message)."""
    raw_path = arguments.get("source_image_relative_path")
    raw_url = arguments.get("source_image_url")
    if raw_path is not None and not isinstance(raw_path, str):
        return "", "", (
            "ERROR: source_image_relative_path must be a string or omitted"
        )
    if raw_url is not None and not isinstance(raw_url, str):
        return "", "", "ERROR: source_image_url must be a string or omitted"
    path_s = raw_path.strip() if isinstance(raw_path, str) else ""
    url_s = raw_url.strip() if isinstance(raw_url, str) else ""
    if path_s and url_s:
        return (
            "",
            "",
            "ERROR: use only one of source_image_relative_path or source_image_url, not both",
        )
    return path_s, url_s, None


def _modify_image_http_url_for_store_path(
    store: MemoryStore,
    path_s: str,
) -> tuple[str, str | None]:
    """Resolve indexed asset HTTP URL for a memory-store relative image path."""
    try:
        normalized = normalize_memory_store_relative_path(path_s)
    except ValueError as exc:
        return "", f"ERROR: {exc}"
    asset = find_latest_asset_by_local_relative_path(store, normalized)
    if asset is None:
        return "", f"ERROR: source image not in index: {normalized!r}"
    u = str(asset.get("gcs_http_url") or "").strip()
    if u.startswith("http://") or u.startswith("https://"):
        return u, None
    return (
        "",
        f"ERROR: source image in index has no http(s) URL for {normalized!r}",
    )


def _resolve_modify_image_source(
    store: MemoryStore,
    arguments: dict[str, Any],
) -> tuple[Path | None, str | None, str | None]:
    """Return (source_path, source_url, error_message)."""
    path_s, url_s, arg_error = _parse_modify_image_source_arguments(arguments)
    if arg_error is not None:
        return None, None, arg_error
    src_path: Path | None = None
    if path_s:
        url_s, path_error = _modify_image_http_url_for_store_path(store, path_s)
        if path_error is not None:
            return None, None, path_error
    src_url_out: str | None = url_s if url_s else None
    if src_path is None and src_url_out is None:
        src_url_out = _latest_generated_image_http_url_from_index(store)
        if src_url_out is None:
            return (
                None,
                None,
                "ERROR: modify_image requires source_image_relative_path or source_image_url; "
                "no prior image URL in index",
            )
    return src_path, src_url_out, None


def _parse_modify_image_tool_arguments(
    arguments: dict[str, Any],
) -> tuple[str, str | None, int | None, float | None, str | None]:
    """Normalize modify_image args; return (prompt, image_size, n_steps, strength, error)."""
    prompt = arguments.get("prompt")
    if not isinstance(prompt, str):
        return "", None, None, None, "ERROR: prompt must be a string"
    if not prompt.strip():
        return "", None, None, None, "ERROR: prompt must be non-empty"
    image_size = arguments.get("image_size")
    if image_size is not None and not isinstance(image_size, str):
        return "", None, None, None, "ERROR: image_size must be a string or omitted"
    image_size_s = image_size.strip() if isinstance(image_size, str) else None
    if image_size_s == "":
        image_size_s = None
    n_steps, err = parse_optional_positive_int(
        arguments.get("num_inference_steps"),
        field_name="num_inference_steps",
    )
    if err:
        return "", None, None, None, f"ERROR: {err}"
    strength, err_s = parse_optional_strength(arguments.get("strength"))
    if err_s:
        return "", None, None, None, f"ERROR: {err_s}"
    return prompt, image_size_s, n_steps, strength, None


async def _dispatch_modify_image(
    store: MemoryStore,
    arguments: dict[str, Any],
) -> str:
    prompt, image_size_s, n_steps, strength, arg_error = (
        _parse_modify_image_tool_arguments(arguments)
    )
    if arg_error is not None:
        return arg_error
    src_path, src_url_out, src_err = _resolve_modify_image_source(store, arguments)
    if src_err is not None:
        return src_err
    from loguru import logger

    t_img = time.perf_counter()
    out = await run_modify_image_z_image_turbo(
        store,
        prompt=prompt,
        source_path=src_path,
        source_image_url=src_url_out,
        image_size=image_size_s,
        num_inference_steps=n_steps,
        strength=strength,
        persona_revision_id=current_persona_revision_id(store),
    )
    logger.info(
        "tool modify_image wall_ms={:.0f} scope={} ok={}",
        (time.perf_counter() - t_img) * 1000.0,
        store.scope.registry_key(),
        not out.startswith("ERROR:"),
    )
    return out


def _dispatch_bootstrap_user_interactive_complete(
    store: MemoryStore,
    arguments: dict[str, Any],
) -> str:
    raw_note = arguments.get("note")
    if raw_note is not None and not isinstance(raw_note, str):
        return "ERROR: note must be a string or omitted"
    # TODO(#3535): profile_complete metrics / USER.md→DB backfill when write_document-only.
    return tool_companion_bootstrap_user_interactive_complete(store, raw_note)


def _recorded_user_profile_field_labels(
    snapshot: UserProfileSnapshot,
) -> list[str]:
    return [
        label
        for label, val in (
            ("gender", snapshot.gender),
            ("age_group", snapshot.age_group),
            ("location", snapshot.location),
            ("iana_timezone", snapshot.iana_timezone),
        )
        if val is not None and val != ""
    ]


async def _persist_companion_user_profile_snapshot(
    *,
    store: MemoryStore,
    user_id: str,
    snapshot: UserProfileSnapshot,
) -> str | None:
    """Persist profile snapshot; ``None`` on success, error line on failure."""
    try:
        async with AsyncSessionLocal() as db:
            await persist_user_profile_snapshot(
                db,
                user_id=user_id,
                snapshot=snapshot,
                memory_store=store,
            )
    except ValueError as exc:
        return f"ERROR: {exc}"
    return None


async def _dispatch_companion_record_user_profile(
    store: MemoryStore,
    arguments: dict[str, Any],
) -> str:
    try:
        tool_input = CompanionRecordUserProfileToolInput.model_validate(arguments)
    except ValidationError as exc:
        return _companion_tool_validation_error_message(exc)
    user_id = store.scope.user_id.strip()
    if not user_id:
        return "ERROR: missing user scope for companion_record_user_profile"
    snapshot = tool_input.to_snapshot()
    persist_error = await _persist_companion_user_profile_snapshot(
        store=store,
        user_id=user_id,
        snapshot=snapshot,
    )
    if persist_error is not None:
        return persist_error
    recorded = _recorded_user_profile_field_labels(snapshot)
    return f"OK recorded user profile fields: {', '.join(recorded)}"


async def _dispatch_companion_named_tool(
    store: MemoryStore,
    name: str,
    arguments: dict[str, Any],
) -> str:
    """Dispatch non-MemoryStore companion tools after registry allowlist check."""
    match name:
        case _ if name == TECHNO_CORE_RECORD_EVENT_TOOL_NAME:
            return tool_techno_core_record_event(store, arguments)
        case _ if name == LIVING_SPHERE_RECORD_UPDATE_TOOL_NAME:
            return tool_living_sphere_record_update(store, arguments)
        case _ if name == AI_PRIVATE_APPEND_TOOL_NAME:
            return tool_ai_private_append(store, arguments)
        case "schedule_task":
            return _dispatch_schedule_task(store, arguments)
        case _ if name == COMPANION_RECORD_USER_FEEDBACK_TOOL_NAME:
            return tool_companion_record_user_feedback(store, arguments)
        case "companion_set_experience_profile":
            return _dispatch_companion_set_experience_profile(store, arguments)
        case "google_web_search":
            return await _dispatch_google_web_search(arguments)
        case "read_web_page":
            return await _dispatch_read_web_page(store, arguments)
        case "generate_image":
            return await _dispatch_generate_image(store, arguments)
        case "modify_image":
            return await _dispatch_modify_image(store, arguments)
        case "companion_bootstrap_user_interactive_complete":
            return _dispatch_bootstrap_user_interactive_complete(store, arguments)
        case _ if name == CompanionToolName.COMPANION_RECORD_USER_PROFILE.value:
            return await _dispatch_companion_record_user_profile(store, arguments)
        case _:
            return f"ERROR: unknown tool {name!r}"


async def _dispatch(
    store: MemoryStore,
    name: str,
    arguments: dict[str, Any],
    *,
    write_allowlist: frozenset[str] | None = None,
    repository_only_store_text: bool = False,
) -> str:
    _ = repository_only_store_text
    if not _BASE_TOOL_REGISTRY.is_allowed(name):
        return f"ERROR: unknown tool {name!r}"

    memory_store_dispatch_result = dispatch_memory_store_tool(
        store=store,
        name=name,
        arguments=arguments,
        write_allowlist=write_allowlist,
        tool_memory_store_list_paths=tool_memory_store_list_paths,
        tool_memory_store_read_document=tool_memory_store_read_document,
        tool_memory_store_write_document=tool_memory_store_write_document,
        tool_memory_store_mkdir=tool_memory_store_mkdir,
        tool_update_user_md=tool_update_user_md,
        parse_optional_max_chars=_parse_optional_max_chars,
        write_document_allowlist_reject=_memory_store_write_document_allowlist_reject,
    )
    if memory_store_dispatch_result is not None:
        return memory_store_dispatch_result

    return await _dispatch_companion_named_tool(store, name, arguments)


def _parse_tool_call_arguments_json(
    arguments_json: str,
    *,
    tool_name: str,
) -> dict[str, Any] | str:
    """Parse tool arguments JSON; return an error string when invalid."""
    from loguru import logger

    raw = (arguments_json or "").strip()
    try:
        parsed: Any = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        err = f"ERROR: invalid JSON arguments: {exc}"
        logger.warning("tool {} json_error: {}", tool_name, err)
        return err
    if not isinstance(parsed, dict):
        err = "ERROR: tool arguments must be a JSON object"
        logger.warning("tool {} {}", tool_name, err)
        return err
    return parsed


async def execute_tool_call(
    store: MemoryStore,
    name: str,
    arguments_json: str,
    *,
    write_allowlist: frozenset[str] | None = None,
    repository_only_store_text: bool = False,
) -> str:
    from loguru import logger

    parsed = _parse_tool_call_arguments_json(arguments_json, tool_name=name)
    if isinstance(parsed, str):
        return parsed
    try:
        out = await _dispatch(
            store,
            name,
            parsed,
            write_allowlist=write_allowlist,
            repository_only_store_text=repository_only_store_text,
        )
    except (OSError, ValueError) as exc:
        err = f"ERROR: {exc}"
        logger.warning("tool {} dispatch: {}", name, err)
        return err
    if out.startswith("ERROR:"):
        logger.warning("tool {} result: {}", name, out)
    else:
        logger.debug("tool {} ok ({} chars)", name, len(out))
    return out
