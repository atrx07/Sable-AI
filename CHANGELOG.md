# Changelog

User-visible changes are curated here. No historical release dates are inferred.
The current source version is 2.1.0. See GitHub Releases for publication status.

## [Unreleased]

### Added

- Typing `/` in the TUI chatbox opens an upward slash-command
  suggestion list above the input (closest matches trim per letter,
  command + description, Up/Down select, Tab/Enter complete, Esc
  dismiss), floating over the transcript without moving the chatbox.
- Streaming replies with true Ctrl+C abort: native SSE streaming for
  OpenAI-compatible providers (incl. Ollama), Anthropic, and Vertex
  (`streamGenerateContent`), structured `StreamDelta`/`MODEL_DELTA`
  events for frontends, tool-call delta accumulation, one non-streaming
  fallback when a provider rejects streaming before emitting anything,
  and mid-flight HTTP abort on cancel with the partial reply and its
  reported usage preserved in the cancelled result and usage log.
  `streaming: false` in config disables it.
- `/help [query]` search with start-here commands, examples, and real
  shortcut lists; `/model [fast] <name>` and `/provider [name]`
  switching with validation and persistence; `/diff` falls back to
  Sable transaction snapshots in non-Git workspaces instead of a raw
  git error.
- `apply_patch` accepts the `*** Begin Patch` dialect (Add/Update/Delete
  File, context-located hunks, ambiguity rejected) alongside unified
  diffs — the dialect some models emit natively no longer dead-ends
  build mode.

- Full-screen TUI for interactive chat (prompt_toolkit): chatbox pinned at
  the bottom, scrollable activity/reply/report transcript, slim status strip,
  slash-command and `@file` autocomplete, `shift+tab` plan/build cycle
  (yolo stays explicit via `/mode yolo`), `ctrl+p` command palette,
  approval modal with deny-by-default, masked secret prompts, and
  cooperative `ctrl+c` cancellation at model/tool boundaries. Classic
  shell remains via `--classic`/`--plain`/non-TTY/`NO_COLOR`, with
  automatic fallback if the TUI cannot start. The frontend contract for
  future ports is documented in `docs/ui-protocol.md`.
- Google Vertex AI as an optional hosted provider (`google-vertex`): project-scoped
  standard API keys bill the configured Google Cloud project, Express mode keys work without
  a project, Gemini tool calling (including Gemini 3 thought signatures within a session)
  is normalized, and `sable doctor` reports the endpoint offline. Live-verified
  2026-12-22 on `gemini-3.1-pro-preview` (discovery, chat, tool call, full
  plan-mode task).
- Append-only counts-only usage log at `~/.sable/usage.jsonl` (schema version 1): one record per model response with provider, model, and input/output/total plus cache-read, cache-write, and reasoning token buckets where the provider API reports them. It is a stable parser target for external token-usage tools, is never pruned by session retention, and contains no content or paths. `SABLE_HOME` can relocate the whole state root.

### Changed

- Tool discipline + session continuity (buckets 4+5): question/audit
  intent is read-only even in build mode (write tools withheld, clear
  denial), new `data_stats` tool answers CSV/TSV header/rows/sum
  questions without scratch scripts, scratch-named helper files are
  auto-cleaned, command guidance is OS-aware (`wc` on Windows points
  at `data_stats`), verification sections only for code changes,
  mode switches recorded as history events (no false apology after a
  correct plan refusal), plan mode stores an executable plan (simple
  create-file plans are deterministic, no model call; "do it" in build
  executes it), plan denials suggest build not yolo, `/undo` names
  restored paths with `--dry-run` preview, and count grammar fixed
  (`1 file`, not `1 files`).

- Token round 3: honest token accounting (chatbox/`/usage` show labeled
  session = this launch vs all-time = `usage.jsonl`; per-turn
  input/output/reasoning/cache table; reasoning no longer hidden in the
  total), deterministic tool-result/history compaction before each model
  send (recent batch verbatim, older results digest with re-read pointer,
  pairing/thought signatures untouched), optional user `model_pricing`
  for `/cost` (no shipped/invented prices), Vertex explicit
  `cachedContent` behind an opt-in flag (default off, fallback uncached),
  and trimmed tool-schema descriptions (~690 chars/turn).

- Context/coverage honesty: deterministic request intent (broad audit /
  per-file enumeration seed every file in small workspaces including
  CSV/TSV header+row summaries; "without reading any files" seeds
  nothing), activity shows selected filenames and tool targets
  (path/range/command), runtime-tracked coverage on every result
  (seeded/read/covered, unread list in `/details`, full-coverage claim
  mismatch flagged), and status honesty — a denied optional tool the
  agent recovered from no longer labels a completed task BLOCKED, and
  git/policy boilerplate leaves read-only reports. TUI chatbox polish:
  thin neutral divider above the chatbox zone, one more default input
  row, right-aligned status details (coverage, labeled session tokens,
  undo, cancel hint), and a workspace/provider info row below the
  input.
