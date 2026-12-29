"""Stable, bounded machine-output contracts for Sable one-shot runs."""

from __future__ import annotations

from typing import Any

from .cli_args import exit_code_for_result
from .config import redact_secrets
from .runtime import verification_depth

SCHEMA_VERSION = 1


def _safe(value: Any, limit: int = 1000) -> str:
    return redact_secrets("" if value is None else str(value))[:limit]


def _items(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _verification_status(result: dict[str, Any], runtime: dict[str, Any]) -> str:
    loops = result.get("verification_loops", [])
    if isinstance(loops, list) and loops:
        latest = loops[-1]
        if isinstance(latest, dict):
            explicit = latest.get("overall_status") or latest.get("status")
            if explicit:
                return _safe(explicit, 60).upper()
    verification = runtime.get("verification", {})
    if isinstance(verification, dict):
        explicit = verification.get("overall_status") or verification.get("status")
        if explicit:
            return _safe(explicit, 60).upper()
    return "SKIPPED"


def _verification_depth(result: dict[str, Any], runtime: dict[str, Any]) -> str:
    """Depth of the verification that ran: SYNTAX_ONLY / UNIT_TESTED / FULL / NONE.

    The ``verified`` bool is unchanged; this field says what the verification
    actually covered.
    """
    verification = runtime.get("verification", {})
    if isinstance(verification, dict):
        depth = verification.get("depth")
        if depth:
            return _safe(depth, 30).upper()
    loops = result.get("verification_loops", [])
    if isinstance(loops, list) and loops and isinstance(loops[-1], dict):
        return verification_depth(loops[-1])
    return "NONE"


def _public_checks(result: dict[str, Any]) -> list[dict[str, Any]]:
    loops = result.get("verification_loops", [])
    if not isinstance(loops, list) or not loops or not isinstance(loops[-1], dict):
        return []
    checks: list[dict[str, Any]] = []
    for item in _items(loops[-1].get("checks", []))[:100]:
        if isinstance(item, dict):
            check = item.get("check", {}) if isinstance(item.get("check"), dict) else {}
            checks.append(
                {
                    "name": _safe(check.get("name", item.get("name", "check")), 160),
                    "status": _safe(item.get("status", "UNKNOWN"), 60).upper(),
                    "classification": _safe(item.get("classification", "NONE"), 80).upper(),
                }
            )
            continue
        status = getattr(item, "status", "UNKNOWN")
        classification = getattr(item, "classification", "NONE")
        checks.append(
            {
                "name": _safe(getattr(item, "name", "check"), 160),
                "status": _safe(getattr(status, "value", status), 60).upper(),
                "classification": _safe(
                    getattr(classification, "value", classification), 80
                ).upper(),
            }
        )
    return checks


def build_json_result(
    result: dict[str, Any],
    *,
    verification_enabled: bool = True,
) -> dict[str, Any]:
    """Build schema v1 from structured task data without raw tool output."""
    runtime = result.get("runtime_task", {})
    if not isinstance(runtime, dict):
        runtime = {}
    final_status = _safe(result.get("final_status", "unknown"), 80).lower()
    if final_status in {"pass", "built", "plan"}:
        status = "completed"
    elif final_status == "cancelled":
        status = "cancelled"
    elif final_status in {
        "blocked",
        "verification_incomplete",
        "verification_blocked",
        "verification_integrity_blocked",
    }:
        status = "blocked"
    else:
        status = "failed"
    verification_status = _verification_status(result, runtime)
    purposes = _items(runtime.get("routing_purposes", []))
    fast_calls = sum(1 for purpose in purposes if str(purpose).upper() == "FAST_CONTEXT_SUMMARY")
    total_calls = _count(runtime.get("model_turn_count", result.get("agent_steps", 0)))
    public: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "result": final_status,
        "verified": bool(
            verification_enabled and verification_status in {"PASS", "PASS_WITH_OPTIONAL_SKIPS"}
        ),
        "verification_depth": _verification_depth(result, runtime),
        "verification_enabled": bool(verification_enabled),
        "verification_status": verification_status,
        "task_id": _safe(result.get("task_id") or runtime.get("task_id"), 160) or None,
        "session_id": _safe(runtime.get("session_id"), 160) or None,
        "transaction_id": _safe(result.get("transaction_id") or runtime.get("transaction_id"), 160)
        or None,
        "changed_files": [
            _safe(path, 500) for path in _items(result.get("changed_files", []))[:500]
        ],
        "commit": _safe(result.get("commit_sha"), 160) or None,
        "usage": {
            "main_model_calls": max(0, total_calls - fast_calls),
            "fast_model_calls": fast_calls,
            "input_tokens": _count(runtime.get("input_tokens", 0)),
            "output_tokens": _count(runtime.get("output_tokens", 0)),
            "total_tokens": _count(runtime.get("total_tokens", 0)),
            "cache_read_tokens": _count(runtime.get("cache_read_tokens", 0)),
            "cache_write_tokens": _count(runtime.get("cache_write_tokens", 0)),
            "reasoning_tokens": _count(runtime.get("reasoning_tokens", 0)),
            "turns": [
                {
                    "purpose": _safe(turn.get("purpose"), 60),
                    "provider": _safe(turn.get("provider"), 80),
                    "model": _safe(turn.get("model"), 160),
                    **{
                        name: _count((turn.get("usage") or {}).get(name, 0))
                        for name in (
                            "input_tokens",
                            "output_tokens",
                            "total_tokens",
                            "cache_read_tokens",
                            "cache_write_tokens",
                            "reasoning_tokens",
                        )
                    },
                }
                for turn in _items(result.get("usage_turns", []))[:50]
                if isinstance(turn, dict)
            ],
        },
        "duration_ms": _count(runtime.get("duration_ms", 0)),
        "exit_reason": _safe(runtime.get("termination_reason"), 100) or None,
        "exit_code": int(exit_code_for_result(result)),
        "summary": _safe(result.get("chat_reply"), 4000),
        "verification_checks": _public_checks(result),
    }
    if result.get("undo_available"):
        public["undo_available"] = True
    if runtime.get("selected_provider"):
        public["provider"] = _safe(runtime["selected_provider"], 80)
    if runtime.get("selected_main_model"):
        public["main_model"] = _safe(runtime["selected_main_model"], 160)
    if isinstance(result.get("rollback"), dict):
        public["rollback"] = {
            "success": bool(result["rollback"].get("success")),
            "changed_files": [
                _safe(path, 500)
                for path in _items(result["rollback"].get("changed_files", []))[:500]
            ],
        }
    warnings = [_safe(item, 500) for item in _items(result.get("trace_errors", []))[:20]]
    if warnings:
        public["warnings"] = warnings
    coverage = result.get("coverage")
    if isinstance(coverage, dict) and coverage:
        public["coverage"] = {
            "intent": _safe(coverage.get("intent", "normal"), 40),
            "total_files": _count(coverage.get("total_files", 0)),
            "seeded_count": _count(coverage.get("seeded_count", 0)),
            "read_count": _count(coverage.get("read_count", 0)),
            "covered_count": _count(coverage.get("covered_count", 0)),
            "partial": bool(coverage.get("partial")),
            "claim_mismatch": bool(coverage.get("claim_mismatch")),
            "unread_files": [
                _safe(path, 300) for path in _items(coverage.get("unread_files", []))[:50]
            ],
        }
    failures = [
        {
            "tool": _safe(item.get("tool", "tool"), 80),
            "target": _safe(item.get("target", ""), 200),
            "denied": bool(item.get("denied")),
            "recovered": bool(item.get("recovered")),
        }
        for item in _items(result.get("tool_failures", []))[:50]
        if isinstance(item, dict)
    ]
    if failures:
        public["tool_failures"] = failures
    intent = result.get("action_intent")
    if isinstance(intent, dict) and intent:
        public["action_intent"] = {"kind": _safe(intent.get("kind", "neutral"), 40)}
    plan = result.get("stored_plan")
    if isinstance(plan, dict) and plan:
        public["stored_plan"] = {
            "schema_version": _count(plan.get("schema_version", 1)),
            "source": _safe(plan.get("source", ""), 40),
            "steps": [
                {
                    "action": _safe(step.get("action", "step"), 60),
                    "description": _safe(step.get("description", ""), 300),
                    **({"path": _safe(step["path"], 300)} if step.get("path") else {}),
                }
                for step in _items(plan.get("steps", []))[:20]
                if isinstance(step, dict)
            ],
        }
    cleaned = [_safe(path, 300) for path in _items(result.get("scratch_cleaned", []))[:20]]
    if cleaned:
        public["scratch_cleaned"] = cleaned
    return public


__all__ = ["SCHEMA_VERSION", "build_json_result"]
