"""CompanionManager construction and LRU cache keyed by resolved chat/tool models."""

from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache

from app.core.llms.client import CompanionLLMConfig
from app.core.companion_harness.companion.manager import (
    CompanionConfig,
    CompanionManager,
)
from app.core.companion_harness.memory.memory_registry import (
    MEMORY_STORE_REGISTRY_REQUIRES_DSN,
)
from app.core.companion_harness.memory.transcript_compaction import (
    CompactionConfig as TranscriptCompactionConfig,
)
from app.core.config import global_config_loaded_from_config_yaml
from app.utils.models_catalog import GenAIModel, resolve_chat_text_model

DEFAULT_COMPANION_WS_SESSION_SYSTEM_TEXT = (
    "（会话入线，内部指令）用户已进入本聊天。请在本轮及之后延续自然陪伴：可先简短问候，"
    "并温和邀请对方说说此刻状态或想聊的事；不要提及系统、连接、初始化、工具名。"
)


def companion_tool_call_model_yaml(agent: object) -> str:
    """Stripped ``AgentConfig.companion_tool_call_model``; empty means use chat model id."""
    return (getattr(agent, "companion_tool_call_model", "") or "").strip()


def companion_tool_model_api_id(chat_model_api_id: str) -> str:
    """OpenRouter-style id for tool rounds; defaults to chat model when YAML override is empty.

    TODO(#3398): Scope of separate tool model vs single chat model for user turns — epic #3398.
    """
    cfg = global_config_loaded_from_config_yaml
    raw = companion_tool_call_model_yaml(cfg.agent)
    if not raw:
        return chat_model_api_id
    return resolve_chat_text_model(raw).id_on_provider


def clear_companion_manager_cache() -> None:
    """For tests or hot reload when config path changes."""
    companion_manager_for_resolved_model.cache_clear()


def companion_runtime_config_fingerprint() -> str:
    cfg = global_config_loaded_from_config_yaml
    harness = cfg.agent.companion_harness
    raw = harness.transcript.compaction
    raw_json = json.dumps(raw, sort_keys=True) if raw is not None else ""
    parts = [
        "companion_scope_path_free_v1",
        str(harness.default_context_mode),
        raw_json,
        str(harness.transcript.llm_window_max_messages or ""),
        str(harness.ws.session_system_text or ""),
        "companion_repo_only_store_v2",
        "companion_db_memory_documents_v4_orm",
        os.getenv("INTY_V2_PROTO_ASYNC_CHAT_FRONT_TIMEOUT_SEC", "600") or "",
        companion_tool_call_model_yaml(cfg.agent),
    ]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:32]


def _async_chat_front_timeout_sec_from_env() -> float:
    timeout_raw = os.getenv(
        "INTY_V2_PROTO_ASYNC_CHAT_FRONT_TIMEOUT_SEC",
        "600",
    ).strip()
    try:
        return float(timeout_raw) if timeout_raw else 600.0
    except ValueError:
        return 600.0


def _companion_llm_config_for_models(
    *,
    resolved_chat_model: GenAIModel,
    resolved_tool_model: GenAIModel,
    api_key: str,
    api_base: str,
    async_chat_timeout: float,
) -> CompanionLLMConfig:
    chat_m = resolved_chat_model
    tool_m = resolved_tool_model
    return CompanionLLMConfig(
        api_key=api_key,
        api_base=api_base,
        default_model=chat_m,
        chat_model=chat_m,
        tool_model=tool_m,
        memory_model=chat_m,
        day_summary_model=chat_m,
        user_model=chat_m,
        soul_model=chat_m,
        async_chat_front_timeout_sec=async_chat_timeout,
    )


def _transcript_compaction_config(tc_raw: object) -> TranscriptCompactionConfig | None:
    if tc_raw is None:
        return None
    return TranscriptCompactionConfig.model_validate(tc_raw)


def companion_config_for_resolved_model(
    resolved_chat_model: GenAIModel,
    resolved_tool_model: GenAIModel,
) -> CompanionConfig:
    """Assemble ``CompanionConfig`` from global harness yaml and resolved chat/tool models."""
    cfg = global_config_loaded_from_config_yaml
    harness = cfg.agent.companion_harness
    api_key = cfg.agent.chat_llm_api_key or cfg.agent.api_key
    llm = _companion_llm_config_for_models(
        resolved_chat_model=resolved_chat_model,
        resolved_tool_model=resolved_tool_model,
        api_key=api_key,
        api_base=cfg.agent.chat_llm_base_url or cfg.agent.base_url,
        async_chat_timeout=_async_chat_front_timeout_sec_from_env(),
    )
    transcript_compaction = _transcript_compaction_config(
        harness.transcript.compaction
    )
    db_url = (cfg.database.url or "").strip()
    if not db_url:
        raise RuntimeError(MEMORY_STORE_REGISTRY_REQUIRES_DSN)
    return CompanionConfig(
        memory_pg_dsn=db_url,
        llm=llm,
        transcript_compaction=transcript_compaction,
        transcript_llm_window_max_messages=harness.transcript.llm_window_max_messages,
        repository_only_store_text=True,
    )


@lru_cache(maxsize=64)
def companion_manager_for_resolved_model(
    chat_model_api_id: str,
    tool_model_api_id: str,
    runtime_fingerprint: str,
) -> CompanionManager:
    _ = runtime_fingerprint
    chat_m = resolve_chat_text_model(chat_model_api_id)
    tool_m = resolve_chat_text_model(tool_model_api_id)
    companion_cfg = companion_config_for_resolved_model(chat_m, tool_m)
    return CompanionManager(companion_cfg)
