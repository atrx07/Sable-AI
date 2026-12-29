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
  `git_push`, `undo_available`, `rollback`, `transaction_conflicts`, and
  `runtime_task` (`duration_ms`, `total_tokens`/`input_tokens`/
  `output_tokens`, `tool_call_count`, `model_turn_count`,
  `termination_reason`).
- **Slash commands as data**: `sable.ui.SLASH_COMMANDS`
  `(name, usage, description, needs_argument)` drives autocomplete and the
  command palette. Dispatch itself stays in the engine/CLI layer.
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
tool boundaries and before verification/Git phases, then converted into
the same structured cancelled result as classic Ctrl+C
(`final_status: cancelled`, `USER_ABORT`, undo preserved, no auto-commit).
Cancellation is therefore boundary-granular, not instant: an in-flight
model request or tool call finishes first. Frontends must say so instead
of faking an instant stop. A second, explicit force-exit may discard the
background result, labeled as such.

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

Token streaming is not implemented; activity events are the live signal.
When streaming lands it should arrive as structured delta events, not
scraped terminal output.
