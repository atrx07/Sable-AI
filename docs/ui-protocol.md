# UI protocol

The contract every Sable frontend consumes. The Python TUI
(`sable/tui.py`, prompt_toolkit) is the first implementation; the planned
Node.js port mirrors this document instead of re-deriving behavior from the
classic renderer. Frontends render structured truth — they never infer
success, grant capabilities, or hold engine logic.

## Zones

Every task renders in three separated zones, in this order:

1. **Activity** (dim, live): phase changes, status messages, context
   selection (with selected filenames), tool results (with target
   path/command), verification checks, repair/rollback notices.
2. **Reply** (the focus): the model's `chat_reply` with the runtime-owned
   `[RUNTIME]` suffix split out (`presentation.split_runtime_reply`).
3. **Report** (dim, below the reply): runtime outcome line, coverage
   (`seeded/read/covered` of total files), changed files, verification
   overall state, real Git outcomes only, undo hint, and the meta footer
   (mode · model · duration · tokens · status label). Git/policy lines
   appear only when git was attempted/denied or files changed — never
   as boilerplate on read-only tasks. A denied/failed optional tool the
   agent recovered from renders as a dim/amber "recovered" note and does
   not label the task BLOCKED; BLOCKED is reserved for required actions
   policy refused or work that could not complete.

Status labels come from `presentation.status_label_for_result`. Unverified
work never renders as verified; verification overall states
(PASS / PASS_WITH_OPTIONAL_SKIPS / FAIL / INCOMPLETE / BLOCKED / SKIPPED)
stay distinct. Failure, blocked, and cancelled states render prominently.

## Inputs a frontend consumes

- **Runtime events** (`RuntimeEvent`: `event_id`, `timestamp`, `event_type`,
  `phase`, `metadata`). Activity rendering uses at least `PHASE_CHANGED`
  (`to`), `CONTEXT_SELECTED` (`files_selected`, `files_considered`, optional
  `items[].path/reasons`, `intent`, `coverage_partial`), `TOOL_RESULT`
  (`tool`, `target`, `success`,
  `changed_files`, `error_excerpt` — "deferred" in the excerpt renders as
  deferred, never FAIL), `VERIFICATION_CHECK_*` (`status`, `name`),
  `REPAIR_STARTED` (`loop`), and `ROLLBACK` (`success`).
- **Status strings** via the orchestrator `on_status` callback (activity).
- **Result dict** from `Orchestrator.handle`: `final_status`, `chat_reply`,
  `changed_files`, `tool_results` (each with `target`), `tool_failures`
  (`tool`, `target`, `denied`, `required`, `recovered`, `error_excerpt`),
  `context_selection` (`intent`, `items`, `coverage_partial`),
  `coverage` (`intent`, `total_files`, `seeded/read/covered` counts and
  file lists, `unread_files`, `partial`, `claim_mismatch` — runtime
  counted from seeded items + successful read-tool targets, never from
  model prose), `verification_loops`, `commit_sha`,
  `git_push`, `undo_available`, `rollback`, `transaction_conflicts`,
  `action_intent` (`kind`: `read_only`/`mutate`/`neutral` — a read-only
  question/audit task withholds write tools even in build mode),
  `stored_plan` (schema-versioned plan from plan mode: `steps[]` with
  `action`/`description`/optional `path`; build mode executes it on
  "do it"), `scratch_cleaned` (helper files the runtime removed), and
  `runtime_task` (`duration_ms`, `total_tokens`/`input_tokens`/
  `output_tokens`, `tool_call_count`, `model_turn_count`,
  `termination_reason`).
- **Slash commands as data**: `sable.ui.SLASH_COMMANDS`
  `(name, usage, description, needs_argument)` drives autocomplete and the
  command palette. Dispatch itself stays in the engine/CLI layer.
  Typing `/` in the chatbox opens an upward suggestion list floating
  above the chatbox (max 8 rows, command + description, selected row
  highlighted): it trims to closest matches per letter (prefix first,
  then fuzzy), Up/Down navigates with wrap, Tab/Enter completes into
  the chatbox (Enter on an exact command submits it), Esc dismisses
  until the text changes. The list overlays the transcript and never
  moves the chatbox, divider, or scroll position.
- **Status label colors**: completed work never renders as failure —
  `COMPLETED · VERIFIED` green, `COMPLETED · UNVERIFIED` /
  `SYNTAX ONLY` / `PLAN ONLY` amber, red only for
  FAILED/BLOCKED/CANCELLED/ABORTED/ERROR. The report zone has exactly
  one header (`· report`); the runtime's final report phase gets no
  separate activity line.
- **Session/status facts**: workspace, Git branch, provider label, main
  model, mode, verification scope, token scopes, undo availability. Token
  scopes are structured (`sable.usage.UsageTotals`): **session** is this
  launch only (delta from a launch baseline — persisted session records
  resume across launches and their totals must never be labeled session),
  **all-time** aggregates `usage.jsonl`, and each result carries
  `usage_turns` (per model turn: purpose/provider/model/latency/usage with
  input/output/total/cache-read/cache-write/reasoning) plus `compaction`
  stats. Frontends label scopes exactly; cost comes only from
  user-supplied `model_pricing`, never invented prices.
  The Python TUI shows mode/model/verify at the left of a slim status
  strip above the chatbox and right-aligns live details there (working/
  cancel hint, last-task coverage, labeled session tokens, undo);
  below the input an info row carries workspace/branch left and
  provider/model right. No right sidebar; other frontends may lay
  these out differently. Narrow terminals drop right-side details in
  priority order instead of overflowing.

