"""Interactive Termux-friendly CLI for Sable v2."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .capabilities import ApprovalDecision, CapabilityRequest
from .cli_args import resolve_workspace
from .cli_settings import SettingsCommandsMixin
from .cli_workspace import WorkspaceCommandsMixin
from .config import (
    LEGACY_GIT_CREDS_FILE,
    get_active_key,
    get_provider,
    get_reasoning_effort,
    load_config,
    provider_label,
    provider_requires_key,
)
from .doctor import diagnose
from .doctor import render_text as render_doctor_text
from .groq_client import GroqClient
from .main_agent import MainAgent
from .orchestrator import Orchestrator
from .presentation import PlainRenderer, create_renderer
from .providers import ModelRouter
from .security import VALID_MODES
from .sessions import SessionManager
from .tools import ToolExecutor
from .ui import ACCENT, BLU, CYN, DIM, GRN, RED, YLW, B, R, render_help
from .usage import UsageTotals, aggregate_usage_log, parse_pricing, render_usage_report
from .verification import VerificationScope
from .verifier import Verifier


class CLI(SettingsCommandsMixin, WorkspaceCommandsMixin):
    def __init__(
        self,
        workspace: str | Path | None = None,
        *,
        interactive_approvals: bool = True,
        input_stream=None,
    ):
        self.cfg = load_config()
        self.mode = (
            self.cfg.get("mode", "build") if self.cfg.get("mode") in VALID_MODES else "build"
        )
        self.verify_enabled = bool(self.cfg.get("verify_after_changes", True))
        try:
            self.verification_scope = VerificationScope.parse(
                self.cfg.get("verification_scope", "affected")
            ).value.lower()
        except ValueError:
            self.verification_scope = "affected"
        self.run_command: str | None = None
        self.current_project = "default"
        self.executor: ToolExecutor | None = None
        self.orchestrator: Orchestrator | None = None
        self.sessions: SessionManager | None = None
        self.session_error: str | None = None
        self.direct_workspace = workspace is not None
        self.interactive_approvals = bool(interactive_approvals)
        self.input_stream = input_stream or sys.stdin
        self.last_result: dict | None = None
        # Launch baseline per persisted session id: session records resume
        # across launches, so "session" (this launch) is the delta from
        # the totals captured when this process first bound the workspace.
        self._launch_baselines: dict[str, UsageTotals] = {}
        self._launch_turns: list[dict] = []
        self.plain = False
        self.no_color = False
        self.quiet = False
        self.verbose = False
        self.renderer: PlainRenderer = create_renderer(input_func=self._readline)
        if workspace is None:
            self._setup_project(self.current_project)
        else:
            self._setup_workspace(workspace)

    def _provider_label(self) -> str:
        return provider_label(get_provider(self.cfg))

    def _has_provider_credentials(self) -> bool:
        if not provider_requires_key(get_provider(self.cfg)):
            return True
        key, _ = get_active_key(self.cfg)
        return bool(key)

    def _setup_project(self, name: str) -> None:
        root = Path(self.cfg["project_dir"]).expanduser() / name
        root.mkdir(parents=True, exist_ok=True)
        self.direct_workspace = False
        self._bind_workspace(root, name)

    def _setup_workspace(self, workspace: str | Path) -> None:
        root = resolve_workspace(str(workspace))
        self.direct_workspace = True
        self._bind_workspace(root, root.name or str(root))

    def _bind_workspace(self, root: Path, label: str) -> None:
        self.executor = ToolExecutor(
            str(root),
            command_timeout=self.cfg.get("command_timeout", 120),
            execution_backend=self.cfg.get("execution_backend", "auto"),
            proot_rootfs=self.cfg.get("proot_rootfs") or None,
            filter_policy=self.cfg.get("git_filter_policy"),
        )
        self.current_project = label
        try:
            self.sessions = SessionManager(
                root,
                provider=get_provider(self.cfg),
                main_model=self.cfg.get("main_model", "unknown"),
                fast_model=self.cfg.get("fast_model", "unknown"),
            )
            self.session_error = None
        except Exception as exc:
            # Persistence is an observability enhancement, never a reason to
            # prevent the coding runtime from starting.
            self.sessions = None
            self.session_error = str(exc)
        session_id = (
            self.sessions.current.session_id if self.sessions and self.sessions.current else None
        )
        if (
            self.sessions
            and self.sessions.current
            and session_id not in getattr(self, "_launch_baselines", {})
        ):
            self.__dict__.setdefault("_launch_baselines", {})[session_id] = UsageTotals.from_record(
                self.sessions.current
            )
        self.executor.configure_approvals(
            session_id=session_id,
            handler=self._approval_prompt,
        )
        self._rebuild_agents()

    def _refresh_git_branch(self) -> None:
        self.display_branch: str | None = None
        if self.executor is None:
            return
        status = self.executor.git_status()
        if status.success:
            self.display_branch = self.executor.current_branch() or None

    def _approval_prompt(self, request: CapabilityRequest) -> ApprovalDecision:
        if not self.interactive_approvals:
            return ApprovalDecision.DENY
        return self.renderer.prompt_approval(request)

    def _readline(self, prompt: str = "") -> str:
        if prompt:
            self.renderer.stream.write(prompt)
            self.renderer.stream.flush()
        raw = self.input_stream.readline()
        if raw == "":
            raise EOFError
        return raw.rstrip("\r\n")

    def configure_presentation(
        self,
        *,
        plain: bool = False,
        no_color: bool = False,
        quiet: bool = False,
        verbose: bool = False,
        json_output: bool = False,
        stdout=None,
        stderr=None,
    ) -> None:
        self.plain = bool(plain)
        self.no_color = bool(no_color)
        self.quiet = bool(quiet)
        self.verbose = bool(verbose)
        self.renderer = create_renderer(
            stream=stdout,
            error_stream=stderr,
            plain=self.plain,
            no_color=self.no_color,
            quiet=self.quiet,
            verbose=self.verbose,
            input_func=self._readline,
            json_output=json_output,
        )
        if self.orchestrator is not None:
            self.orchestrator.on_status = self.renderer.status
            self.orchestrator.on_event = self.renderer.on_event

    def run_once(self, user_message: str) -> dict:
        """Run one task without entering the interactive shell."""
        if not str(user_message).strip():
            return {
                "final_status": "configuration_error",
                "chat_reply": "A non-empty task is required.",
                "changed_files": [],
                "verification_loops": [],
            }
        if not self._has_provider_credentials():
            return {
                "final_status": "configuration_error",
                "chat_reply": f"No {self._provider_label()} API key configured. Run `sable` and use /keys.",
                "changed_files": [],
                "verification_loops": [],
            }
        if self.orchestrator is None:
            self._rebuild_agents()
        if self.orchestrator is None:
            return {
                "final_status": "provider_error",
                "chat_reply": "The configured provider could not be initialized.",
                "changed_files": [],
                "verification_loops": [],
            }
        self.renderer.begin_task()
        result = self.orchestrator.handle(
            user_message,
            mode=self.mode,
            verify_enabled=self.verify_enabled,
            run_command=self.run_command,
            verification_scope=self.verification_scope,
            on_delta=self.renderer.stream_delta
            if self.cfg.get("streaming", True) and not self.quiet
            else None,
        )
        self.last_result = result
        getattr(self, "_launch_turns", []).extend(result.get("usage_turns", []))
        return result

    def _rebuild_agents(self) -> None:
        if self.executor is None or not self._has_provider_credentials():
            self.orchestrator = None
            return
        client = GroqClient(self.cfg, self.cfg["main_model"], self.cfg.get("temperature", 0.2))
        fast_client = GroqClient(self.cfg, self.cfg["fast_model"], self.cfg.get("temperature", 0.2))
        # Resolve the active renderer at notification time: one-shot CLI presentation
        # is configured after startup, and JSON/quiet modes must remain clean.
        for model_client in (client, fast_client):
            if isinstance(model_client, GroqClient):
                model_client.on_rate_limit_wait = lambda message: self.renderer.status(message)
        router = ModelRouter(client, fast_client, reasoning_effort=get_reasoning_effort(self.cfg))
        agent = MainAgent(
            client,
            self.executor,
            max_steps=self.cfg.get("max_agent_steps", 12),
            max_tool_calls=self.cfg.get("max_tool_calls", 24),
            router=router,
        )
        verifier = Verifier(self.executor, default_scope=self.verification_scope)
        self.orchestrator = Orchestrator(
            agent,
            verifier,
            self.executor,
            max_fix_loops=self.cfg.get("max_fix_loops", 2),
            auto_commit=self.cfg.get("git_auto_commit", True),
            auto_push=self.cfg.get("git_auto_push", False),
            verification_scope=self.verification_scope,
            session_manager=self.sessions,
            on_status=self.renderer.status,
            on_event=self.renderer.on_event,
        )

    def _ensure_key(self) -> bool:
        if self._has_provider_credentials():
            return True
        self.renderer.message(f"\nNo {self._provider_label()} API key configured yet.")
        self._cmd_keys("")
        if self._has_provider_credentials():
            self._rebuild_agents()
            return True
        return False

    def _status_bar(self) -> str:
        self.cfg = load_config()
        key, idx = get_active_key(self.cfg)
        provider = get_provider(self.cfg)
        if not provider_requires_key(provider):
            provider_status = f"{self._provider_label()} (local)"
        elif provider != "groq":
            dot = f"{ACCENT}{B}●{R}" if key else f"{DIM}○{R}"
            provider_status = f"{self._provider_label()} {dot}"
        else:
            tokens = self.cfg.get("token_usage", {}).get(str(idx), 0)
            slots = []
            for i in (1, 2, 3):
                present = bool(self.cfg.get(f"groq_key_{i}"))
                if i == idx and present:
                    slots.append(f"{ACCENT}{B}●{R}")
                elif present:
                    slots.append(f"{DIM}●{R}")
                else:
                    slots.append(f"{DIM}○{R}")
            provider_status = f"Groq Key {idx} {' '.join(slots)} {DIM}│{R} Tokens {tokens:,}"
        cwd = self.executor.current_dir if self.executor else "?"
        home = os.path.expanduser("~")
        if cwd.startswith(home):
            cwd = "~" + cwd[len(home) :]
        mode_color = {"plan": CYN, "build": GRN, "yolo": RED}[self.mode]
        undo = ""
        if self.executor and self.executor.transactions.last is not None:
            undo = f" {DIM}│{R} {YLW}↶ undo{R}"
        return (
            f"  {DIM}┤{R} {mode_color}{B}{self.mode}{R} {DIM}│{R} "
            f"{provider_status} {DIM}│{R} {BLU}{cwd}{R}{undo} {DIM}├{R}"
        )

    def _prompt_location(self) -> str:
        if self.executor is None:
            return "?"
        try:
            rel = self.executor.workspace.relative(self.executor.workspace.cwd)
        except (OSError, ValueError):
            return "?"
        return "~" if rel == "." else f"~/{rel}"

    def _cmd_status(self, arg: str = "") -> None:
        if arg.strip():
            self.renderer.message("Usage: /status")
            return
        backend = self.executor.execution_backend_status() if self.executor else {}
        git = self.executor.git_status() if self.executor else None
        if git and git.success:
            branch = self.executor.current_branch() or "(detached HEAD)"
        else:
            branch = "not a Git workspace"
        self.display_branch = branch if git and git.success else None
        transaction = (
            self.executor.transactions.current or self.executor.transactions.last
            if self.executor
            else None
        )
        session_id = (
            self.sessions.current.session_id
            if self.sessions and self.sessions.current
            else "unavailable"
        )
        self.renderer.render_fields(
            "Sable status",
            [
                ("Workspace", self.executor.current_dir if self.executor else "unavailable"),
                ("Git branch", branch),
                ("Provider", self._provider_label()),
                ("Main model", self.cfg.get("main_model", "unknown")),
                ("Fast model", self.cfg.get("fast_model", "unknown")),
                ("Mode", self.mode),
                ("Verification", self.verification_scope if self.verify_enabled else "off"),
                (
                    "Backend",
                    f"{backend.get('name', 'unknown')} | {'available' if backend.get('available') else 'unavailable'}",
                ),
                ("Session", session_id),
                ("Transaction", transaction.transaction_id if transaction else "none"),
            ],
        )

    def _cmd_diff(self, arg: str = "") -> None:
        if self.executor is None:
            self.renderer.message("Diff unavailable: no active workspace.")
            return
        result = self.executor.git_diff(arg.strip())
        if result.success:
            self.renderer.message(result.output or "No Git changes.")
            return
        # Non-Git workspace (or Git unavailable): fall back to Sable's own
        # transaction snapshots instead of leaking a raw git fatal.
        import difflib
        from pathlib import Path as _Path

        transaction = self.executor.transactions.current or self.executor.transactions.last
        wanted = arg.strip()
        lines = ["Not a Git workspace — showing Sable session changes instead."]
        shown = 0
        if transaction is not None:
            for snapshot in transaction.snapshots:
                rel = snapshot.relative_path
                if wanted and rel != wanted:
                    continue
                before = ""
                if snapshot.existed and snapshot.backup_name:
                    backup = _Path(transaction.storage_dir) / snapshot.backup_name
                    try:
                        before = backup.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        before = ""
                target = _Path(self.executor.project_dir) / rel
                try:
                    after = target.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    after = ""
                if before == after:
                    continue
                shown += 1
                lines.extend(
                    difflib.unified_diff(
                        before.splitlines(),
                        after.splitlines(),
                        fromfile=f"a/{rel}",
                        tofile=f"b/{rel}",
                        lineterm="",
                    )
                )
        if not shown:
            changed = []
            if isinstance(getattr(self, "last_result", None), dict):
                changed = list(self.last_result.get("changed_files", []) or [])
            if changed:
                lines.append("Changed in the last task: " + ", ".join(changed))
            else:
                lines.append("No Sable session changes recorded yet.")
        self.renderer.message("\n".join(lines[:400]))

    def _cmd_usage(self, arg: str = "") -> None:
        if arg.strip():
            self.renderer.message("Usage: /usage")
            return
        if self.sessions is None or self.sessions.current is None:
            self.renderer.message(
                "Token usage is unavailable because session persistence is unavailable."
            )
            return
        fast_calls = sum(
            1
            for turn in getattr(self, "_launch_turns", [])
            if str(turn.get("purpose", "")).upper() == "FAST_CONTEXT_SUMMARY"
        )
        main_calls = max(0, len(getattr(self, "_launch_turns", [])) - fast_calls)
        last_turns = (
            list(getattr(self, "last_result", {}).get("usage_turns", []))
            if isinstance(getattr(self, "last_result", None), dict)
            else []
        )
        self.cfg = load_config()
        self.renderer.message(
            render_usage_report(
                task_turns=last_turns,
                session=self.session_usage(),
                all_time=self.all_time_usage(),
                pricing=parse_pricing(self.cfg),
                main_calls=main_calls,
                fast_calls=fast_calls,
            )
        )

    def _cmd_doctor(self, arg: str = "") -> None:
        if arg.strip():
            self.renderer.message("Usage: /doctor")
            return
        if self.executor is None:
            self.renderer.message("Sable doctor: no active workspace.")
            return
        self.renderer.message(
            render_doctor_text(diagnose(self.executor.project_dir, config=self.cfg))
        )

    def _dispatch_command(self, raw: str) -> bool:
        """Dispatch one slash command. Return False when the shell should exit."""
        parts = raw[1:].split(None, 1)
        cmd = parts[0].lower() if parts else ""
        arg = parts[1] if len(parts) > 1 else ""
        if cmd in {"exit", "quit", "q"}:
            return False
        if cmd == "help":
            self.renderer.message(render_help(arg))
        elif cmd == "status":
            self._cmd_status(arg)
        elif cmd == "details":
            self._cmd_details(arg)
        elif cmd == "diff":
            self._cmd_diff(arg)
        elif cmd in {"usage", "cost"}:
            self._cmd_usage(arg)
        elif cmd == "doctor":
            self._cmd_doctor(arg)
        elif cmd == "keys":
            self._cmd_keys(arg)
        elif cmd == "models":
            self._cmd_models()
        elif cmd == "model":
            self._cmd_model(arg)
        elif cmd == "provider":
            self._cmd_provider(arg)
        elif cmd == "config":
            self._cmd_config()
        elif cmd == "mode":
            self._cmd_mode(arg)
        elif cmd in {"verify", "debug"}:
            self._cmd_verify(arg)
        elif cmd == "run":
            self.run_command = arg.strip() or None
            self.renderer.message(f"Run override: {self.run_command or '(auto-detect)'}")
        elif cmd == "project":
            self._cmd_project(arg)
        elif cmd == "projects":
            self._cmd_projects()
        elif cmd == "git":
            self._cmd_git(arg)
            git_subcommand = arg.strip().split(None, 1)[0].lower() if arg.strip() else "status"
            if git_subcommand in {"init", "branch"}:
                self._refresh_git_branch()
        elif cmd == "undo":
            self._cmd_undo(arg)
        elif cmd in {"txn", "transaction"}:
            self._cmd_transaction(arg)
        elif cmd in {"session", "sessions"}:
            self._cmd_session(arg)
        elif cmd in {"trace", "traces"}:
            self._cmd_trace(arg)
        elif cmd in {"sandbox", "execution"}:
            self._cmd_sandbox(arg)
        elif cmd == "clear":
            if self.orchestrator:
                self.orchestrator.main.reset_history()
            self.renderer.message("Conversation history cleared.")
        elif cmd == "history":
            history = self.orchestrator.main.history if self.orchestrator else []
            for item in history[-10:]:
                self.renderer.message(f"{item['role']}: {item['content'][:120]}")
        elif not self._handle_file_command(cmd, arg):
            self.renderer.message(f"Unknown command /{cmd}. Type /help.")
        return True

    def _print_result(self, result: dict) -> None:
        self.last_result = result
        getattr(self, "_launch_turns", []).extend(result.get("usage_turns", []))
        self.renderer.render_result(
            result,
            verification_enabled=self.verify_enabled,
            mode=self.mode,
            model=self.cfg.get("main_model"),
        )

    def session_usage(self) -> UsageTotals:
        """True this-launch totals (delta from the launch baseline)."""
        current = self.sessions.current if self.sessions else None
        if current is None:
            totals = UsageTotals()
            for turn in getattr(self, "_launch_turns", []):
                totals.add(
                    turn.get("usage"),
                    provider=turn.get("provider", ""),
                    model=turn.get("model", ""),
                )
            return totals
        baseline = getattr(self, "_launch_baselines", {}).get(current.session_id, UsageTotals())
        totals = UsageTotals.from_record(current).delta_since(baseline)
        # Per-model split comes from this launch's turns (the persisted
        # record carries no model split).
        for turn in getattr(self, "_launch_turns", []):
            totals.add({}, provider=turn.get("provider", ""), model=turn.get("model", ""), calls=0)
            bucket = totals.by_model[f"{turn.get('provider', '')}/{turn.get('model', '')}"]
            usage = turn.get("usage") if isinstance(turn.get("usage"), dict) else {}
            for name in (
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
            ):
                setattr(bucket, name, getattr(bucket, name) + max(0, int(usage.get(name) or 0)))
            bucket.calls += 1
        return totals

    def all_time_usage(self) -> UsageTotals:
        if self.sessions is None:
            return UsageTotals()
        path = self.sessions.usage_log_path
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        cached = getattr(self, "_all_time_cache", None)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        totals = aggregate_usage_log(path)
        self._all_time_cache = (stamp, totals)
        return totals

    def _cmd_details(self, arg: str = "") -> None:
        if arg.strip():
            self.renderer.message("Usage: /details")
            return
        result = getattr(self, "last_result", None)
        if not result:
            self.renderer.message("No task result yet — run something first, then /details.")
            return
        renderer = self.renderer
        was_verbose, was_quiet = renderer.verbose, renderer.quiet
        renderer.verbose, renderer.quiet = True, False
        try:
            renderer.render_result(
                result,
                verification_enabled=self.verify_enabled,
                mode=self.mode,
                model=self.cfg.get("main_model"),
            )
        finally:
            renderer.verbose, renderer.quiet = was_verbose, was_quiet

    def run(self) -> None:
        # Resolve Git display state once per shell start, then update it only
        # after commands that can change the branch.
        self._refresh_git_branch()
        backend = self.executor.execution_backend_status() if self.executor else {}
        self.renderer.render_startup(
            {
                "workspace": self.executor.current_dir if self.executor else self.current_project,
                "provider": self._provider_label(),
                "model": self.cfg.get("main_model", "unknown"),
                "backend": backend.get("name", "unknown"),
                "mode": self.mode,
                "verification": self.verification_scope if self.verify_enabled else "off",
            }
        )
        if LEGACY_GIT_CREDS_FILE.exists():
            self.renderer.status(
                "Legacy ~/.sable/git_creds.json exists. Sable v2 ignores it; "
                "remove it after confirming your normal Git auth works."
            )

        while True:
            try:
                location = self._prompt_location()
                branch = getattr(self, "display_branch", None)
                model = self.cfg.get("main_model", "unknown")
                if self.renderer.color_enabled:
                    mode_color = {"plan": CYN, "build": BLU, "yolo": RED}[self.mode]
                    branch_text = f" {DIM}· {branch}{R}" if branch else ""
                    prompt = (
                        f"\n{ACCENT}▎{R} {mode_color}{B}{self.mode.title()}{R} "
                        f"{DIM}·{R} {self.current_project} {BLU}{location}{R}{branch_text} "
                        f"{DIM}· {model}{R}\n{ACCENT}▎{R} "
                    )
                else:
                    branch_text = f" · {branch}" if branch else ""
                    prompt = (
                        f"\n{self.mode.title()} · {self.current_project} {location}"
                        f"{branch_text} · {model}\n> "
                    )
                self.renderer.stream.write(prompt)
                self.renderer.stream.flush()
                user_input = self._readline().strip()
            except (EOFError, KeyboardInterrupt):
                self.renderer.message("Bye!")
                return
            if not user_input:
                continue

            if user_input.startswith("/"):
                try:
                    keep_going = self._dispatch_command(user_input)
                except KeyboardInterrupt:
                    self.renderer.message("Cancelled.")
                    continue
                if not keep_going:
                    self.renderer.message("Bye!")
                    return
                continue

            if not self._ensure_key():
                self.renderer.message(f"Cannot proceed without a {self._provider_label()} API key.")
                continue
            if self.orchestrator is None:
                self._rebuild_agents()
            assert self.orchestrator is not None
            try:
                self.renderer.begin_task()
                result = self.orchestrator.handle(
                    user_input,
                    mode=self.mode,
                    verify_enabled=self.verify_enabled,
                    run_command=self.run_command,
                    verification_scope=self.verification_scope,
                    on_delta=self.renderer.stream_delta
                    if self.cfg.get("streaming", True) and not self.quiet
                    else None,
                )
                self._print_result(result)
            except KeyboardInterrupt:
                self.renderer.end_task()
                self.renderer.message("Cancelling… task cancelled. Session is still alive.")
                continue
            except Exception as exc:
                self.renderer.end_task()
                self.renderer.message(f"Error: {exc}")


def main() -> None:
    # Retained for callers importing sable.cli:main directly. The installed
    # console entry point uses sable.cli_app:main for standard argument parsing.
    try:
        CLI().run()
    except KeyboardInterrupt:
        print("Bye!")
