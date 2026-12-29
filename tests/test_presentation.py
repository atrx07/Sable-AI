import io
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from sable.capabilities import ActionSource, ApprovalDecision, Capability, CapabilityRequest
from sable.orchestrator import Orchestrator
from sable.presentation import PlainRenderer, TerminalRenderer, create_renderer
from sable.runtime import RuntimeEventType, RuntimeTask
from sable.tools import ToolExecutor, ToolResult


class TTYBuffer(io.StringIO):
    encoding = "utf-8"

    def isatty(self):
        return True


def request(action="git push origin main"):
    return CapabilityRequest(
        request_id="cap-test",
        capability=Capability.GIT_PUBLISH,
        action=action,
        source=ActionSource.MODEL,
        task_id="task-test",
        session_id="session-test",
        tool="git_push",
        risk="high",
        reason="Publish the verified changes requested by the user.",
        target="origin/main",
        created_at=datetime.now(timezone.utc).isoformat(),
        scope="git_push:test",
    )


class PresentationTests(unittest.TestCase):
    def render(self, result, *, verification_enabled=True, width=88, verbose=False):
        output = io.StringIO()
        PlainRenderer(stream=output, width=width, verbose=verbose).render_result(
            result, verification_enabled=verification_enabled
        )
        return output.getvalue()

    def test_final_report_uses_structured_runtime_transaction_and_git_data(self):
        result = {
            "final_status": "pass",
            "chat_reply": "Fixed the race and added coverage.",
            "changed_files": ["sable/auth.py", "tests/test_auth.py"],
            "tool_results": [
                ToolResult(
                    "write_file", True, output="secret-free", changed_files=["sable/auth.py"]
                )
            ],
            "verification_loops": [
                {
                    "overall_status": "PASS_WITH_OPTIONAL_SKIPS",
                    "scope": "AFFECTED",
                    "stage": "final",
                    "summary": "Required checks passed; optional checker unavailable.",
                    "checks": [
                        {
                            "check": {"name": "pytest · 14 tests", "category": "UNIT_TEST"},
                            "status": "PASS",
                            "classification": "NONE",
                            "result": {"duration_ms": 28},
                        },
                        {
                            "check": {"name": "Pyright"},
                            "status": "SKIPPED_UNAVAILABLE",
                            "classification": "ENVIRONMENT_UNAVAILABLE",
                            "diagnostic": "Executable not installed",
                            "result": {"duration_ms": 0},
                        },
                    ],
                }
            ],
            "runtime_task": {"model_turn_count": 3, "tool_call_count": 4, "duration_ms": 2140},
            "transaction_id": "txn-123",
            "undo_available": True,
            "commit_sha": "abc1234",
        }
        text = self.render(result)
        # Reply-first compact default: reply, changed, verification state,
        # real commit, meta line; no sysadmin sections or transaction id.
        self.assertLess(text.index("Fixed the race"), text.index("Changed:"))
        self.assertNotIn("Summary", text)
        self.assertIn("COMPLETED · VERIFIED", text)
        self.assertIn("sable/auth.py", text)
        self.assertIn("PASS_WITH_OPTIONAL_SKIPS", text)
        self.assertIn("/undo to roll back", text)
        self.assertIn("abc1234", text)
        self.assertNotIn("txn-123", text)
        self.assertNotIn("Publish", text)
        # Verbose keeps the full structured report.
        verbose = self.render(result, verbose=True)
        self.assertIn("SKIPPED_UNAVAILABLE", verbose)
        self.assertIn("3 model turns · 4 tool calls · 2.1s", verbose)
        self.assertIn("txn-123", verbose)
        self.assertIn("available with /undo", verbose)

    def test_all_verification_states_remain_distinct(self):
        for state in (
            "PASS",
            "PASS_WITH_OPTIONAL_SKIPS",
            "FAIL",
            "INCOMPLETE",
            "BLOCKED",
            "SKIPPED",
        ):
            with self.subTest(state=state):
                text = self.render(
                    {
                        "final_status": "pass"
                        if state.startswith("PASS")
                        else "verification_incomplete",
                        "changed_files": ["a.py"],
                        "verification_loops": [{"overall_status": state, "checks": []}],
                    }
                )
                self.assertIn(state, text)

    def test_disabled_verification_is_explicitly_unverified(self):
        text = self.render(
            {"final_status": "built", "chat_reply": "Done."}, verification_enabled=False
        )
        self.assertIn("UNVERIFIED", text)
        self.assertNotIn("VERIFIED\n", text.replace("UNVERIFIED", ""))

    def test_built_is_unverified_even_when_verification_is_enabled(self):
        # "built" means work landed without a verification PASS (e.g. a
        # question turn, or verification skipped). It must never render as
        # a bare COMPLETED — that reads as verified.
        text = self.render({"final_status": "built", "chat_reply": "Done."})
        self.assertIn("COMPLETED · UNVERIFIED", text)
        self.assertNotIn("VERIFIED", text.replace("UNVERIFIED", ""))

    def test_repair_rollback_and_conflicts_are_obvious(self):
        output = io.StringIO()
        renderer = PlainRenderer(stream=output, error_stream=output)
        task = RuntimeTask.create("repair", tempfile.gettempdir())
        task.event_handler = renderer.on_event
        task.start()
        task.emit_event(RuntimeEventType.REPAIR_STARTED, loop=1)
        task.emit_event(RuntimeEventType.ROLLBACK, success=False)
        renderer.render_result(
            {
                "final_status": "aborted",
                "changed_files": ["partial.py"],
                "transaction_id": "txn-recovery",
                "rollback": {"success": False, "error": "conflict"},
                "transaction_conflicts": ["partial.py"],
            }
        )
        text = output.getvalue()
        self.assertIn("repair attempt 1", text)
        self.assertIn("rollback conflict", text)
        self.assertIn("CONFLICT OR FAILURE", text)
        self.assertIn("[CONFLICT]  partial.py", text)

    def test_long_paths_wrap_at_narrow_width_and_empty_sections_are_omitted(self):
        path = "very-long-directory-name/" * 5 + "module.py"
        text = self.render({"final_status": "built", "changed_files": [path]}, width=34)
        self.assertIn("Changed", text)
        self.assertNotIn("Verification\n", text)
        self.assertNotIn("Runtime\n", text)
        self.assertTrue(all(len(line) <= 34 for line in text.splitlines()))

    def test_normal_and_verbose_output_redact_secrets(self):
        secret = "gsk_abcdefghijklmnopqrstuvwxyz"
        result = {
            "final_status": "aborted",
            "chat_reply": f"provider rejected {secret}",
            "tool_results": [ToolResult("run_command", False, error=f"token={secret}")],
        }
        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                text = self.render(result, verbose=verbose)
                self.assertNotIn(secret, text)
                self.assertIn("[REDACTED]", text)

    def test_live_events_are_ordered_and_observer_failure_is_nonfatal(self):
        output = io.StringIO()
        renderer = PlainRenderer(stream=output, error_stream=output)
        task = RuntimeTask.create("inspect", tempfile.gettempdir())
        task.event_handler = renderer.on_event
        task.start()
        task.transition(task.current_phase.__class__.CONTEXT, reason="ready")
        task.emit_event(RuntimeEventType.CONTEXT_SELECTED, files_selected=2, files_considered=8)
        task.transition(task.current_phase.__class__.REPORT, reason="done")
        text = output.getvalue()
        # Activity zone: one header, lowercase dim phases, indented lines.
        # The report phase gets no activity line: the report zone header
        # labels it, and a phase line would duplicate it after streaming.
        self.assertEqual(text.count("- activity"), 1)
        self.assertLess(text.index("discover"), text.index("context\n"))
        self.assertIn("  context 2/8 files", text)
        self.assertNotIn("\n  report\n", text)

    def test_streamed_reply_has_one_report_header_and_one_blank(self):
        # Regression (29 Dec Windows check): the REPORT phase transition
        # fires after the streamed reply, so its activity line rendered
        # as a bare "report" above the "· report" zone header.
        from types import SimpleNamespace

        output = io.StringIO()
        errors = io.StringIO()
        renderer = PlainRenderer(stream=output, error_stream=errors)
        renderer.begin_task()
        task = RuntimeTask.create("hi", tempfile.gettempdir())
        task.event_handler = renderer.on_event
        task.start()
        task.transition(task.current_phase.__class__.CONTEXT, reason="ready")
        task.transition(task.current_phase.__class__.EXECUTE, reason="go")
        renderer.stream_delta(SimpleNamespace(text="Hello! How can I help you today?"))
        task.transition(task.current_phase.__class__.REPORT, reason="done")
        renderer.render_result(
            {
                "final_status": "built",
                "chat_reply": "Hello! How can I help you today?",
                "runtime_task": {},
                "changed_files": [],
            },
            mode="build",
            model="m",
        )
        text = output.getvalue()
        self.assertEqual(text.count("- report"), 1)
        self.assertNotIn("\nreport\n", text)
        self.assertNotIn("\n  report\n", errors.getvalue())
        self.assertIn("today?\n\n- report\n", text)
        self.assertNotIn("\n\n\n", text)

        task = RuntimeTask.create("safe observer", tempfile.gettempdir())
        task.event_handler = lambda _event: (_ for _ in ()).throw(RuntimeError("display failed"))
        task.start()
        self.assertEqual(task.events[0].event_type, RuntimeEventType.TASK_STARTED)

    def test_tool_events_show_compact_default_and_bounded_failure(self):
        output = io.StringIO()
        renderer = PlainRenderer(stream=output, error_stream=output, width=48)
        task = RuntimeTask.create("tools", tempfile.gettempdir())
        task.event_handler = renderer.on_event
        task.start()
        task.emit_event(RuntimeEventType.TOOL_RESULT, tool="read_file", success=True)
        task.emit_event(
            RuntimeEventType.TOOL_RESULT,
            tool="run_command",
            success=False,
            error_excerpt="assertion failed " * 40,
        )
        text = output.getvalue()
        self.assertIn("✓ read_file", text)
        self.assertIn("✗ run_command", text)
        self.assertLess(len(text), 400)