## Tool discipline and session continuity

- Question/audit intent is read-only in every mode: write schemas are
  withheld and a write attempt is denied with a clear reason, never
  executed. CSV/TSV questions use the `data_stats` read tool (header,
  row count, per-column first/last and numeric sum/min/max) instead of
  a scratch script; scratch-named files created during an edit task
  are cleaned up and recorded in `scratch_cleaned`.
- Command guidance is OS-aware: Unix tools (`wc`, `ls`, `cat`, …) are
  denied with the dedicated-tool alternative, naming Windows when the
  host is Windows. Plan-mode denials suggest `/mode build`, never yolo
  for a trivial edit.
- Verification sections render only when code changed and verification
  ran (or was required); read-only and non-code (`.txt`) tasks carry
  no verification noise. Status labels still never claim verified
  when verification did not run.
- Mode switches are system events in history (`[MODE EVENT] …`), so a
  correct plan-mode refusal is never apologised for after switching to
  build. Simple create-file requests in plan mode produce a stored
  deterministic plan with no model call.
- `/undo` names the paths it restores; `/undo --dry-run` previews them
  first. Counts pluralize correctly (`1 file`, `2 files`).

## Presentation character

Sable's own look, not a clone of other agents: mostly monochrome on
near-black, amber reserved for the `◆` geometric mark, the chatbox
accent bar, the spinner, and heading markers. The chatbox is a slight
neutral grey panel; inline code and links are soft white/grey, the
reply spine is dim neutral grey. Neutral white reply text, normal
grey dim activity/report/footer/status text (no warm cast),
blue/cyan/red reserved for plan/build/yolo mode semantics. One header only (`◆ SABLE <workspace>`), no tagline.
User messages carry a `◆ you` label;
completed activity collapses to a single dim summary line (full detail
stays behind `/details`); the report is a compact strip under the reply.

## Markdown and scrolling

Reply-zone Markdown renders in the TUI: headings, bold/italic/strike,
inline code, fenced code blocks (no Markdown processing inside), lists,
blockquotes, rules, links (text + dim URL), simple tables readable.
Model text is untrusted: ANSI escapes are stripped before parsing and
output is styled fragments, never raw escapes. Classic mode keeps raw
Markdown text.

Transcript scrolling: auto-follow the tail while the user is at the
bottom; mouse wheel and PgUp/PgDn scroll; if the user scrolled up, new
content must not yank the view — show a "↓ new activity" indicator and
let End (or equivalent) jump back. Scrolling alone never raises that
indicator. Lines wrap to the exact terminal width (long words/paths
break safely) and scroll offsets count physical wrapped lines; a
resize re-wraps and keeps a following view on the tail. A thin
neutral-grey divider separates the transcript from the chatbox zone.
The chatbox has a fixed minimum height (status line + 3 input rows),
grows with multiline input to a cap, and is never squeezed or
overlapped; the transcript flexes. An info row and footer sit below
the input, with a breathing row on tall terminals.

## Approvals

Capability requests (`CapabilityRequest`: capability, action, source, risk,
tool, reason, target) are presented modally with exactly three decisions:
allow once, allow exact action for session, deny. Deny is the default:
Esc, Ctrl+C, EOF, and dismissal all deny. A frontend must never approve on
behalf of the user or widen a decision's scope.

## Cancellation

Frontends that run the engine on a worker thread pass a cooperative
`cancel_event` to `Orchestrator.handle`. It is checked at model-turn and
tool boundaries and before verification/Git phases, and — during a
streamed model response — between stream chunks, where the provider
closes the HTTP response mid-flight (true abort, not boundary wait).
The cancelled result (`final_status: cancelled`, `USER_ABORT`, undo
preserved, no auto-commit) carries `partial_reply` plus the partial
turn's reported usage in `usage_turns`/`model_usage` when the provider
reported it; input already received by the provider is still billed.
A second, explicit force-exit may discard the background result,
labeled as such.

## Streaming

`Orchestrator.handle(..., on_delta=...)` receives structured
`StreamDelta` events (`{"type": "text_delta", "text", "provider",
"model"}`) and `MODEL_DELTA` runtime events (char counts only, no
content in traces). Providers stream natively: OpenAI-compatible SSE
(Groq/OpenAI/DeepSeek/AgentRouter/Ollama, NDJSON lines also parsed),
Anthropic Messages SSE, Vertex `:streamGenerateContent?alt=sse`.
Tool-call deltas accumulate into the same `ModelToolCall` shape.
If a provider rejects streaming before emitting anything, the router
retries once non-streaming and marks `stream_fallback`; it never
retries after partial output. `streaming: false` in config disables
it; quiet/JSON output never streams to stdout.

## Input requests

Interactive commands (`/keys`, `/config`, delete/commit confirmations)
request line input through the frontend; secret prompts are masked.
Cancelling an input request raises the same interrupt/EOF semantics as
classic mode. Secret values are never echoed into the transcript, and all
transcript text passes secret redaction.

## Fallbacks

The TUI is only for interactive chat on a real color-capable terminal.
`--classic`, `--plain`, `--quiet`, `--json`, `sable run`, non-TTY
stdin/stdout, `NO_COLOR`, `--no-color`, and `TERM=dumb` keep the classic
line-oriented shell. If the TUI toolkit is unavailable or fails to start,
the frontend falls back to classic with a one-line notice.

## Not yet in the protocol

Sidebar context-window percentage (no authoritative per-provider
context data yet) and in-transcript search.