- TUI character and fixes: Sable's own identity (◆ mark, neutral greys
  with sparse amber accents, white replies, grey activity, no
  opencode-style Context sidebar, no tagline), Markdown rendering in the
  reply zone, activity collapsed to a summary line on completion,
  transcript pre-wrapped to the exact terminal width with real scrolling
  (auto-follow tail, mouse wheel, PgUp/PgDn, "↓ new activity" indicator
  instead of yanking), and a slight-grey minimum-height chatbox that is
  never squeezed or overlapped by the transcript.

- CLI UX: bare `sable` now opens an interactive session in the current directory
  (same as `sable .`) instead of silently opening a default project; project
  slots remain available explicitly via `/project`. Task output is reply-first
  with a compact colored mode/model/duration/token meta line, changed files,
  verification state, and real Git outcomes only — the full report moved behind
  `/details` and `--verbose`. Startup and the prompt show mode and model with
  Sable's amber accent; live tool/phase/context events are compact symbols
  (deferred tools no longer read as failures). Ctrl+C during a task cancels
  back to the prompt, and Ctrl+C anywhere else exits cleanly with code 130
  instead of a traceback. Task output is now split into three separated
  zones — dim activity (phases, status, context, tools) under one header,
  the reply as the focus behind an amber bar wrapped to a readable width,
  and a dim report zone holding the runtime outcome/policy line (no longer
  appended inside the reply), changed files, verification and Git truth,
  and the meta footer.
- Token efficiency: independent read-only tool calls batch up to 4 per model turn (mutations stay serial, one per turn, and a mutation after reads waits for the read results); the runtime evidence block is replaced in place instead of appended every step; plan mode sends read-only tool schemas only; final-summary calls send no tool schemas. Dispatch policy and capability checks are unchanged.
- Token efficiency round 2: purpose-based `reasoning_effort` config (`auto` default: medium main, low fast/final) mapped to Vertex `thinkingConfig`, Groq gpt-oss and OpenAI reasoning models; repository context budget halved to 6000 chars and the fast-summary call no longer fires on normally-selected context; Anthropic ephemeral prompt-cache breakpoints on the stable system prefix and tool definitions; tool results capped at 3000 chars with range-read guidance and grep/search capped at 50 matches with narrowing hints.

### Fixed

- Streamed replies no longer show a duplicate report header: the
  runtime's final `report` phase line rendered as a bare "report" above
  the `· report` zone header (with a double blank in the TUI). The zone
  header is the single label now, with exactly one blank separator.
- `/details` status header colors: completed unverified is amber and
  verified is green instead of failure red; red is reserved for
  genuine failure/blocked/cancelled outcomes.

## [2.1.0] - 2026-12-03

### Added

- Keyless local inference with Ollama. Discover installed models, run Sable tasks against a loopback Ollama endpoint, and check local configuration with offline `sable doctor`.
- AgentRouter as an optional hosted beta provider with live model discovery, normalized tool calls and usage, and structured quota and rate-limit errors.
- One-shot JSON optionally records the runtime-selected provider and main model.
- Groq client now waits out rate limits (honouring Retry-After, up to three retries per request) instead of aborting the run, and /keys notes that free-tier Groq runs may take longer to finish.

### Fixed

- Sable's Git tools check configured clean, smudge and process commands before operations that can run filters. Strict mode allows exact Git LFS commands. Permissive mode warns and continues during inspection, while mutations still require exact Git LFS commands. Configure the policy in `~/.sable/config.json` or with `SABLE_GIT_FILTER_POLICY`; doctor reports refusals.
- Direct Git and workspace commands honor plan mode's read-only ceiling. Undo previews remain available.
- Provider failures use exit code 30, and doctor and session diagnostics report the selected provider.
- Agent replies are now accompanied by runtime-owned evidence: the final reply shows what actually ran, what verification checked, and what Git state resulted, so the agent can no longer claim work is done, staged, or pushed without tool evidence behind the claim.
- Verification results carry a depth label (for example SYNTAX ONLY) instead of a bare "Verified", and history digests and session recaps always state whether the work was committed.
- Git state (branch, staged and untracked files, remote) is now part of the agent's prompt; a detached HEAD fails closed instead of silently resolving to "main", and a failed pull reports a mid-rebase state instead of leaving it unmentioned.
- Git hooks no longer run with ambient credentials during runtime Git operations or auto-commit; repo config is scanned for code-execution keys before remote operations; and the whole `.git/` subtree is blocked from file tools.
- Secret redaction covers truncated PEM bodies and password-only URLs, and Git subprocesses drop environment variables whose values look like secrets.
- Deterministic truthfulness scenarios m7.2/m7.3/m7.5 added to the evaluation baseline.