class ApprovalPresentationTests(unittest.TestCase):
    def decide(self, answers):
        output = io.StringIO()
        iterator = iter(answers)
        renderer = PlainRenderer(stream=output, input_func=lambda _prompt: next(iterator))
        return renderer.prompt_approval(request()), output.getvalue()

    def test_allow_once_session_and_deny(self):
        self.assertEqual(self.decide(["a"])[0], ApprovalDecision.ALLOW_ONCE)
        self.assertEqual(self.decide(["session"])[0], ApprovalDecision.ALLOW_SESSION)
        self.assertEqual(self.decide([""])[0], ApprovalDecision.DENY)

    def test_invalid_input_reprompts_without_approving(self):
        decision, text = self.decide(["maybe", "d"])
        self.assertEqual(decision, ApprovalDecision.DENY)
        self.assertIn("remains denied by default", text)

    def test_ctrl_c_and_eof_deny(self):
        for error in (KeyboardInterrupt(), EOFError()):
            with self.subTest(error=type(error).__name__):
                renderer = PlainRenderer(
                    stream=io.StringIO(), input_func=lambda _prompt: (_ for _ in ()).throw(error)
                )
                self.assertEqual(renderer.prompt_approval(request()), ApprovalDecision.DENY)

    def test_request_output_is_redacted(self):
        secret = "gsk_abcdefghijklmnopqrstuvwxyz"
        output = io.StringIO()
        renderer = PlainRenderer(stream=output, input_func=lambda _prompt: "d")
        renderer.prompt_approval(request(f"git push https://user:{secret}@example.test/repo"))
        self.assertNotIn(secret, output.getvalue())
        self.assertIn("[REDACTED]", output.getvalue())


