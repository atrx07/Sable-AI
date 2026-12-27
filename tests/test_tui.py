import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from sable.capabilities import ActionSource, ApprovalDecision, Capability, CapabilityRequest
from sable.cli_app import should_use_tui
from sable.cli_args import parse_cli_args
from sable.runtime import RuntimeEvent, RuntimeEventType, RuntimePhase
from sable.ui import SLASH_COMMANDS

try:
    from prompt_toolkit.document import Document
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from sable.tui import (
        SableCompleter,
        SableTui,
        TranscriptRenderer,
        approval_decision_for_key,
        cycle_mode,
        fuzzy_filter,
    )

    HAS_PROMPT_TOOLKIT = True
except ImportError:  # pragma: no cover - dependency is declared, guard anyway
    HAS_PROMPT_TOOLKIT = False


class FakeOrchestrator:
    def __init__(self):
        self.on_status = None
        self.on_event = None
        self.cancel_event = None

    def handle(self, text, **kwargs):
        self.cancel_event = kwargs.get("cancel_event")
        if self.on_status:
            self.on_status("Sable thinking in build mode...")
        if self.on_event:
            self.on_event(
                RuntimeEvent(
                    event_id="evt-1",
                    timestamp="2026-12-27T00:00:00Z",
                    event_type=RuntimeEventType.CONTEXT_SELECTED,
                    phase=RuntimePhase.CONTEXT,
                    metadata={"files_selected": 0, "files_considered": 12},
                )
            )
        return {
            "final_status": "built",
            "chat_reply": (
                "Hello from fixture.\n\n[RUNTIME] Verification: not run · Policy: build mode"
            ),
            "changed_files": [],
            "verification_loops": [],
            "tool_results": [],
            "runtime_task": {"duration_ms": 4300, "total_tokens": 2294, "tool_call_count": 0},
        }


class FakeCLI:
    mode = "build"
    verify_enabled = True
    verification_scope = "affected"
    run_command = None
    current_project = "xau-lab"
    display_branch = None
    verbose = False
    cfg = {"main_model": "gemini-3.1-pro-preview"}
    sessions = None

    def __init__(self, workspace="/tmp/xau-lab"):
        self.executor = SimpleNamespace(
            current_dir=workspace, transactions=SimpleNamespace(last=None)
        )
        self.orchestrator = FakeOrchestrator()
        self.dispatched = []

    def _provider_label(self):
        return "Google Vertex AI"

    def _ensure_key(self):
        return True

    def _refresh_git_branch(self):
        pass

    def _dispatch_command(self, raw):
        self.dispatched.append(raw)
        self.renderer.message(f"dispatched {raw}")
        return raw != "/exit"

    def _print_result(self, result):
        self.last_result = result
        self.renderer.render_result(
            result,
            verification_enabled=True,
            mode=self.mode,
            model=self.cfg["main_model"],
        )


def make_tui(cli=None):
    cli = cli or FakeCLI()
    pipe = create_pipe_input()
    tui = SableTui(cli, input=pipe, output=DummyOutput(), synchronous=True)
    return tui, pipe


