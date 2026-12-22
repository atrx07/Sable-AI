# Sessions and runtime traces

Sable stores a small, workspace-keyed session record under
`~/.sable/sessions/<workspace-hash>/` (with a private temporary fallback when
the config directory is unavailable). The storage contains session metadata,
one bounded JSON file per retained task, and a redacted JSONL event trace.

Session metadata and retained task summaries reopen after a normal CLI restart.
This does not resume an interrupted task or restore its model conversation,
execution phase, or capability grants. Durable task continuation is proposed in
the [roadmap](roadmap.md); transaction checkpoints support file recovery rather
than execution replay. `/session` prints the active
summary, `/session list` lists retained sessions, and `/session show <id>`
shows a selected summary. `/trace` prints the current session's compact event
timeline; `/trace <task-id>` filters it to one task.

Persistence is best-effort observability. A storage or serialization failure is
reported in the task's `trace_errors` field and never changes the coding task's
success, verification, rollback, or policy outcome. Values are recursively
bounded and passed through the same secret redaction rules used by the runtime.
Trace retention is bounded by event count and bytes; old sessions and task
summaries are pruned deterministically.

## Usage log (`usage.jsonl`)

Alongside the session store, Sable appends one counts-only JSON object per
model response to `~/.sable/usage.jsonl`. This file is the stable parser
target for external token-usage tools (for example leaderboard clients that
read local agent logs): it is never pruned or rotated by session retention,
contains no prompt/response content, no file paths, and no workspace path
(the workspace is represented by the same 20-hex hash used for the session
directory). Records are deduplicated by `event_id`, so re-recording a task
never double-counts. Writing is best-effort and never fails a task; plan
mode records usage exactly like the event trace does, because the model
calls really happened.

```json
{"schema_version": 1, "timestamp": "2026-12-22T13:05:31.123456+00:00",
 "event_id": "<uuid4 hex>", "session_id": "session-...",
 "workspace_hash": "<20 hex>", "provider": "anthropic",
 "model": "claude-test", "purpose": "MAIN_REASONING",
 "usage": {"input_tokens": 100, "output_tokens": 40, "total_tokens": 225,
           "cache_read_tokens": 60, "cache_write_tokens": 25,
           "reasoning_tokens": 0},
 "latency_ms": 1234}
```

Field semantics parsers must respect:

- `schema_version` versions this record shape; field meanings will not
  change within a version.
- Cache/reasoning buckets are reported as each provider API reports them.
  For OpenAI-compatible providers, `input_tokens` already includes cached
  tokens and `output_tokens` already includes reasoning tokens (the buckets
  are informational subsets). For Anthropic, `input_tokens` excludes cache
  reads/writes, and `total_tokens` includes them. Parsers that split
  buckets must not double-count either way.
- Deterministic-fallback responses are recorded with zero usage; parsers
  should skip zero-total rows.
- Aggregates elsewhere (`metadata.json`, `tasks/*.json`, the Groq
  `token_usage` counters in `config.json`) must not be parsed alongside
  this log; they would double-count.

Set `SABLE_HOME` to an absolute path to move the whole state root (config,
sessions, transactions, and `usage.jsonl`) away from `~/.sable`; external
tools and tests can use it to point at a fixture home. Relative values are
rejected at startup rather than silently splitting state across two roots.
