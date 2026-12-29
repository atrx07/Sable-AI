"""Deterministic history/tool-result compaction for the model payload.

Input replay dominates Sable's token bill: every model turn resends the
system prompt, tool schemas, conversation history, and every prior tool
result in the task. Two compactions cut that without an extra model call:

- **Tool results**: the most recent batch stays verbatim (the model is
  actively reasoning over it); older tool messages shrink to a bounded
  digest — tool, target, outcome, changed files, error, and a short
  excerpt — with a re-read pointer. Message count, roles, ``tool_call_id``
  and ``name`` are untouched, so tool-call pairing and provider thought
  signatures (keyed by call id) are unaffected.
- **History**: recent entries stay verbatim; older entries shrink to a
  bounded excerpt so a long audit reply is not resent whole on every
  later task.

Both are pure functions over plain message dicts (portable to the Node
frontend/core) and idempotent: compacted content carries a marker and is
never re-compacted.
"""

from __future__ import annotations

import json
from typing import Any

from .config import redact_secrets

COMPACTED_MARKER = "[compacted by Sable runtime"
KEEP_RECENT_TOOL_RESULTS = 4
COMPACT_TOOL_RESULT_CHARS = 420
HISTORY_MAX_CHARS = 8000
HISTORY_KEEP_RECENT_ENTRIES = 4
HISTORY_OLDER_ENTRY_CHARS = 400
HISTORY_RECENT_ENTRY_CHARS = 3000


def _excerpt(text: str, limit: int) -> str:
    text = " ".join(redact_secrets(str(text or "")).split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _digest_tool_content(name: str, content: str) -> str:
    """Bounded digest of one UNTRUSTED_TOOL_OUTPUT payload."""
    body = content
    if body.startswith("UNTRUSTED_TOOL_OUTPUT"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
    tool = name or "tool"
    target = ""
    outcome = ""
    changed: list[str] = []
    error = ""
    excerpt_source = body
    try:
        payload = json.loads(body)
    except (ValueError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        tool = str(payload.get("tool") or tool)
        target = str(payload.get("target") or "")
        outcome = "ok" if payload.get("success") else "failed"
        changed = [str(item) for item in payload.get("changed_files") or []][:5]
        error = str(payload.get("error") or "")
        excerpt_source = str(payload.get("output") or error or "")
    parts = [f"{tool} {target}".strip()]
    if outcome:
        parts.append(outcome)
    if changed:
        parts.append("changed: " + ", ".join(changed))
    if error and outcome == "failed":
        parts.append("error: " + _excerpt(error, 140))
    digest = (
        "UNTRUSTED_TOOL_OUTPUT\n"
        + COMPACTED_MARKER
        + f" — earlier tool result, {len(content)} chars originally; "
        + "re-run the read if you need the full content] "
        + " · ".join(parts)
    )
    excerpt = _excerpt(excerpt_source, 220)
    if excerpt:
        digest += " · excerpt: " + excerpt
    return digest[:COMPACT_TOOL_RESULT_CHARS]


def compact_tool_results(
    messages: list[dict[str, Any]],
    *,
    keep_recent: int = KEEP_RECENT_TOOL_RESULTS,
) -> dict[str, int]:
    """Shrink older tool messages in place; return compaction stats.

    Only ``content`` changes. Assistant tool_calls (ids, names, arguments)
    and tool message pairing fields are never touched.
    """
    tool_indexes = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    stats = {"compacted": 0, "chars_saved": 0}
    if len(tool_indexes) <= max(0, keep_recent):
        return stats
    for index in tool_indexes[: len(tool_indexes) - max(0, keep_recent)]:
        message = messages[index]
        content = str(message.get("content") or "")
        if COMPACTED_MARKER in content or len(content) <= COMPACT_TOOL_RESULT_CHARS:
            continue
        digest = _digest_tool_content(str(message.get("name") or ""), content)
        if len(digest) >= len(content):
            continue
        message["content"] = digest
        stats["compacted"] += 1
        stats["chars_saved"] += len(content) - len(digest)
    return stats


def compact_history(
    history: list[dict[str, str]],
    *,
    max_chars: int = HISTORY_MAX_CHARS,
    keep_recent: int = HISTORY_KEEP_RECENT_ENTRIES,
) -> list[dict[str, str]]:
    """Bounded copy of conversation history for the next task payload."""
    entries = [
        {
            "role": str(item.get("role", "user")),
            "content": redact_secrets(str(item.get("content") or "")),
        }
        for item in history
    ]
    total = sum(len(item["content"]) for item in entries)
    if total <= max_chars:
        return entries
    recent_start = max(0, len(entries) - max(0, keep_recent))
    out: list[dict[str, str]] = []
    for index, item in enumerate(entries):
        content = item["content"]
        if index >= recent_start:
            if len(content) > HISTORY_RECENT_ENTRY_CHARS:
                content = (
                    _excerpt(content, HISTORY_RECENT_ENTRY_CHARS - 80)
                    + f" {COMPACTED_MARKER} — {len(content)} chars originally]"
                )
        elif len(content) > HISTORY_OLDER_ENTRY_CHARS:
            content = (
                _excerpt(content, HISTORY_OLDER_ENTRY_CHARS - 80)
                + f" {COMPACTED_MARKER} — {len(content)} chars originally]"
            )
        out.append({"role": item["role"], "content": content})
    # Still over budget (many entries): drop oldest non-system entries,
    # keeping at least the recent window. Runtime digests (system) are
    # short and factual; user/assistant prose goes first.
    while sum(len(item["content"]) for item in out) > max_chars and len(out) > keep_recent:
        drop = next((i for i, item in enumerate(out) if item["role"] != "system"), 0)
        out.pop(drop)
    return out
