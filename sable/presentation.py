"""Terminal presentation for structured Sable runtime truth.

Renderers in this module format existing events and result dictionaries. They
must not infer success, grant capabilities, or alter runtime state.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import textwrap
from typing import Any, Callable, TextIO

from .capabilities import ApprovalDecision, CapabilityRequest
from .config import redact_secrets
from .runtime import RuntimeEvent, RuntimeEventType, verification_depth
from .text import plural

ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "cyan": "\033[36m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "red": "\033[31m",
    "blue": "\033[34m",
    "magenta": "\033[35m",
    "amber": "\033[38;5;214m",
    "bright_cyan": "\033[96m",
    "bright_green": "\033[92m",
    "bright_yellow": "\033[93m",
    "bright_red": "\033[91m",
    "bright_blue": "\033[94m",
    "bright_magenta": "\033[95m",
}

MODE_STYLES = {"build": "bright_blue", "plan": "bright_cyan", "yolo": "bright_red"}
MODE_LABELS = {"build": "Build", "plan": "Plan", "yolo": "Yolo"}

ANSI_PATTERN = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def _value(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _enum_text(value: Any) -> str:
    return str(getattr(value, "value", value))


def _safe(value: Any, limit: int = 500) -> str:
    return redact_secrets("" if value is None else str(value))[:limit]


class PlainRenderer:
    """Stable, bounded, non-ANSI terminal output."""

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        error_stream: TextIO | None = None,
        width: int | None = None,
        quiet: bool = False,
        verbose: bool = False,
        input_func: Callable[[str], str] | None = None,
    ):
        self.stream = stream or sys.stdout
        self.error_stream = error_stream or sys.stderr
        self.width = max(28, int(width or shutil.get_terminal_size((88, 24)).columns))
        self.quiet = bool(quiet)
        self.verbose = bool(verbose)
        self.input_func = input_func or input
        self._last_phase: str | None = None
        self._in_task = False
        self._activity_header_shown = False
        self._streamed_text = ""
        self._stream_started = False
        self._stream_inline = False

    @property
    def color_enabled(self) -> bool:
        return False

    @property
    def unicode_enabled(self) -> bool:
        encoding = str(getattr(self.stream, "encoding", "") or "").lower()
        return "utf" in encoding

    def _write(self, text: str = "", *, error: bool = False) -> None:
        print(
            ANSI_PATTERN.sub("", redact_secrets(text)),
            file=self.error_stream if error else self.stream,
        )

    def _styled(self, text: str, _style: str) -> str:
        return text

    def _mode_label(self, mode: Any) -> str:
        key = str(mode or "").strip().lower()
        label = MODE_LABELS.get(key, str(mode or "").strip().title())
        if not label:
            return ""
        return self._styled(label, f"bold {MODE_STYLES.get(key, 'amber')}")

    def _wrap(
        self,
        text: Any,
        *,
        indent: str = "  ",
        subsequent: str | None = None,
        width_cap: int | None = None,
        limit: int = 4000,
    ) -> list[str]:
        clean = _safe(text, limit).replace("\t", "  ")
        width = min(self.width, width_cap) if width_cap else self.width
        available = max(12, width - len(indent))
        lines: list[str] = []
        for source in clean.splitlines() or [""]:
            wrapped = textwrap.wrap(
                source,
                width=available,
                break_long_words=True,
                break_on_hyphens=False,
                replace_whitespace=False,
            ) or [""]
            for index, part in enumerate(wrapped):
                lines.append((indent if index == 0 else (subsequent or indent)) + part)
        return lines

    def _section(self, title: str) -> None:
        self._write()
        self._write(self._styled(title, "bold"))

    # -- Sectioned task output -------------------------------------------
    # Three zones per task: activity (dim internal progress), reply (the
    # focus), report (dim runtime truth + meta). Activity is live on the
    # error stream; reply and report land on stdout in render_result.

    def begin_task(self) -> None:
        """Mark the start of a task so activity gets its own zone header."""
        self._in_task = True
        self._activity_header_shown = False
        self._last_phase = None
        self._streamed_text = ""
        self._stream_started = False
        self._stream_inline = False

    def stream_delta(self, event) -> None:
        """Render one streamed text delta live (classic terminal)."""
        if self.quiet:
            return
        text = redact_secrets(str(getattr(event, "text", "") or ""))
        if not text:
            return
        # Classic streaming writes inline without a trailing newline, so
        # render_result needs an extra separator write to end the line.
        # The TUI sink stores whole entries and needs only one blank.
        self._stream_inline = True
        if not self._stream_started:
            self._stream_started = True
            bar = self._styled("▎", "amber") if self.color_enabled else "|"
            self.stream.write(f"\n{bar} ")
        self._streamed_text += text
        self.stream.write(text.replace("\n", "\n  "))
        self.stream.flush()

    def end_task(self) -> None:
        self._in_task = False
        self._activity_header_shown = False
        self._last_phase = None

    def _zone_header(self, name: str) -> str:
        marker = "·" if self.color_enabled else "-"
        return self._styled(f"{marker} {name}", "dim")

    def _activity_write(self, text: str) -> None:
        if not self._activity_header_shown:
            self._activity_header_shown = True
            self._write(self._zone_header("activity"), error=True)
        self._write(text, error=True)

    @staticmethod
    def _split_runtime_reply(reply: Any) -> tuple[str, list[str]]:
        """Split the runtime-owned [RUNTIME] suffix out of chat_reply.

        The orchestrator appends "\\n\\n[RUNTIME] ..." outcome lines to the
        model's reply; for display they belong to the report zone, not the
        reply. Stored reply/history semantics are untouched.
        """
        text = "" if reply is None else str(reply)
        marker = "\n\n[RUNTIME]"
        if text.startswith("[RUNTIME]"):
            head, tail = "", text
        elif marker in text:
            head, tail = text.split(marker, 1)
            tail = "[RUNTIME]" + tail
        else:
            return text.strip(), []
        lines: list[str] = []
        for paragraph in tail.split("\n\n"):
            cleaned = paragraph.strip()
            if cleaned.startswith("[RUNTIME]"):
                cleaned = cleaned[len("[RUNTIME]") :].strip()
            if cleaned:
                lines.append(cleaned)
        return head.strip(), lines

    def _render_reply(self, reply: str) -> None:
        """The focus zone: amber bar, full brightness, readable width."""
        bar = self._styled("▎", "amber") if self.color_enabled else "|"
        # 98 + the 2-char bar prefix keeps prose lines within ~100 cols.
        for line in self._wrap(reply, indent="", width_cap=98, limit=20000):
            self._write(f"{bar} {line}" if line else bar)

    def render_startup(self, info: dict[str, Any]) -> None:
        if self.quiet:
            return
        self._write(self._styled("SABLE", "bold amber"))
        if info.get("workspace") not in (None, ""):
            self._write(f"  {_safe(info['workspace'], 300)}")
        provider_model = " · ".join(
            _safe(info[key], 300) for key in ("provider", "model") if info.get(key)
        )
        if provider_model:
            self._write(f"  {provider_model}")
        mode_bits = []
        if info.get("mode"):
            mode_bits.append(self._mode_label(info["mode"]))
        if info.get("verification"):
            mode_bits.append(f"verification {_safe(info['verification'], 60)}")
        if info.get("backend"):
            mode_bits.append(_safe(info["backend"], 60))
        if mode_bits:
            self._write("  " + " · ".join(mode_bits))
        self._write(
            self._styled("  /help commands · /mode plan|build · /details last report", "dim")
        )

    def status(self, message: str) -> None:
        if self.quiet:
            return
        text = _safe(message, 300).strip()
        if text.lower().startswith("[status]"):
            text = text[len("[status]") :].strip()
        if self._in_task:
            self._activity_write(self._styled(f"  {text}", "dim"))
        else:
            # Outside a task (e.g. startup warnings) there is no activity
            # zone; keep it a plain dim notice.
            self._write(self._styled(text, "dim"), error=True)

    def message(self, message: str = "", *, error: bool = False) -> None:
        if not self.quiet:
            self._write(_safe(message, 12000), error=error)

    def render_fields(self, title: str, rows: list[tuple[str, Any]]) -> None:
        if self.quiet:
            return
        self._write(self._styled(title, "bold"))
        for label, value in rows:
            self._write(f"{label:<15}{_safe(value, 1000)}")

    def on_event(self, event: RuntimeEvent) -> None:
        """Render a compact live update from one already-recorded runtime event.

        Live events are the activity zone: dim, indented, under one header
        per task. Events only fire during a task, so the header is safe to
        emit lazily here even if begin_task was not called.
        """
        if self.quiet:
            return
        event_type = event.event_type
        meta = event.metadata
        if event_type == RuntimeEventType.PHASE_CHANGED:
            phase = _safe(meta.get("to", event.phase.value), 20).lower()
            if phase != self._last_phase:
                self._last_phase = phase
                # The report zone header already labels this phase. A
                # phase line here lands after the streamed reply (the
                # transition fires once the reply is complete), reading
                # as a bare duplicate "report" above "· report".
                if phase != "report":
                    self._activity_write(self._styled(f"  {phase}", "dim"))
        elif event_type == RuntimeEventType.CONTEXT_SELECTED:
            selected = int(meta.get("files_selected", 0) or 0)
            considered = int(meta.get("files_considered", 0) or 0)
            names = [
                _safe(_value(item, "path", ""), 120)
                for item in list(meta.get("items", []))
                if _value(item, "path", "")
            ]
            line = f"  context {selected}/{considered} " + ("file" if considered == 1 else "files")
            if names:
                shown = names[:6]
                line += ": " + ", ".join(shown)
                if len(names) > len(shown):
                    line += f" +{len(names) - len(shown)} more"
            if meta.get("coverage_partial"):
                line += " · partial coverage"
            self._activity_write(self._styled(line, "dim"))
            if self.verbose:
                for item in list(meta.get("items", []))[:30]:
                    path = _safe(_value(item, "path", "unknown"), 300)
                    reasons = ", ".join(
                        _safe(reason, 120) for reason in list(_value(item, "reasons", []))[:3]
                    )
                    self._activity_write(f"    {path}" + (f" - {reasons}" if reasons else ""))
        elif event_type == RuntimeEventType.TOOL_RESULT:
            ok = bool(meta.get("success"))
            tool = _safe(meta.get("tool", "tool"), 80)
            target = _safe(meta.get("target", ""), 160)
            if target:
                tool = f"{tool} {target}"
            changed = list(meta.get("changed_files", []))
            suffix = f" · {plural(len(changed), 'file')} changed" if changed else ""
            excerpt = str(meta.get("error_excerpt") or "")
            if ok:
                line = f"{self._styled('✓', 'bright_green')} {tool}{suffix}"
            elif "deferred" in excerpt.lower():
                line = f"{self._styled('◌', 'amber')} {tool} deferred{suffix}"
            else:
                line = f"{self._styled('✗', 'bright_red')} {tool}{suffix}"
            self._activity_write(f"  {line}")
            if not ok and excerpt and "deferred" not in excerpt.lower():
                for line in self._wrap(excerpt, indent="    ")[:3]:
                    self._activity_write(line)
        elif event_type in {
            RuntimeEventType.VERIFICATION_CHECK_PASSED,
            RuntimeEventType.VERIFICATION_CHECK_FAILED,
            RuntimeEventType.VERIFICATION_CHECK_SKIPPED,
        }:
            status = _safe(meta.get("status", "UNKNOWN"), 40).upper()
            name = _safe(meta.get("name", "check"), 160)
            if status.startswith("PASS"):
                symbol = self._styled("✓", "bright_green")
            elif status.startswith("SKIP"):
                symbol = self._styled("–", "dim")
            else:
                symbol = self._styled("✗", "bright_red")
            self._activity_write(f"  {symbol} verify {status} {name}")
        elif event_type == RuntimeEventType.REPAIR_STARTED:
            attempt = int(meta.get("loop", 0) or 0)
            self._activity_write(f"  {self._styled('↻', 'amber')} repair attempt {attempt}")
        elif event_type == RuntimeEventType.ROLLBACK:
            if meta.get("success"):
                line = f"{self._styled('✓', 'bright_green')} rollback completed"
            else:
                line = f"{self._styled('✗', 'bright_red')} rollback conflict"
            self._activity_write(f"  {line}")

    def prompt_approval(self, request: CapabilityRequest) -> ApprovalDecision:
        """Collect an explicit decision. Blank, EOF, and Ctrl+C always deny."""
        self._write()
        self._write("Elevated capability requested")
        rows = (
            ("Capability", _enum_text(request.capability)),
            ("Action", request.action),
            ("Source", _enum_text(request.source)),
            ("Risk", str(request.risk).upper()),
            ("Tool", request.tool),
        )
        for label, value in rows:
            self._write(f"{label:<13}{_safe(value, 500)}")
        if request.reason:
            self._write("Reason")
            for line in self._wrap(request.reason):
                self._write(line)
        self._write("[A] Allow once  [S] Allow exact action for session  [D] Deny")
        while True:
            try:
                choice = self._read_decision().strip().lower()
            except (EOFError, KeyboardInterrupt):
                self._write("Denied.")
                return ApprovalDecision.DENY
            if choice in {"a", "allow", "once"}:
                return ApprovalDecision.ALLOW_ONCE
            if choice in {"s", "session"}:
                return ApprovalDecision.ALLOW_SESSION
            if choice in {"", "d", "deny", "no", "n"}:
                return ApprovalDecision.DENY
            self._write("Choose A, S, or D. The request remains denied by default.")

    def _read_decision(self) -> str:
        return self.input_func("Decision [D]: ")

    def _git_tool_line(self, tools: list[Any], name: str) -> str | None:
        """Last outcome of a model git tool call, or None if never called.

        An attempted-and-failed call renders as ``failed — <first line of
        the tool error>`` so the Git section never reads "not attempted"
        for a push the model actually tried.
        """
        for item in reversed(list(tools or [])):
            if _value(item, "tool", "") != name:
                continue
            if _value(item, "success", False):
                output = str(_value(item, "output", "") or "")
                first = output.splitlines()[0] if output.strip() else ""
                return first or "succeeded"
            error = str(_value(item, "error", "") or "")
            first = error.splitlines()[0] if error.strip() else ""
            return f"failed — {first}" if first else "failed"
        return None

    def _render_tool_results(self, tools: list[Any]) -> None:
        if not tools:
            return
        self._section("Tools")
        for item in tools:
            ok = bool(_value(item, "success", False))
            tool = _safe(_value(item, "tool", "tool"), 80)
            target = _safe(_value(item, "target", ""), 160)
            if target:
                tool = f"{tool} {target}"
            duration = int(_value(item, "duration_ms", 0) or 0)
            changed = list(_value(item, "changed_files", []) or [])
            label = (
                "OK" if ok else ("DENIED" if _value(item, "approval_required", False) else "FAIL")
            )
            detail = _value(item, "output" if ok else "error", "")
            suffix = f" · {duration}ms" if duration else ""
            if changed:
                suffix += f" · {plural(len(changed), 'file')}"
            self._write(f"  [{label}] {tool}{suffix}")
            if (self.verbose or not ok) and detail:
                for line in self._wrap(str(detail).splitlines()[0], indent="    ")[:3]:
                    self._write(line)

    def _render_verification(self, loops: list[Any]) -> None:
        if not loops:
            return
        self._section("Verification")
        for index, verification in enumerate(loops, 1):
            overall = _safe(
                _value(
                    verification, "overall_status", _value(verification, "status", "INCOMPLETE")
                ),
                60,
            ).upper()
            scope = _safe(_value(verification, "scope", ""), 30).upper()
            stage = _safe(_value(verification, "stage", f"run-{index}"), 40)
            duration = int(_value(verification, "duration_ms", 0) or 0)
            context = " · ".join(
                part for part in (scope, stage, f"{duration}ms" if duration else "") if part
            )
            self._write(f"  {overall}" + (f" · {context}" if context else ""))
            summary = _value(verification, "summary", "")
            if summary:
                for line in self._wrap(summary, indent="    ")[:4]:
                    self._write(line)
            for check in list(_value(verification, "checks", []) or []):
                check_meta = _value(check, "check", {})
                result = _value(check, "result", {})
                status = _enum_text(_value(check, "status", "UNKNOWN")).upper()
                name = _safe(_value(check_meta, "name", _value(check, "name", "check")), 160)
                classification = _enum_text(_value(check, "classification", ""))
                check_duration = int(_value(result, "duration_ms", 0) or 0)
                suffix = f" · {check_duration}ms" if check_duration else ""
                if classification and classification not in {"NONE", "None"}:
                    suffix += f" · {classification}"
                self._write(f"    [{status}] {name}{suffix}")
                diagnostic = _value(check, "diagnostic", "") or _value(result, "error", "")
                if diagnostic and status != "PASS":
                    for line in self._wrap(str(diagnostic).splitlines()[0], indent="      ")[:2]:
                        self._write(line)
            for warning in list(_value(verification, "integrity_warnings", []) or [])[:10]:
                self._write(f"    [WARNING] {_safe(warning, 300)}")

    def _status_label(self, result: dict[str, Any], runtime: dict[str, Any]) -> str:
        status = _safe(result.get("final_status", "unknown"), 80).lower()
        depth = ""
        task_verification = runtime.get("verification", {})
        if isinstance(task_verification, dict):
            depth = str(task_verification.get("depth") or "")
        if not depth:
            loops = result.get("verification_loops", [])
            if isinstance(loops, list) and loops and isinstance(loops[-1], dict):
                depth = verification_depth(loops[-1])
        pass_label = (
            "COMPLETED · SYNTAX ONLY" if depth.upper() == "SYNTAX_ONLY" else "COMPLETED · VERIFIED"
        )
        labels = {
            "pass": pass_label,
            "built": "COMPLETED · UNVERIFIED",
            "plan": "COMPLETED · PLAN ONLY",
            "verification_failed": "FAILED · VERIFICATION FAIL",
            "verification_incomplete": "BLOCKED · VERIFICATION INCOMPLETE",
            "verification_blocked": "BLOCKED · VERIFICATION BLOCKED",
            "verification_integrity_blocked": "BLOCKED · VERIFICATION INTEGRITY",
            "repair_no_progress": "FAILED · REPAIR NO PROGRESS",
            "blocked": "BLOCKED",
            "aborted": "ABORTED",
            "cancelled": "CANCELLED",
            "configuration_error": "CONFIGURATION ERROR",
            "provider_error": "PROVIDER ERROR",
        }
        return labels.get(status, status.upper())

    @staticmethod
    def _status_style(label: str) -> str:
        """Color semantics for a status label.

        Completed work must never look like failure: verified is green,
        unverified/syntax-only/plan-only is amber, and red is reserved
        for genuine failure, blocked, aborted, or cancelled outcomes.
        """
        text = str(label or "").upper()
        if text.startswith("COMPLETED"):
            return "bold bright_green" if text.endswith("· VERIFIED") else "bold amber"
        if text.startswith(("FAILED", "BLOCKED", "CANCELLED", "ABORTED")) or "ERROR" in text:
            return "bold bright_red"
        return "bold"

    def render_result(
        self,
        result: dict[str, Any],
        *,
        verification_enabled: bool = True,
        mode: str | None = None,
        model: str | None = None,
    ) -> None:
        """Sectioned output by default; full report when verbose.

        Zones: activity (already streamed live), reply (focus), report
        (runtime outcome, changed/verification/git truth, meta footer).
        """
        status = _safe(result.get("final_status", "unknown"), 80).lower()
        if self.quiet:
            self.end_task()
            self._write(status.upper())
            return
        if self.verbose:
            self.end_task()
            self._render_result_verbose(result, verification_enabled=verification_enabled)
            return
        self.end_task()
        runtime = (
            result.get("runtime_task", {})
            if isinstance(result.get("runtime_task", {}), dict)
            else {}
        )
        label = self._status_label(result, runtime)
        reply, runtime_lines = self._split_runtime_reply(result.get("chat_reply", ""))
        streamed = getattr(self, "_streamed_text", "").strip()
        already_shown = bool(
            streamed
            and reply
            and (reply.strip() == streamed or streamed in reply or reply.strip() in streamed)
        )
        # Reply zone, separated from the activity above it. A streamed
        # reply is already on screen: the TUI sink needs no separator
        # here (the blank before the report header is the one visible
        # gap), while classic inline streaming still needs this write
        # to terminate the streamed line.
        if not already_shown or getattr(self, "_stream_inline", False):
            self._write()
        prominent = status not in {"pass", "built", "plan"}
        if prominent:
            self._write(self._styled(label, self._status_style(label)))
            if reply:
                self._write()
        if reply and not already_shown:
            self._render_reply(reply)
        elif not reply and not prominent:
            self._write(self._styled(label, "bold"))

        self._streamed_text = ""
        self._stream_started = False
        self._stream_inline = False
        # Report zone: runtime truth and meta, grouped and dimmed except
        # where failure must stay loud.
        self._write()
        self._write(self._zone_header("report"))
        for runtime_line in runtime_lines:
            for wrapped in self._wrap(runtime_line, indent="  ", subsequent="    "):
                self._write(self._styled(wrapped, "dim"))

        changed = list(result.get("changed_files", []) or [])
        rollback = result.get("rollback", {}) if isinstance(result.get("rollback"), dict) else {}
        rolled_back = bool(rollback.get("success"))
        if changed:
            heading = "Changed (rolled back): " if rolled_back else "Changed: "
            for line in self._wrap(heading + ", ".join(str(c) for c in changed[:100])):
                self._write(line)
        if rollback and not rolled_back:
            self._write(f"  {self._styled('✗', 'bright_red')} Rollback CONFLICT OR FAILURE")
        for path in list(result.get("transaction_conflicts", []) or [])[:30]:
            self._write(f"  [CONFLICT]  {_safe(path, 300)}")
        if result.get("undo_available") and changed and not rolled_back:
            self._write(self._styled("  ↶ /undo to roll back", "dim"))

        coverage = result.get("coverage")
        if isinstance(coverage, dict) and coverage.get("total_files"):
            total = int(coverage["total_files"])
            seeded = int(coverage.get("seeded_count", 0) or 0)
            read = int(coverage.get("read_count", 0) or 0)
            covered = int(coverage.get("covered_count", 0) or 0)
            if coverage.get("intent") in {"broad", "enumeration"} or read:
                line = (
                    f"  Coverage: seeded {seeded}/{total} · read {read}/{total}"
                    f" · covered {covered}/{total} " + ("file" if total == 1 else "files")
                )
                if coverage.get("partial"):
                    line += " · PARTIAL"
                self._write(self._styled(line, "dim"))
                if coverage.get("claim_mismatch"):
                    self._write(
                        f"  {self._styled('◌', 'amber')} reply claims full coverage; "
                        f"runtime covered {covered}/{total} — see /details for unread files"
                    )

        tool_results = list(result.get("tool_results", []) or [])
        failures = {
            (str(f.get("tool", "")), str(f.get("target", ""))): f
            for f in list(result.get("tool_failures", []) or [])
            if isinstance(f, dict)
        }
        for item in tool_results:
            if _value(item, "success", False):
                continue
            tool = _safe(_value(item, "tool", "tool"), 80)
            if tool in {"git_commit", "git_push"}:
                continue  # rendered in the Git lines below
            target = _safe(_value(item, "target", ""), 160)
            tool_label = f"{tool} {target}" if target else tool
            error = str(_value(item, "error", "") or "")
            first = error.splitlines()[0] if error.strip() else ""
            failure = failures.get((tool, target), {})
            if "deferred" in error.lower():
                self._write(f"  {self._styled('◌', 'amber')} {tool_label} deferred")
            elif failure.get("recovered"):
                kind = "denied" if failure.get("denied") else "failed"
                self._write(
                    f"  {self._styled('◌', 'amber')} {tool_label} {kind} — recovered, "
                    "task completed without it"
                )
            elif _value(item, "approval_required", False) or failure.get("denied"):
                self._write(f"  {self._styled('✗', 'bright_red')} {tool_label} DENIED")
            else:
                suffix = f" — {_safe(first, 300)}" if first else ""
                self._write(f"  {self._styled('✗', 'bright_red')} {tool_label} FAIL{suffix}")

        for verification in list(result.get("verification_loops", []) or []):
            overall = _safe(
                _value(
                    verification, "overall_status", _value(verification, "status", "INCOMPLETE")
                ),
                60,
            ).upper()
            if overall == "SKIPPED" and not any(
                str(path).lower().endswith((".py", ".js", ".ts", ".rs", ".go", ".java"))
                for path in (result.get("changed_files") or [])
            ):
                continue  # scoped out: no verification section for non-code work
            scope = _safe(_value(verification, "scope", ""), 30).upper()
            stage = _safe(_value(verification, "stage", ""), 40)
            context = " · ".join(part for part in (scope, stage) if part)
            if overall.startswith("PASS"):
                symbol = self._styled("✓", "bright_green")
            elif overall == "SKIPPED":
                symbol = self._styled("–", "dim")
            else:
                symbol = self._styled("✗", "bright_red")
            line = f"{symbol} Verification {overall}"
            if context:
                line += f" · {context}"
            for wrapped in self._wrap(line, indent="  ", subsequent="    "):
                self._write(wrapped)
            if not overall.startswith("PASS"):
                summary = _value(verification, "summary", "")
                if summary:
                    for wrapped in self._wrap(summary, indent="    ")[:3]:
                        self._write(wrapped)
                shown = 0
                for check in list(_value(verification, "checks", []) or []):
                    check_status = _enum_text(_value(check, "status", "UNKNOWN")).upper()
                    if check_status == "PASS" or shown >= 3:
                        continue
                    check_meta = _value(check, "check", {})
                    result_meta = _value(check, "result", {})
                    name = _safe(_value(check_meta, "name", _value(check, "name", "check")), 160)
                    diagnostic = _value(check, "diagnostic", "") or _value(result_meta, "error", "")
                    detail = ""
                    if diagnostic:
                        detail = f" — {_safe(str(diagnostic).splitlines()[0], 300)}"
                    self._write(f"    [{check_status}] {name}{detail}")
                    shown += 1

        git_commit = result.get("commit_sha") or result.get("git_commit")
        git_push = result.get("git_push")
        commit_line = (
            _safe(git_commit, 300)
            if git_commit
            else self._git_tool_line(tool_results, "git_commit")
        )
        if git_push:
            push_line = (
                "No remote named 'origin' configured"
                if git_push == "__NEEDS_REMOTE__"
                else _safe(git_push, 300)
            )
        else:
            push_line = self._git_tool_line(tool_results, "git_push")
        if commit_line:
            for wrapped in self._wrap(
                f"Commit      {_safe(commit_line, 300)}", indent="  ", subsequent="    "
            ):
                self._write(wrapped)
        if push_line:
            for wrapped in self._wrap(
                f"Publish     {_safe(push_line, 300)}", indent="  ", subsequent="    "
            ):
                self._write(wrapped)

        meta_parts: list[str] = []
        mode_label = self._mode_label(mode) if mode else ""
        if mode_label:
            meta_parts.append(mode_label)
        if model:
            meta_parts.append(_safe(model, 160))
        duration = int(runtime.get("duration_ms", 0) or 0)
        if duration:
            meta_parts.append(f"{duration / 1000:.1f}s")
        total_tokens = int(runtime.get("total_tokens", 0) or 0)
        if not total_tokens:
            total_tokens = int(runtime.get("input_tokens", 0) or 0) + int(
                runtime.get("output_tokens", 0) or 0
            )
        if total_tokens:
            meta_parts.append(f"{total_tokens:,} tokens")
        tool_calls = int(runtime.get("tool_call_count", result.get("agent_tool_calls", 0)) or 0)
        if tool_calls:
            meta_parts.append(plural(tool_calls, "tool call"))
        meta_parts.append(label)
        if mode_label:
            rest = self._styled(" · " + " · ".join(meta_parts[1:]), "dim")
            self._write(f"  {meta_parts[0]}{rest}")
        else:
            self._write(self._styled("  " + " · ".join(meta_parts), "dim"))

    def _render_result_verbose(
        self, result: dict[str, Any], *, verification_enabled: bool = True
    ) -> None:
        """Full sysadmin report (--verbose / /details), unchanged layout."""
        status = _safe(result.get("final_status", "unknown"), 80).lower()
        runtime = (
            result.get("runtime_task", {})
            if isinstance(result.get("runtime_task", {}), dict)
            else {}
        )
        if self.quiet:
            self._write(status.upper())
            return

        # Scope-aware pass label: a syntax-only PASS is not full verification.
        depth = ""
        task_verification = runtime.get("verification", {})
        if isinstance(task_verification, dict):
            depth = str(task_verification.get("depth") or "")
        if not depth:
            loops = result.get("verification_loops", [])
            if isinstance(loops, list) and loops and isinstance(loops[-1], dict):
                depth = verification_depth(loops[-1])
        pass_label = (
            "COMPLETED · SYNTAX ONLY" if depth.upper() == "SYNTAX_ONLY" else "COMPLETED · VERIFIED"
        )
        labels = {
            "pass": pass_label,
            "built": "COMPLETED · UNVERIFIED",
            "plan": "COMPLETED · PLAN ONLY",
            "verification_failed": "FAILED · VERIFICATION FAIL",
            "verification_incomplete": "BLOCKED · VERIFICATION INCOMPLETE",
            "verification_blocked": "BLOCKED · VERIFICATION BLOCKED",
            "verification_integrity_blocked": "BLOCKED · VERIFICATION INTEGRITY",
            "repair_no_progress": "FAILED · REPAIR NO PROGRESS",
            "blocked": "BLOCKED",
            "aborted": "ABORTED",
            "cancelled": "CANCELLED",
            "configuration_error": "CONFIGURATION ERROR",
            "provider_error": "PROVIDER ERROR",
        }
        self._write()
        label = labels.get(status, status.upper())
        self._write(self._styled(label, self._status_style(label)))

        # Runtime-owned sections first: what actually happened (Changed,
        # Tools, Verification, Git) sits above the model's Summary, and the
        # Git section is always present so a missing commit/push is visible
        # instead of merely absent.
        changed = list(result.get("changed_files", []) or [])
        rollback = result.get("rollback", {}) if isinstance(result.get("rollback"), dict) else {}
        rolled_back = bool(rollback.get("success"))
        if changed:
            self._section("Changed" + (" (rolled back)" if rolled_back else ""))
            for path in changed[:100]:
                for line in self._wrap(path, indent="  - ", subsequent="    "):
                    self._write(line)

        selection = result.get("context_selection")
        if isinstance(selection, dict) and selection:
            self._section("Context")
            intent = _safe(selection.get("intent", "normal"), 40)
            considered = int(selection.get("files_considered", 0) or 0)
            items = list(selection.get("items", []) or [])
            self._write(
                f"  intent {intent} · seeded {len(items)}/{considered} files"
                + (" · partial coverage" if selection.get("coverage_partial") else "")
            )
            for item in items[:30]:
                path = _safe(_value(item, "path", "unknown"), 200)
                reasons = ", ".join(
                    _safe(reason, 120) for reason in list(_value(item, "reasons", []))[:3]
                )
                self._write(f"    {path}" + (f" - {reasons}" if reasons else ""))
            coverage = result.get("coverage")
            if isinstance(coverage, dict) and coverage.get("total_files"):
                total = int(coverage["total_files"])
                self._write(
                    f"  coverage seeded {coverage.get('seeded_count', 0)}/{total}"
                    f" · read {coverage.get('read_count', 0)}/{total}"
                    f" · covered {coverage.get('covered_count', 0)}/{total}"
                )
                unread = list(coverage.get("unread_files", []) or [])
                if unread:
                    self._write("  unread: " + ", ".join(_safe(p, 160) for p in unread[:30]))
                if coverage.get("claim_mismatch"):
                    self._write("  reply claims full coverage; runtime coverage is partial")

        self._render_tool_results(list(result.get("tool_results", []) or []))
        self._render_verification(list(result.get("verification_loops", []) or []))

        git_commit = result.get("commit_sha") or result.get("git_commit")
        git_push = result.get("git_push")
        tool_results = list(result.get("tool_results", []) or [])
        self._section("Git")
        if git_commit:
            self._write(f"  Commit      {_safe(git_commit, 300)}")
        else:
            attempted = self._git_tool_line(tool_results, "git_commit")
            self._write(f"  Commit      {_safe(attempted, 300) if attempted else 'none'}")
        if git_push:
            push_text = (
                "No remote named 'origin' configured"
                if git_push == "__NEEDS_REMOTE__"
                else _safe(git_push, 300)
            )
            self._write(f"  Publish     {push_text}")
        else:
            attempted = self._git_tool_line(tool_results, "git_push")
            self._write(f"  Publish     {_safe(attempted, 300) if attempted else 'not attempted'}")
        git_state = result.get("git_state")
        if isinstance(git_state, dict) and git_state.get("present"):
            staged = len(git_state.get("staged") or [])
            unstaged = len(git_state.get("unstaged") or [])
            untracked = len(git_state.get("untracked") or [])
            self._write(
                f"  Working tree  staged {staged} · unstaged {unstaged} · untracked {untracked}"
            )

        reply, runtime_lines = self._split_runtime_reply(result.get("chat_reply", ""))
        if reply:
            self._section("Summary")
            for line in self._wrap(reply, width_cap=100, limit=20000):
                self._write(line)

        turns = int(runtime.get("model_turn_count", result.get("agent_steps", 0)) or 0)
        tool_calls = int(runtime.get("tool_call_count", result.get("agent_tool_calls", 0)) or 0)
        duration = int(runtime.get("duration_ms", 0) or 0)
        if turns or tool_calls or duration or runtime_lines:
            self._section("Runtime")
            bits = []
            if turns:
                bits.append(plural(turns, "model turn"))
            if tool_calls:
                bits.append(plural(tool_calls, "tool call"))
            if duration:
                bits.append(f"{duration / 1000:.1f}s")
            if bits:
                self._write("  " + " · ".join(bits))
            for runtime_line in runtime_lines:
                for wrapped in self._wrap(runtime_line, indent="  ", subsequent="    "):
                    self._write(wrapped)

        transaction_id = result.get("transaction_id") or runtime.get("transaction_id")
        conflicts = list(result.get("transaction_conflicts", []) or [])
        if transaction_id or result.get("undo_available") or rollback or conflicts:
            self._section("Transaction")
            if transaction_id:
                self._write(f"  ID          {_safe(transaction_id, 160)}")
            if rolled_back:
                self._write("  Rollback    COMPLETED")
            elif rollback:
                self._write("  Rollback    CONFLICT OR FAILURE")
            elif result.get("undo_available"):
                self._write("  Rollback    available with /undo")
            for path in conflicts[:30]:
                self._write(f"  [CONFLICT]  {_safe(path, 300)}")


class TerminalRenderer(PlainRenderer):
    """Plain renderer with conservative ANSI styling on capable TTYs."""

    def __init__(self, *, color: bool = True, **kwargs: Any):
        super().__init__(**kwargs)
        is_tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self._color = bool(
            color
            and is_tty
            and "NO_COLOR" not in os.environ
            and os.environ.get("TERM", "").lower() != "dumb"
        )

    @property
    def color_enabled(self) -> bool:
        return self._color

    def _styled(self, text: str, style: str) -> str:
        if not self._color:
            return text
        codes = "".join(ANSI.get(part, "") for part in style.split())
        return f"{codes}{text}{ANSI['reset']}"

    def _write(self, text: str = "", *, error: bool = False) -> None:
        safe = redact_secrets(text)
        if not self._color:
            safe = ANSI_PATTERN.sub("", safe)
        print(safe, file=self.error_stream if error else self.stream)


class JsonRenderer(PlainRenderer):
    """Final JSON on stdout; human progress and approvals stay on stderr."""

    def stream_delta(self, event) -> None:
        return  # stdout must stay pure JSON; deltas are in the result

    def _read_decision(self) -> str:
        self._write("Decision [D]: ", error=True)
        return self.input_func("")

    def prompt_approval(self, request: CapabilityRequest) -> ApprovalDecision:
        original = self.stream
        self.stream = self.error_stream
        try:
            return super().prompt_approval(request)
        finally:
            self.stream = original

    def render_result(
        self,
        result: dict[str, Any],
        *,
        verification_enabled: bool = True,
        mode: str | None = None,
        model: str | None = None,
    ) -> None:
        from .automation import build_json_result

        json.dump(
            build_json_result(result, verification_enabled=verification_enabled),
            self.stream,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        self.stream.write("\n")
        self.stream.flush()


def create_renderer(
    *,
    stream: TextIO | None = None,
    error_stream: TextIO | None = None,
    plain: bool = False,
    no_color: bool = False,
    quiet: bool = False,
    verbose: bool = False,
    width: int | None = None,
    input_func: Callable[[str], str] | None = None,
    json_output: bool = False,
) -> PlainRenderer:
    if json_output:
        cls = JsonRenderer
    else:
        cls = PlainRenderer if plain else TerminalRenderer
    kwargs = {
        "stream": stream,
        "error_stream": error_stream,
        "quiet": quiet,
        "verbose": verbose,
        "width": width,
        "input_func": input_func,
    }
    if cls is TerminalRenderer:
        return cls(color=not no_color, **kwargs)
    return cls(**kwargs)


def split_runtime_reply(reply: Any) -> tuple[str, list[str]]:
    """Public zone split: (model reply, runtime report lines).

    Frontends (TUI, future Node port) consume this instead of reimplementing
    the [RUNTIME] suffix rule. See docs/ui-protocol.md.
    """
    return PlainRenderer._split_runtime_reply(reply)


def status_label_for_result(result: dict[str, Any]) -> str:
    """Public status label (e.g. COMPLETED · UNVERIFIED) for a result dict."""
    runtime = (
        result.get("runtime_task", {}) if isinstance(result.get("runtime_task", {}), dict) else {}
    )
    return PlainRenderer(stream=None, error_stream=None)._status_label(result, runtime)


__all__ = [
    "JsonRenderer",
    "PlainRenderer",
    "TerminalRenderer",
    "create_renderer",
    "split_runtime_reply",
    "status_label_for_result",
]