@unittest.skipUnless(HAS_PROMPT_TOOLKIT, "prompt_toolkit not installed")
class TuiConstructionTests(unittest.TestCase):
    def test_constructs_headless_and_renders_zones(self):
        tui, pipe = make_tui()
        with pipe:
            tui.submit_text("hi")
            text = tui.transcript_text()
            self.assertIn("SABLE", text)
            self.assertIn("hi", text)
            self.assertIn("· activity", text)
            self.assertIn("context 0/12 files", text)
            self.assertIn("Hello from fixture.", text)
            self.assertIn("· report", text)
            self.assertIn("Verification: not run", text)
            self.assertNotIn("[RUNTIME]", text)
            self.assertIn("COMPLETED · UNVERIFIED", text)
            self.assertLess(text.index("· activity"), text.index("Hello from fixture."))
            self.assertLess(text.index("Hello from fixture."), text.index("· report"))
            self.assertIsNotNone(tui.cli.orchestrator.cancel_event)

    def test_slash_command_routes_through_cli_dispatch(self):
        tui, pipe = make_tui()
        with pipe:
            tui.submit_text("/status")
            self.assertEqual(tui.cli.dispatched, ["/status"])
            self.assertIn("dispatched /status", tui.transcript_text())

    def test_mode_cycle_never_enters_yolo(self):
        self.assertEqual(cycle_mode("build"), "plan")
        self.assertEqual(cycle_mode("plan"), "build")
        self.assertEqual(cycle_mode("yolo"), "build")
        tui, pipe = make_tui()
        with pipe:
            tui._toggle_mode()
            self.assertEqual(tui.cli.mode, "plan")
            tui._toggle_mode()
            self.assertEqual(tui.cli.mode, "build")

    def test_palette_filter_and_accept_needs_arg(self):
        names = [c[0] for c in fuzzy_filter("mod")]
        self.assertIn("mode", names)
        self.assertIn("models", names)
        self.assertEqual(fuzzy_filter("zzzz"), [])
        tui, pipe = make_tui()
        with pipe:
            tui.palette_open = True
            tui.palette_buffer.text = "mode"
            tui.palette_index = 0
            tui._palette_accept()
            self.assertFalse(tui.palette_open)
            self.assertTrue(
                tui.input_buffer.text.startswith("/mode")
                or tui.cli.dispatched
                or tui.input_buffer.text.startswith("/models")
            )

    def test_approval_modal_decision_mapping_and_deny_default(self):
        self.assertEqual(approval_decision_for_key("a"), ApprovalDecision.ALLOW_ONCE)
        self.assertEqual(approval_decision_for_key("s"), ApprovalDecision.ALLOW_SESSION)
        self.assertEqual(approval_decision_for_key("d"), ApprovalDecision.DENY)
        self.assertEqual(approval_decision_for_key("escape"), ApprovalDecision.DENY)
        self.assertEqual(approval_decision_for_key("c-c"), ApprovalDecision.DENY)
        self.assertIsNone(approval_decision_for_key("x"))

        tui, pipe = make_tui()
        request = CapabilityRequest(
            request_id="req-1",
            capability=Capability.GIT_PUBLISH,
            action="git push origin main",
            source=ActionSource.MODEL,
            task_id="task-1",
            session_id="session-1",
            tool="git_push",
            risk="high",
            reason="Publish verified changes",
            target="origin/main",
            created_at="2026-12-27T00:00:00Z",
            scope="git_push:test",
        )
        result = {}
        with pipe:
            worker = threading.Thread(
                target=lambda: result.setdefault("d", tui._request_approval(request)),
                daemon=True,
            )
            worker.start()
            for _ in range(100):
                if tui._approval_request is not None:
                    break
                worker.join(0.01)
            self.assertIsNotNone(tui._approval_request)
            fragments = "".join(text for _style, text in tui._approval_fragments())
            self.assertIn("git push origin main", fragments)
            tui._ctrl_c()  # ctrl+c during approval denies, never approves
            worker.join(2)
            self.assertEqual(result["d"], ApprovalDecision.DENY)

    def test_completer_slash_and_at_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "alpha.py").write_text("x=1\n")
            Path(tmp, "beta.csv").write_text("a,b\n")
            completer = SableCompleter(tmp)
            slash = list(completer.get_completions(Document("/mo"), None))
            self.assertTrue(any(c.text == "/mode" for c in slash))
            files = list(completer.get_completions(Document("read @alp"), None))
            self.assertTrue(any(c.text == "@alpha.py" for c in files))

    def test_transcript_renderer_redacts_secrets(self):
        lines = []
        renderer = TranscriptRenderer(lambda style, text: lines.append((style, text)))
        renderer.message("token=sk-secretvalue123456")
        joined = "\n".join(text for _s, text in lines)
        self.assertNotIn("sk-secretvalue123456", joined)

    def test_ctrl_c_idle_exits_and_busy_requests_cancel(self):
        tui, pipe = make_tui()
        with pipe:
            tui.busy = True
            tui._ctrl_c()
            self.assertTrue(tui.cancel_event.is_set())
            self.assertIn("cancelling", tui.transcript_text())
            tui.busy = False
            tui._ctrl_c()
            self.assertEqual(tui.exit_code, 0)


class TuiSelectionTests(unittest.TestCase):
    def decide(self, argv, **overrides):
        options = parse_cli_args(argv)
        kwargs = {
            "stdin_isatty": True,
            "stdout_isatty": True,
            "environ": {},
            "prompt_toolkit_available": True,
        }
        kwargs.update(overrides)
        return should_use_tui(options, **kwargs)

    def test_bare_and_chat_use_tui_on_tty(self):
        self.assertTrue(self.decide([]))
        self.assertTrue(self.decide(["chat", "."]))
        self.assertTrue(self.decide(["."]))

    def test_classic_fallbacks(self):
        self.assertFalse(self.decide(["--classic"]))
        self.assertFalse(self.decide(["--plain"]))
        self.assertFalse(self.decide(["--quiet"]))
        self.assertFalse(self.decide(["--no-color"]))
        self.assertFalse(self.decide(["run", "task", "."]))
        self.assertFalse(self.decide(["doctor", "."]))
        self.assertFalse(self.decide([], stdin_isatty=False))
        self.assertFalse(self.decide([], stdout_isatty=False))
        self.assertFalse(self.decide([], environ={"NO_COLOR": "1"}))
        self.assertFalse(self.decide([], environ={"TERM": "dumb"}))
        self.assertFalse(self.decide([], prompt_toolkit_available=False))

    def test_classic_flag_parses_after_subcommand(self):
        self.assertTrue(parse_cli_args(["chat", "--classic", "."]).classic)
        self.assertTrue(parse_cli_args(["--classic"]).classic)

    def test_slash_command_data_covers_core_commands(self):
        names = {c[0] for c in SLASH_COMMANDS}
        for expected in ("help", "status", "mode", "details", "usage", "undo", "diff", "exit"):
            self.assertIn(expected, names)


if __name__ == "__main__":
    unittest.main()