class TerminalCapabilityTests(unittest.TestCase):
    def test_color_requires_tty_and_respects_all_disablers(self):
        with patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False):
            os.environ.pop("NO_COLOR", None)
            self.assertTrue(TerminalRenderer(stream=TTYBuffer()).color_enabled)
            self.assertFalse(TerminalRenderer(stream=io.StringIO()).color_enabled)
            self.assertFalse(TerminalRenderer(stream=TTYBuffer(), color=False).color_enabled)
            self.assertFalse(create_renderer(stream=TTYBuffer(), plain=True).color_enabled)
        with patch.dict(os.environ, {"NO_COLOR": "1", "TERM": "xterm"}, clear=False):
            self.assertFalse(TerminalRenderer(stream=TTYBuffer()).color_enabled)
        with patch.dict(os.environ, {"TERM": "dumb"}, clear=False):
            os.environ.pop("NO_COLOR", None)
            self.assertFalse(TerminalRenderer(stream=TTYBuffer()).color_enabled)

    def test_details_status_colors_completed_is_not_red(self):
        # Amber 38;5;214 for unverified, green 92 verified, red 91 only
        # genuine failure/blocked/cancelled.
        cases = {
            "built": "38;5;214",
            "plan": "38;5;214",
            "pass": "92",
            "blocked": "91",
            "cancelled": "91",
        }
        for status, code in cases.items():
            with self.subTest(status=status):
                with patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False):
                    os.environ.pop("NO_COLOR", None)
                    output = TTYBuffer()
                    renderer = TerminalRenderer(
                        stream=output, error_stream=io.StringIO(), verbose=True
                    )
                    renderer.render_result(
                        {"final_status": status, "chat_reply": "done", "runtime_task": {}},
                        mode="build",
                        model="m",
                    )
                text = output.getvalue()
                label_line = next(
                    line
                    for line in text.splitlines()
                    if "COMPLETED" in line or "BLOCKED" in line or "CANCELLED" in line
                )
                self.assertIn(f"\033[{code}m", label_line)
                if status in {"built", "plan", "pass"}:
                    self.assertNotIn("\033[91m", label_line)


