"""GitHub issue title/body for companion user-feedback snapshots.

Companion-specific formatting only; HTTP client is ``app.utils.github.issues``.
Issues use ``[user-reported]`` title prefix and repo labels (``user-reported``,
``agentic_companion``, ``bug``, ``needs-triage``, ``p2``, category severity).
Label fallbacks drop optional names when GitHub returns HTTP 422.
"""

from __future__ import annotations

import json

from app.core.companion_harness.tools.companion_user_feedback import (
    ComplaintCategory,
    HarnessSnapshot,
    UserTurnCorrelation,
    tail_text,
    truncate_text,
)
from app.utils.github.issues import (
    GithubIssueCreateInput,
    GithubIssueCreateResult,
    create_github_issue,
)

GITHUB_BODY_TRANSCRIPT_MAX_CHARS = 2_000
GITHUB_BODY_MEMORY_DOC_MAX_CHARS = 500
GITHUB_ISSUE_TITLE_PREFIX = "[user-reported]"
_GITHUB_ISSUE_BASE_LABELS: tuple[str, ...] = (
    "user-reported",
    "agentic_companion",
    "bug",
    "needs-triage",
    "p2",
)
_COMPLAINT_CATEGORY_SEVERITY_LABEL: dict[str, str] = {
    ComplaintCategory.TOOL_FAILURE.value: "s1",
    ComplaintCategory.BEHAVIOR.value: "s2",
    ComplaintCategory.MEMORY.value: "s2",
    ComplaintCategory.TONE.value: "s3",
    ComplaintCategory.OTHER.value: "s2",
}
_DEFAULT_SEVERITY_LABEL = "s2"
_OPTIONAL_GITHUB_ISSUE_LABELS: frozenset[str] = frozenset(
    {"needs-triage", "user-reported", "bug"}
)


def github_issue_severity_label_for_category(complaint_category: str) -> str:
    """Map ``complaint_category`` to an existing repo ``s*`` severity label."""
    return _COMPLAINT_CATEGORY_SEVERITY_LABEL.get(
        complaint_category.strip(),
        _DEFAULT_SEVERITY_LABEL,
    )


def build_github_issue_labels(snapshot: HarnessSnapshot) -> tuple[str, ...]:
    """Primary label set for one user-feedback issue (all names exist on ``nascentcore/inty``)."""
    severity = github_issue_severity_label_for_category(
        snapshot.complaint_category
    )
    return _GITHUB_ISSUE_BASE_LABELS + (severity,)


def companion_user_feedback_github_label_sets(
    snapshot: HarnessSnapshot,
) -> tuple[tuple[str, ...], ...]:
    """Fallback label sets when GitHub rejects unknown label names (HTTP 422)."""
    primary = build_github_issue_labels(snapshot)
    without_optional = tuple(
        lb for lb in primary if lb not in _OPTIONAL_GITHUB_ISSUE_LABELS
    )
    return (
        primary,
        tuple(lb for lb in primary if lb != "needs-triage"),
        tuple(
            lb for lb in primary if lb not in ("needs-triage", "user-reported")
        ),
        tuple(
            lb
            for lb in primary
            if lb not in ("needs-triage", "user-reported", "bug")
        ),
        without_optional,
        ("agentic_companion", "p2", _DEFAULT_SEVERITY_LABEL),
    )


def _langsmith_url_cell(correlation: UserTurnCorrelation) -> str:
    url = correlation.langsmith_trace_url.strip()
    if url:
        return f"[{url}]({url})"
    return "`unavailable`"


def build_github_issue_title(snapshot: HarnessSnapshot) -> str:
    summary = snapshot.complaint_summary.replace("\n", " ").strip()
    title_tail = summary[:72]
    title = f"{GITHUB_ISSUE_TITLE_PREFIX} {snapshot.complaint_category}: {title_tail}"
    return title[:256]


