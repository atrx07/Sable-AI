"""Honest token accounting: session vs all-time, pricing, /usage rendering.

Three scopes, never conflated:

- **task** — one ``Orchestrator.handle`` run (per-turn records on the result).
- **session** — this launch of the CLI. Session records resume across
  launches, so the persisted record total is NOT the session total; the
  CLI captures a launch baseline and reports the delta.
- **all-time** — every record in ``~/.sable/usage.jsonl`` (all workspaces,
  all launches), deduplicated by event_id.

Pricing is user-supplied only (``model_pricing`` in config). Sable ships
no prices and never invents one: absent pricing means cost is reported
unavailable, with the config shape shown.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)

PRICE_FIELDS = (
    "input_per_million",
    "output_per_million",
    "cache_read_per_million",
    "cache_write_per_million",
    "reasoning_per_million",
)


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


@dataclass
class UsageTotals:
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    calls: int = 0
    # "provider/model" -> UsageTotals, for per-model pricing.
    by_model: dict[str, "UsageTotals"] = field(default_factory=dict)

    def add(self, usage: Any, *, provider: str = "", model: str = "", calls: int = 1) -> None:
        raw = usage if isinstance(usage, dict) else {}
        for name in USAGE_FIELDS:
            setattr(self, name, getattr(self, name) + _count(raw.get(name)))
        self.calls += max(0, int(calls))
        key = f"{provider}/{model}" if provider or model else ""
        if key and key != "/":
            bucket = self.by_model.setdefault(key, UsageTotals())
            for name in USAGE_FIELDS:
                setattr(bucket, name, getattr(bucket, name) + _count(raw.get(name)))
            bucket.calls += max(0, int(calls))

    def delta_since(self, baseline: "UsageTotals") -> "UsageTotals":
        """This-launch totals: current minus the launch baseline."""
        out = UsageTotals(calls=max(0, self.calls - baseline.calls))
        for name in USAGE_FIELDS:
            setattr(out, name, max(0, getattr(self, name) - getattr(baseline, name)))
        for key, bucket in self.by_model.items():
            base = baseline.by_model.get(key, UsageTotals())
            out.by_model[key] = bucket.delta_since(base)
        return out

    def to_dict(self) -> dict[str, Any]:
        data = {name: getattr(self, name) for name in USAGE_FIELDS}
        data["calls"] = self.calls
        data["by_model"] = {
            key: {name: getattr(bucket, name) for name in USAGE_FIELDS} | {"calls": bucket.calls}
            for key, bucket in sorted(self.by_model.items())
        }
        return data

    @classmethod
    def from_record(cls, record: Any) -> "UsageTotals":
        """Totals from a persisted session/task record (attribute or dict)."""
        out = cls()
        for name in USAGE_FIELDS:
            value = record.get(name) if isinstance(record, dict) else getattr(record, name, 0)
            setattr(out, name, _count(value))
        calls = (
            record.get("total_model_calls", record.get("model_turn_count", 0))
            if isinstance(record, dict)
            else getattr(record, "total_model_calls", getattr(record, "model_turn_count", 0))
        )
        out.calls = _count(calls)
        return out


def aggregate_usage_log(path: str | Path) -> UsageTotals:
    """All-time totals from usage.jsonl; malformed lines skipped, deduped."""
    totals = UsageTotals()
    seen: set[str] = set()
    try:
        handle = Path(path).open(encoding="utf-8", errors="replace")
    except OSError:
        return totals
    with handle:
        for line in handle:
            try:
                raw = json.loads(line)
            except (ValueError, json.JSONDecodeError):
                continue
            if not isinstance(raw, dict):
                continue
            if _count(raw.get("schema_version") or 1) > 1:
                continue
            event_id = str(raw.get("event_id") or "")
            if event_id:
                if event_id in seen:
                    continue
                seen.add(event_id)
            totals.add(
                raw.get("usage"),
                provider=str(raw.get("provider") or ""),
                model=str(raw.get("model") or ""),
            )
    return totals


def parse_pricing(cfg: dict) -> dict[str, dict[str, float]]:
    """Validate user pricing config; invalid entries dropped, never guessed.

    Shape: ``{"model_pricing": {"google-vertex/gemini-3.1-pro-preview":
    {"input_per_million": 2.0, "output_per_million": 12.0,
    "cache_read_per_million": 0.2, "reasoning_per_million": 12.0}}}``
    A bare model name (no provider prefix) also matches.
    """
    raw = cfg.get("model_pricing") if isinstance(cfg, dict) else None
    if not isinstance(raw, dict):
        return {}
    pricing: dict[str, dict[str, float]] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        rates: dict[str, float] = {}
        for name in PRICE_FIELDS:
            rate = value.get(name)
            if isinstance(rate, bool) or rate is None:
                continue
            try:
                rate = float(rate)
            except (TypeError, ValueError):
                continue
            if math.isfinite(rate) and rate >= 0:
                rates[name] = rate
        if rates:
            pricing[str(key)] = rates
    return pricing


def estimate_cost(totals: UsageTotals, pricing: dict[str, dict[str, float]]) -> dict[str, Any]:
    """Estimate USD cost from user pricing only.

    Bucket semantics (documented, provider-normalized): cache-read tokens
    are a subset of input on OpenAI/Vertex-style accounting, so when a
    cache-read rate is set they are priced at that rate instead of the
    input rate; reasoning tokens are a subset of output, priced at the
    reasoning rate instead of the output rate when set. Cache-write is
    priced additively (Anthropic reports it outside input). Models with
    no pricing entry are listed as unpriced — never silently zeroed into
    a confident total.
    """
    if not pricing:
        return {"available": False, "reason": "no model_pricing configured", "unpriced": []}
    buckets = totals.by_model or {"": totals}
    total = 0.0
    unpriced: list[str] = []
    per_model: dict[str, float] = {}
    for key, bucket in buckets.items():
        model = key.split("/", 1)[1] if "/" in key else key
        rates = pricing.get(key) or pricing.get(model)
        if not rates:
            if bucket.total_tokens or bucket.input_tokens or bucket.output_tokens:
                unpriced.append(key or "(unknown model)")
            continue
        cache_read = bucket.cache_read_tokens if "cache_read_per_million" in rates else 0
        reasoning = bucket.reasoning_tokens if "reasoning_per_million" in rates else 0
        cost = (
            max(0, bucket.input_tokens - cache_read) * rates.get("input_per_million", 0.0)
            + cache_read * rates.get("cache_read_per_million", 0.0)
            + bucket.cache_write_tokens * rates.get("cache_write_per_million", 0.0)
            + max(0, bucket.output_tokens - reasoning) * rates.get("output_per_million", 0.0)
            + reasoning * rates.get("reasoning_per_million", 0.0)
        ) / 1_000_000
        per_model[key] = round(cost, 6)
        total += cost
    return {
        "available": bool(per_model),
        "currency": "USD",
        "estimated_total": round(total, 6),
        "per_model": per_model,
        "unpriced": sorted(unpriced),
        "partial": bool(unpriced),
    }


def _fmt(value: int) -> str:
    return f"{int(value):,}"


def _totals_line(label: str, totals: UsageTotals) -> str:
    return (
        f"{label:<10} calls {_fmt(totals.calls):>6} · input {_fmt(totals.input_tokens):>10} · "
        f"output {_fmt(totals.output_tokens):>9} · reasoning {_fmt(totals.reasoning_tokens):>8} · "
        f"cache r/w {_fmt(totals.cache_read_tokens)}/{_fmt(totals.cache_write_tokens)} · "
        f"total {_fmt(totals.total_tokens):>10}"
    )


def render_usage_report(
    *,
    task_turns: list[dict[str, Any]] | None,
    session: UsageTotals,
    all_time: UsageTotals,
    pricing: dict[str, dict[str, float]],
    main_calls: int | None = None,
    fast_calls: int | None = None,
) -> str:
    """Plain-text /usage: per-turn table, session (this launch), all-time."""
    lines = ["Token usage"]
    if main_calls is not None or fast_calls is not None:
        lines.append(f"Calls      main {main_calls or 0} · fast {fast_calls or 0} (this launch)")
    turns = task_turns or []
    if turns:
        lines.append("Last task, per model turn:")
        lines.append(
            f"  {'#':>2} {'purpose':<22} {'input':>9} {'output':>8} "
            f"{'reason':>8} {'cache r/w':>15} {'total':>9}"
        )
        for index, turn in enumerate(turns, 1):
            usage = turn.get("usage") if isinstance(turn.get("usage"), dict) else {}
            lines.append(
                f"  {index:>2} {str(turn.get('purpose') or '')[:22]:<22} "
                f"{_fmt(_count(usage.get('input_tokens'))):>9} "
                f"{_fmt(_count(usage.get('output_tokens'))):>8} "
                f"{_fmt(_count(usage.get('reasoning_tokens'))):>8} "
                f"{_fmt(_count(usage.get('cache_read_tokens'))) + '/' + _fmt(_count(usage.get('cache_write_tokens'))):>15} "
                f"{_fmt(_count(usage.get('total_tokens'))):>9}"
            )
    else:
        lines.append("Last task: no model turns yet this launch.")
    lines.append(_totals_line("Session", session) + "  (this launch)")
    lines.append(_totals_line("All-time", all_time) + "  (usage.jsonl, all workspaces)")
    session_cost = estimate_cost(session, pricing)
    all_time_cost = estimate_cost(all_time, pricing)
    if session_cost["available"] or all_time_cost["available"]:
        lines.append(
            f"Cost       session ${session_cost.get('estimated_total', 0):.4f} · "
            f"all-time ${all_time_cost.get('estimated_total', 0):.4f} "
            "(estimated from your model_pricing config)"
        )
        unpriced = sorted(set(session_cost["unpriced"]) | set(all_time_cost["unpriced"]))
        if unpriced:
            lines.append(f"           unpriced models excluded: {', '.join(unpriced)}")
    else:
        lines.append(
            "Cost       unavailable — no prices configured. Add model_pricing to "
            "~/.sable/config.json, e.g. "
            '{"model_pricing": {"<provider>/<model>": {"input_per_million": 0, '
            '"output_per_million": 0}}} with your provider\'s rates. '
            "Sable ships no prices and never invents one."
        )
    return "\n".join(lines)