class EventSubscriptionIntegrationTests(unittest.TestCase):
    def test_orchestrator_subscribes_renderer_to_runtime_events(self):
        class Main:
            router = None

            def run(self, _message, mode="build", **_kwargs):
                return {
                    "chat_reply": "done",
                    "changes_summary": [],
                    "tool_results": [],
                    "changed_files": [],
                    "steps": 1,
                    "tool_calls": 0,
                }

        class Verifier:
            def verify(self, changed_files, run_command=None, mode="build"):
                return {"status": "skipped", "overall_status": "SKIPPED", "checks": []}

        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as store:
            executor = ToolExecutor(root, transaction_storage_dir=Path(store))
            events = []
            result = Orchestrator(
                Main(), Verifier(), executor, auto_commit=False, on_event=events.append
            ).handle("inspect repository")
        self.assertEqual(result["final_status"], "built")
        self.assertEqual(events[0].event_type, RuntimeEventType.TASK_STARTED)
        self.assertEqual(events[-1].event_type, RuntimeEventType.TASK_COMPLETED)
        self.assertIn(RuntimeEventType.PHASE_CHANGED, [item.event_type for item in events])


if __name__ == "__main__":
    unittest.main()


class SyntaxOnlyLabelTests(unittest.TestCase):
    def render(self, result, *, verification_enabled=True, width=88):
        output = io.StringIO()
        PlainRenderer(stream=output, width=width).render_result(
            result, verification_enabled=verification_enabled
        )
        return output.getvalue()

    def test_syntax_only_pass_is_labeled_not_verified(self):
        text = self.render(
            {
                "final_status": "pass",
                "chat_reply": "Created calculator.py.",
                "verification_loops": [
                    {
                        "overall_status": "PASS",
                        "checks": [
                            {
                                "check": {"name": "Python syntax", "category": "SYNTAX"},
                                "status": "PASS",
                            }
                        ],
                    }
                ],
            }
        )
        self.assertIn("COMPLETED · SYNTAX ONLY", text)
        self.assertNotIn("COMPLETED · VERIFIED", text)

    def test_unit_tested_pass_keeps_verified_label(self):
        text = self.render(
            {
                "final_status": "pass",
                "chat_reply": "Created calculator.py.",
                "verification_loops": [
                    {
                        "overall_status": "PASS",
                        "checks": [
                            {
                                "check": {"name": "Python syntax", "category": "SYNTAX"},
                                "status": "PASS",
                            },
                            {
                                "check": {"name": "pytest", "category": "UNIT_TEST"},
                                "status": "PASS",
                            },
                        ],
                    }
                ],
            }
        )
        self.assertIn("COMPLETED · VERIFIED", text)
        self.assertNotIn("SYNTAX ONLY", text)