def _github_issue_correlation_section(snapshot: HarnessSnapshot) -> str:
    corr = snapshot.correlation
    ls_id = corr.langsmith_trace_id.strip() or "unavailable"
    return "\n".join(
        [
            "## Context (trace back to original session)",
            "",
            "| Field | Value |",
            "|-------|-------|",
            f"| feedback_id | `{snapshot.feedback_id}` |",
            f"| complaint_category | `{snapshot.complaint_category}` |",
            f"| user_id | `{snapshot.user_id}` |",
            f"| companion_id (agent_id) | `{snapshot.companion_id}` |",
            f"| chat_id | `{snapshot.chat_id}` |",
            f"| memory_store_scope | `{snapshot.memory_store_scope}` |",
            f"| user_msg_uuid | `{corr.user_msg_uuid}` |",
            f"| inty_trace_id | `{corr.inty_trace_id}` |",
            f"| langsmith_trace_id | `{ls_id}` |",
            f"| langsmith_trace_url | {_langsmith_url_cell(corr)} |",
            f"| llm_phase | `{corr.llm_phase}` |",
            f"| context_mode | `{snapshot.context_mode}` |",
            f"| reported_at_utc | `{snapshot.ts}` |",
            f"| vcs_revision | `{snapshot.vcs_revision}` |",
            "",
            "> Automated report from `companion_record_user_feedback` tool.",
            "> Full harness snapshot in MemoryStore "
            "`.companion_user_feedback.jsonl` (feedback_id above).",
        ]
    )


def _github_issue_harness_memory_docs_block(snapshot: HarnessSnapshot) -> str:
    """Markdown block listing truncated MemoryStore docs for the GitHub issue body."""
    memory_lines: list[str] = []
    for rel, body in sorted(snapshot.memory_docs.items()):
        excerpt = truncate_text(body, GITHUB_BODY_MEMORY_DOC_MAX_CHARS)
        memory_lines.append(f"#### {rel}\n```\n{excerpt}\n```")
    return "\n\n".join(memory_lines) if memory_lines else "_none_"


def _github_issue_harness_runtime_events_block(snapshot: HarnessSnapshot) -> str:
    """JSON excerpt of recent runtime events, or a placeholder when empty."""
    if snapshot.runtime_events:
        return json.dumps(snapshot.runtime_events, ensure_ascii=False, indent=2)
    return "_none_"


def _github_issue_harness_context_transcript_markdown(
    snapshot: HarnessSnapshot,
) -> str:
    """Markdown blocks for context.json and transcript tail (GitHub body caps)."""
    context_excerpt = truncate_text(
        snapshot.context_json,
        GITHUB_BODY_MEMORY_DOC_MAX_CHARS,
    )
    transcript_excerpt = tail_text(
        snapshot.transcript_tail,
        GITHUB_BODY_TRANSCRIPT_MAX_CHARS,
    )
    return "\n".join(
        [
            "### context.json",
            "```",
            context_excerpt,
            "```",
            "",
            "### transcript tail",
            "```",
            transcript_excerpt,
            "```",
        ]
    )


def _github_issue_harness_excerpt_section(snapshot: HarnessSnapshot) -> str:
    memory_block = _github_issue_harness_memory_docs_block(snapshot)
    runtime_block = _github_issue_harness_runtime_events_block(snapshot)
    context_transcript = _github_issue_harness_context_transcript_markdown(snapshot)
    return "\n".join(
        [
            "## Harness snapshot excerpt (GitHub body caps: transcript 2k, memory 500/doc)",
            "",
            context_transcript,
            "",
            "### memory docs (truncated)",
            memory_block,
            "",
            "### recent runtime events",
            "```json",
            runtime_block,
            "```",
        ]
    )


def build_github_issue_body(snapshot: HarnessSnapshot) -> str:
    return "\n".join(
        [
            "## Summary",
            "",
            snapshot.complaint_summary,
            "",
            _github_issue_correlation_section(snapshot),
            "",
            _github_issue_harness_excerpt_section(snapshot),
            "",
            "## Acceptance criteria",
            "",
            "- [ ] Reproduce from langsmith_trace_url + user_msg_uuid",
            f"- [ ] Verify complaint_category={snapshot.complaint_category}",
            "- [ ] Fix or document expected behavior",
            "",
            "## Out of scope",
            "",
            "- User-facing apology copy (handled in companion chat)",
        ]
    )


def create_companion_user_feedback_github_issue(
    snapshot: HarnessSnapshot,
    *,
    github_repo: str,
    github_token: str,
) -> GithubIssueCreateResult:
    repo = github_repo.strip()
    token = github_token.strip()
    assert repo
    assert token
    return create_github_issue(
        GithubIssueCreateInput(
            repo=repo,
            token=token,
            title=build_github_issue_title(snapshot),
            body=build_github_issue_body(snapshot),
            label_sets=companion_user_feedback_github_label_sets(snapshot),
        )
    )