## [2.0.0] - 2026-11-05

### Documentation evidence audit

- Replace undated typing, coverage, security-scan, and platform observations with
  source-linked validation scopes and reproduction guidance. Treat configured
  thresholds separately from observed results and external repository settings.
- Label demo summaries as expected scripted behavior rather than an archived run;
  remove unsupported personal narrative from suggested launch copy.

### Added

- Direct OpenAI, Anthropic, and DeepSeek provider adapters alongside Groq
  (Groq remains the default; the new adapters are beta — mocked-test coverage
  only, no live paid-API smoke tests yet; see `docs/providers.md`).
- Python verification falls back to `python3` when no `python` alias exists on
  PATH, so python3-only hosts no longer report Python checks UNAVAILABLE and
  verification INCOMPLETE; `sable doctor` reports the configured provider
  instead of always naming Groq.
- Live-evaluation reports now name the configured provider instead of always
  reporting Groq (the live provider construction already dispatched correctly;
  only the report label was wrong).
- Troubleshooting and FAQ guide covering provider keys, verification
  INCOMPLETE, rate limits, patch-dialect retries, the Termux-only installer,
  modes/approvals, and undo conflicts, plus a dated recorded demo run in
  `docs/demo.md`.
- Implementation evidence map linking documented capabilities to source, tests,
  deterministic scenarios, and CI configuration.
- Roadmap baseline comparisons, proposed acceptance criteria, and dependency order
  for future work; these are planning material, not shipped features.
- Product-first README with source-install guidance, bounded safety claims,
  baseline requirements, limitations, and documentation navigation.
- Maintainable Mermaid architecture, lifecycle, trust-boundary, verification,
  transaction, and evaluation diagrams grounded in the implemented components.
- Reproducible scripted showcase demos for repair, multi-file change, capability
  denial, bounded repair, conflict-aware undo, and machine automation.
- Unpublished 2.0.0 release-note draft, owner release-candidate checklist, and
  evidence-based repository/portfolio launch material.
- Packaging metadata, one derived version source, explicit developer/release extras,
  wheel/sdist content checks and clean installed-CLI smoke tests.
- Ruff lint/format policy, configured coverage floor, runtime dependency audit,
  production Bandit/CodeQL scans and weekly Dependabot checks.
- Contributor setup, issue/PR templates, private security-reporting guidance and
  explicit platform/support expectations.
- Manual, dry-run-default release validation with exact tag/version and prior-CI
  checks, SHA-256 integrity files, curated notes and separately gated GitHub/PyPI
  jobs. Publication requires external owner setup and explicit approval.
- Immutable current Action pins, Windows installed-wheel CI, downloaded-artifact
  checksum verification and a core-test matrix that avoids repeated eval suites.

### Fixed

- Generic CLI installation instructions now use a virtual environment and source
  installation; the Termux installer is identified separately.
- Documentation distinguishes session-history reopening from interrupted-task
  resume, hosted inference from local execution, and baseline requirements from
  observed evaluation results.
- Documented unified-diff recovery guidance for unsupported Codex-style patch
  wrappers, with links to its parser, tool schema, and regression tests.
- Fresh installations now use Groq's supported GPT-OSS 20B production model
  as the default fast model; explicit saved model choices remain unchanged.
- Environment-provided Groq keys are resolved at use time rather than copied into
  saved config during token accounting. Explicitly configured keys retain their
  existing plaintext-storage contract; config writes are now atomic and private
  from creation on POSIX.
- Key-slot display no longer includes credential prefixes/suffixes or short keys.
- The Termux installer keeps pip package-manager-owned, installs from its own
  source path, and rejects non-Termux hosts before any package operations.

### Existing v2 development foundation

- Bounded agent/runtime budgets and provider routing; workspace/capability checks
  with explicit native/PRoot execution guarantees.
- Reversible file-tool transactions, conflict-aware rollback, bounded sessions
  and redacted runtime traces.
- Repository context selection, deterministic verification and bounded repair
  with test-integrity safeguards.
- Interactive and single-task CLI, machine-readable task results, offline doctor
  and cancellation handling.
- Deterministic/adversarial/resilience evaluations, committed acceptance
  baseline and separately opt-in live evaluations.

These features reduce specific risks; they do not provide kernel isolation or
guarantee that arbitrary project code is safe. See [SECURITY.md](SECURITY.md).