class RendererOrderingTests(unittest.TestCase):
    def render(self, result, *, width=88, verbose=False):
        output = io.StringIO()
        PlainRenderer(stream=output, width=width, verbose=verbose).render_result(result)
        return output.getvalue()

    def test_reply_first_and_no_git_noise_by_default(self):
        result = {
            "final_status": "pass",
            "chat_reply": "I committed everything and pushed it.",
            "changed_files": ["calculator.py"],
            "verification_loops": [
                {
                    "overall_status": "PASS",
                    "checks": [
                        {
                            "check": {"name": "Python syntax", "category": "SYNTAX"},
                            "status": "PASS",
                        }
                    ],
                }
            ],
        }
        text = self.render(result)
        self.assertLess(text.index("I committed"), text.index("Changed:"))
        self.assertNotIn("Summary", text)
        self.assertNotIn("Commit", text)
        self.assertNotIn("Publish", text)
        self.assertNotIn("Runtime", text)
        self.assertNotIn("Transaction", text)
        # The model claiming a push does not manufacture Git truth; the
        # verbose report still shows commit/publish as not attempted.
        verbose = self.render(result, verbose=True)
        self.assertLess(verbose.index("Changed"), verbose.index("Summary"))
        self.assertLess(verbose.index("Git"), verbose.index("Summary"))
        self.assertIn("Commit      none", verbose)
        self.assertIn("Publish     not attempted", verbose)

    def test_meta_line_carries_mode_model_duration_tokens_and_status(self):
        output = io.StringIO()
        PlainRenderer(stream=output).render_result(
            {
                "final_status": "built",
                "chat_reply": "Hello! How can I help?",
                "runtime_task": {
                    "duration_ms": 3400,
                    "input_tokens": 1851,
                    "output_tokens": 6,
                    "total_tokens": 1939,
                    "tool_call_count": 0,
                },
            },
            mode="build",
            model="gemini-3.1-pro-preview",
        )
        text = output.getvalue()
        self.assertIn(
            "Build · gemini-3.1-pro-preview · 3.4s · 1,939 tokens · COMPLETED · UNVERIFIED",
            text,
        )
        self.assertNotIn("tool call", text)

    def test_deferred_tool_is_not_rendered_as_fail(self):
        text = self.render(
            {
                "final_status": "built",
                "chat_reply": "Working on it.",
                "tool_results": [
                    ToolResult(
                        "write_file",
                        False,
                        error="Deferred: one mutating tool call per turn.",
                    )
                ],
            }
        )
        self.assertIn("write_file deferred", text)
        self.assertNotIn("FAIL", text)

    def test_startup_is_compact_with_mode_and_real_hints_only(self):
        output = io.StringIO()
        PlainRenderer(stream=output).render_startup(
            {
                "workspace": "/tmp/xau-lab",
                "provider": "Google Vertex AI",
                "model": "gemini-3.1-pro-preview",
                "backend": "native",
                "mode": "plan",
                "verification": "affected",
            }
        )
        text = output.getvalue()
        self.assertIn("SABLE", text)
        self.assertIn("Plan · verification affected · native", text)
        self.assertIn("/details last report", text)
        self.assertNotIn("shift+tab", text)
        self.assertNotIn("ctrl+p", text)
        self.assertNotIn("\x1b[", text)


class SectionedOutputTests(unittest.TestCase):
    """Slice 1B: activity / reply / report zones with proper separation."""

    HI_REPLY = (
        "Hello! How can I help you with your `xau-lab` project today? "
        "Whether you need to analyze your trading scripts, modify your "
        "backtesting logic, or anything else, just let me know!"
    )
    RUNTIME_LINE = (
        "Verification: not run · Policy: build mode: workspace edits "
        "allowed; git_push/git_commit/git_pull are not requestable in "
        "build mode — use /mode yolo plus human approval, or run "
        "/git push yourself"
    )

    def hi_result(self):
        return {
            "final_status": "built",
            "chat_reply": self.HI_REPLY + "\n\n[RUNTIME] " + self.RUNTIME_LINE,
            "runtime_task": {"duration_ms": 4300, "total_tokens": 2294},
        }

    def test_three_zones_in_order_and_runtime_out_of_reply(self):
        output = io.StringIO()
        renderer = PlainRenderer(stream=output, error_stream=output, width=160)
        renderer.begin_task()
        task = RuntimeTask.create("hi", tempfile.gettempdir())
        task.event_handler = renderer.on_event
        task.start()
        renderer.status("Sable thinking in build mode...")
        task.emit_event(RuntimeEventType.CONTEXT_SELECTED, files_selected=0, files_considered=12)
        renderer.render_result(self.hi_result(), mode="build", model="gemini-3.1-pro-preview")
        text = output.getvalue()
        # Zone ordering: activity < reply < report < meta footer.
        self.assertLess(text.index("- activity"), text.index("discover"))
        self.assertLess(text.index("context 0/12 files"), text.index("| Hello!"))
        self.assertLess(text.index("| Hello!"), text.index("- report"))
        self.assertLess(
            text.index("Verification: not run"),
            text.index("Build · gemini-3.1-pro-preview · 4.3s · 2,294 tokens"),
        )
        # The runtime outcome is report truth, never inside the reply block.
        self.assertNotIn("[RUNTIME]", text)
        self.assertNotIn("[status]", text)
        reply_block = text.split("| Hello!")[1].split("- report")[0]
        self.assertNotIn("Verification: not run", reply_block)
        self.assertNotIn("Policy:", reply_block)
        # Activity header exactly once per task.
        self.assertEqual(text.count("- activity"), 1)
        self.assertEqual(text.count("- report"), 1)

    def test_activity_header_once_per_task_and_reset_between_tasks(self):
        output = io.StringIO()
        renderer = PlainRenderer(stream=output, error_stream=output)
        for _ in range(2):
            renderer.begin_task()
            renderer.status("one")
            renderer.status("two")
            renderer.render_result({"final_status": "built", "chat_reply": "Done."})
        text = output.getvalue()
        self.assertEqual(text.count("- activity"), 2)
        self.assertEqual(text.count("- report"), 2)

    def test_status_outside_task_gets_no_activity_header(self):
        output = io.StringIO()
        renderer = PlainRenderer(stream=output, error_stream=output)
        renderer.status("Legacy config warning.")
        renderer.render_startup({"workspace": "/tmp/x", "mode": "build"})
        text = output.getvalue()
        self.assertIn("Legacy config warning.", text)
        self.assertNotIn("activity", text)
        self.assertNotIn("[status]", text)

    def test_reply_prose_width_capped_on_wide_terminal(self):
        output = io.StringIO()
        PlainRenderer(stream=output, width=220).render_result(
            {"final_status": "built", "chat_reply": "word " * 80}
        )
        reply_lines = [line for line in output.getvalue().splitlines() if line.startswith("| ")]
        self.assertGreater(len(reply_lines), 2)
        self.assertTrue(all(len(line) <= 100 for line in reply_lines))

    def test_plain_mode_separation_is_ascii_and_ansi_free(self):
        output = io.StringIO()
        PlainRenderer(stream=output, error_stream=output).render_result(
            self.hi_result(), mode="build", model="m"
        )
        text = output.getvalue()
        self.assertNotIn("\x1b[", text)
        self.assertIn("| Hello!", text)
        self.assertIn("- report", text)

    def test_runtime_only_reply_lands_in_report(self):
        output = io.StringIO()
        PlainRenderer(stream=output).render_result(
            {
                "final_status": "cancelled",
                "chat_reply": "[RUNTIME] The run stopped before finishing: user abort.",
            }
        )
        text = output.getvalue()
        self.assertIn("CANCELLED", text)
        self.assertNotIn("[RUNTIME]", text)
        self.assertLess(text.index("CANCELLED"), text.index("- report"))
        self.assertLess(text.index("- report"), text.index("The run stopped before finishing"))

    def test_verbose_keeps_runtime_line_under_runtime_section(self):
        output = io.StringIO()
        PlainRenderer(stream=output, verbose=True).render_result(self.hi_result())
        text = output.getvalue()
        self.assertNotIn("[RUNTIME]", text)
        summary = text.split("Summary")[1].split("Runtime")[0]
        self.assertNotIn("Verification: not run", summary)
        self.assertIn("Verification: not run", text.split("Runtime")[1])


class GitSectionTruthfulnessTests(unittest.TestCase):
    def render(self, result, *, width=88, verbose=False):
        output = io.StringIO()
        PlainRenderer(stream=output, width=width, verbose=verbose).render_result(result)
        return output.getvalue()

    def test_failed_push_from_tool_results_renders_failed(self):
        # C R3-F1: a push the model attempted and failed must not read
        # "not attempted".
        text = self.render(
            {
                "final_status": "built",
                "chat_reply": "Tried to push.",
                "tool_results": [
                    ToolResult(
                        "git_push",
                        False,
                        error=(
                            "No remote named 'origin' is configured for this repository. "
                            "Add one with: git remote add origin <url> — then push again."
                        ),
                    )
                ],
            }
        )
        self.assertIn("Publish     failed — No remote named 'origin' is configured", text)
        self.assertNotIn("not attempted", text)

    def test_failed_commit_from_tool_results_renders_failed(self):
        text = self.render(
            {
                "final_status": "built",
                "chat_reply": "Tried to commit.",
                "tool_results": [
                    ToolResult(
                        "git_commit",
                        False,
                        error="Commit aborted: staged diff contains a likely secret.",
                    ),
                ],
            }
        )
        self.assertIn("Commit      failed — Commit aborted", text)

    def test_successful_git_tool_renders_its_output(self):
        text = self.render(
            {
                "final_status": "pass",
                "chat_reply": "Pushed.",
                "tool_results": [
                    ToolResult("git_push", True, output="Pushed main to origin."),
                ],
            }
        )
        self.assertIn("Publish     Pushed main to origin.", text)

    def test_working_tree_counts_render_from_git_state(self):
        result = {
            "final_status": "built",
            "chat_reply": "Done.",
            "git_state": {
                "present": True,
                "branch": "main",
                "staged": ["a.py", "b.py"],
                "unstaged": [],
                "untracked": ["c.py"],
            },
        }
        # Working-tree counts are verbose detail; compact stays reply-first.
        self.assertNotIn("Working tree", self.render(result))
        text = self.render(result, verbose=True)
        self.assertIn("Working tree  staged 2 · unstaged 0 · untracked 1", text)

    def test_no_git_state_means_no_working_tree_line(self):
        text = self.render({"final_status": "built", "chat_reply": "Done."})
        self.assertNotIn("Working tree", text)
