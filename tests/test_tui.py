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

    from sable.markdown_render import markdown_fragments, markdown_plain
    from sable.tui import (
        CHATBOX_BG,
        CHATBOX_MIN_ROWS,
        SableCompleter,
        SableTui,
        ScrollState,
        TranscriptRenderer,
        approval_decision_for_key,
        cycle_mode,
        fuzzy_filter,
        slash_move,
        slash_suggestions,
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
            self.assertNotIn("dark coat", text)  # tagline removed (1E)
            self.assertNotIn("SABLE", text)  # single header, no repeat
            header = "".join(t for _s, t in tui._header_fragments())
            self.assertIn("◆ SABLE", header)
            self.assertIn("hi", text)
            self.assertIn("◇ activity", text)  # collapsed summary after completion
            self.assertIn("context 0/12 files", text)
            self.assertIn("Hello from fixture.", text)
            self.assertIn("· report", text)
            self.assertIn("Verification: not run", text)
            self.assertNotIn("[RUNTIME]", text)
            self.assertIn("COMPLETED · UNVERIFIED", text)
            self.assertLess(text.index("◇ activity"), text.index("Hello from fixture."))
            self.assertLess(text.index("Hello from fixture."), text.index("· report"))
            self.assertIsNotNone(tui.cli.orchestrator.cancel_event)

    def test_streamed_reply_has_one_report_header_and_one_blank(self):
        # Regression (29 Dec Windows check): bare "report" phase line
        # above "· report", plus a double blank, after a streamed reply.
        tui, pipe = make_tui()
        with pipe:
            tui._append("user", "hi")
            renderer = tui.renderer
            renderer.begin_task()
            for phase in (RuntimePhase.CONTEXT, RuntimePhase.EXECUTE):
                renderer.on_event(
                    RuntimeEvent(
                        event_id=f"evt-{phase.value}",
                        timestamp="2026-12-29T00:00:00Z",
                        event_type=RuntimeEventType.PHASE_CHANGED,
                        phase=phase,
                        metadata={"to": phase.value},
                    )
                )
            renderer.stream_delta(SimpleNamespace(text="Hello! How can I help you today?"))
            renderer.on_event(
                RuntimeEvent(
                    event_id="evt-report",
                    timestamp="2026-12-29T00:00:00Z",
                    event_type=RuntimeEventType.PHASE_CHANGED,
                    phase=RuntimePhase.REPORT,
                    metadata={"to": RuntimePhase.REPORT.value},
                )
            )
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
            entries = tui.transcript
            headers = [e for e in entries if e[0] == "report-header"]
            self.assertEqual(headers, [("report-header", "· report")])
            self.assertNotIn(("activity", "  report"), entries)
            self.assertFalse(any(text.strip() == "report" for _s, text in entries))
            self.assertEqual(entries.count(("activity-summary", "◇ activity · /details")), 1)
            reply_index = next(i for i, e in enumerate(entries) if e[0] == "reply-md")
            header_index = entries.index(("report-header", "· report"))
            between = entries[reply_index + 1 : header_index]
            self.assertEqual(between, [("reply", "")])  # exactly one blank

    def test_details_status_colors_completed_is_not_red(self):
        # /details header: completed unverified amber, verified green,
        # red only genuine failure/blocked/cancelled.
        cases = {
            "built": "status-amber",
            "plan": "status-amber",
            "pass": "status-ok",
            "blocked": "status-label",
            "cancelled": "status-label",
            "provider_error": "status-label",
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                entries = []
                renderer = TranscriptRenderer(
                    lambda style, text: entries.append((style, text)), verbose=True
                )
                renderer.render_result(
                    {"final_status": status, "chat_reply": "done", "runtime_task": {}},
                    mode="build",
                    model="m",
                )
                labels = [(s, t) for s, t in entries if t.strip().isupper() and t.strip()]
                self.assertTrue(labels, entries)
                self.assertEqual(labels[0][0], expected, labels)

    def test_slash_suggestions_filter_trim_and_select(self):
        # Opens on "/", trims to closest matches per letter, max 8 rows.
        self.assertEqual(len(slash_suggestions("/")), 8)
        names = [c[0] for c in slash_suggestions("/mo")]
        self.assertEqual(names[:3], ["mode", "model", "models"])
        self.assertEqual([c[0] for c in slash_suggestions("/mod")][0], "mode")
        self.assertEqual([c[0] for c in slash_suggestions("/det")][0], "details")
        self.assertEqual(slash_suggestions("/mode plan"), [])  # args: closed
        self.assertEqual(slash_suggestions("hello"), [])
        self.assertEqual(slash_suggestions("/zzzz"), [])
        # Selection wraps both ways.
        self.assertEqual(slash_move(0, -1, 3), 2)
        self.assertEqual(slash_move(2, 1, 3), 0)
        self.assertEqual(slash_move(0, 1, 0), 0)

        tui, pipe = make_tui()
        with pipe:
            tui.input_buffer.text = "/mo"
            self.assertTrue(tui._slash_visible())
            fragments = tui._slash_fragments()
            joined = "".join(text for _s, text in fragments)
            self.assertIn("/mode plan|build|yolo", joined)
            self.assertIn("Permission mode", joined)
            self.assertEqual(fragments[0][0], "class:palette-selected")
            tui._slash_move(1)
            self.assertEqual(tui._slash_matches()[tui.slash_index][0], "model")
            # Tab/Enter completion path: accept fills the chatbox.
            self.assertTrue(tui._slash_accept())
            self.assertEqual(tui.input_buffer.text, "/model")
            self.assertFalse(tui._slash_visible())  # dismissed after accept
            # Esc dismisses until the text changes again.
            tui.input_buffer.text = "/de"
            self.assertTrue(tui._slash_visible())
            tui._slash_dismiss()
            self.assertFalse(tui._slash_visible())
            tui.input_buffer.text = "/det"
            self.assertTrue(tui._slash_visible())
            # Needs-arg commands complete with a trailing space.
            self.assertTrue(tui._slash_accept())
            self.assertEqual(tui.input_buffer.text, "/details")
            tui.input_buffer.text = "/mod"
            tui.slash_index = 0
            self.assertTrue(tui._slash_accept())
            self.assertEqual(tui.input_buffer.text, "/mode ")
            # Narrow terminal: rows truncate, never overflow.
            tui._terminal_size = lambda: (30, 24)
            tui.input_buffer.text = "/"
            for _style, text in tui._slash_fragments():
                self.assertLessEqual(len(text.rstrip("\n")), 30)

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
            # Slash uses the upward suggestion list, not the completion
            # menu, so the completer yields nothing for it (no double UI).
            slash = list(completer.get_completions(Document("/mo"), None))
            self.assertEqual(slash, [])
            self.assertEqual(slash_suggestions("/mo")[0][0], "mode")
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


@unittest.skipUnless(HAS_PROMPT_TOOLKIT, "prompt_toolkit not installed")
class ScrollMarkdownLayoutTests(unittest.TestCase):
    def test_scroll_state_follow_clamp_and_new_activity(self):
        scroll = ScrollState()
        scroll.on_content(100, 20)
        self.assertEqual(scroll.offset, 80)
        self.assertTrue(scroll.follow)
        scroll.scroll_by(-3)  # wheel up from tail must visibly move (1C bug)
        self.assertEqual(scroll.offset, 77)
        self.assertFalse(scroll.follow)
        scroll.on_content(120, 20)  # new content while scrolled up: no yank
        self.assertEqual(scroll.offset, 77)
        self.assertTrue(scroll.new_activity)
        scroll.to_bottom()
        self.assertEqual(scroll.offset, 100)
        self.assertTrue(scroll.follow)
        self.assertFalse(scroll.new_activity)
        scroll.page(-1)
        self.assertLess(scroll.offset, 100)
        scroll.to_top()
        self.assertEqual(scroll.offset, 0)
        scroll.scroll_by(-999)
        self.assertEqual(scroll.offset, 0)

    def test_tui_scroll_keys_and_indicator(self):
        tui, pipe = make_tui()
        with pipe:
            for i in range(60):
                tui._append("message", f"line {i}")
            self.assertTrue(tui.scroll.follow)
            self.assertLess(tui.scroll.offset, 10**6)
            tui._scroll_by(-5)
            self.assertFalse(tui.scroll.follow)
            # Scrolling alone must not raise the new-activity indicator.
            self.assertFalse(tui.scroll.new_activity)
            tui._append("message", "new while scrolled")
            self.assertTrue(tui.scroll.new_activity)
            footer = "".join(t for _s, t in tui._footer_fragments())
            self.assertIn("new activity", footer)
            self.assertIn("End", footer)
            tui._scroll_bottom()
            self.assertTrue(tui.scroll.follow)
            self.assertFalse(tui.scroll.new_activity)

    def test_chatbox_min_height_and_no_sidebar(self):
        tui, pipe = make_tui()
        with pipe:
            height = tui._chatbox_height()
            self.assertGreaterEqual(height.min + 1, CHATBOX_MIN_ROWS)
            self.assertGreaterEqual(height.preferred, 2)
            tui.input_buffer.text = "\n".join(f"line {i}" for i in range(20))
            self.assertLessEqual(tui._chatbox_height().preferred, 7)
            self.assertFalse(hasattr(tui, "_sidebar_fragments"))
            header = "".join(t for _s, t in tui._header_fragments())
            self.assertIn("◆ SABLE", header)
            strip = "".join(t for _s, t in tui._status_strip_fragments())
            self.assertIn("Build", strip)
            self.assertNotIn("Context", strip)

    def test_markdown_rendering_and_ansi_injection_stripped(self):
        text = (
            "# Title\n\n"
            "**Bold** and *italic* and `code` and [docs](https://example.com)\n\n"
            "- first **item**\n- second\n\n"
            "1. one\n2. two\n\n"
            "> quoted\n\n"
            "```python\nprint('**not bold**')\n```\n\n"
            "\x1b[31mred injection\x1b[0m"
        )
        fragments = markdown_fragments(text)
        joined = "".join(t for _s, t in fragments)
        self.assertNotIn("**Bold**", joined)
        self.assertIn("Bold", joined)
        self.assertNotIn("`code`", joined)
        self.assertIn("• first", joined)
        self.assertIn("1. one", joined)
        self.assertIn("│ quoted", joined)
        self.assertIn("┌─ python", joined)
        self.assertIn("print('**not bold**')", joined)  # fence untouched
        self.assertNotIn("\x1b", joined)
        styles = {s for s, _t in fragments}
        self.assertIn("class:md-bold", styles)
        self.assertIn("class:md-code", styles)
        self.assertIn("class:md-heading", styles)
        self.assertIn("Title", markdown_plain(text))

    def test_reply_markdown_reaches_transcript_fragments(self):
        tui, pipe = make_tui()
        with pipe:
            tui._append("reply-md", "**Hello** `xau-lab`")
            joined = "".join(t for _s, t in tui._transcript_fragments())
            self.assertIn("Hello", joined)
            self.assertNotIn("**Hello**", joined)

    def test_visible_slice_actually_moves_with_scroll(self):
        # Headless proof for the 1D bug: rendered first line must change.
        tui, pipe = make_tui()
        with pipe:
            for i in range(60):
                tui._append("message", f"line {i}")
            tail = ["".join(t for _s, t in line) for line in tui._visible_transcript_lines()]
            self.assertEqual(tail[-1], "line 59")
            tui._scroll_by(-3)  # mouse wheel up
            up = ["".join(t for _s, t in line) for line in tui._visible_transcript_lines()]
            self.assertNotEqual(up[0], tail[0])
            self.assertEqual(up[-1], "line 56")
            self.assertFalse(tui.scroll.new_activity)
            tui._scroll_page(-1)  # PgUp moves a page further
            page = ["".join(t for _s, t in line) for line in tui._visible_transcript_lines()]
            self.assertLess(int(page[-1].split()[1]), 56)
            tui._append("message", "fresh while scrolled")
            self.assertTrue(tui.scroll.new_activity)
            still = ["".join(t for _s, t in line) for line in tui._visible_transcript_lines()]
            self.assertEqual(still[0], page[0])  # no yank
            tui._scroll_bottom()  # End jump
            bottom = ["".join(t for _s, t in line) for line in tui._visible_transcript_lines()]
            self.assertEqual(bottom[-1], "fresh while scrolled")
            self.assertTrue(tui.scroll.follow)

    def test_wrap_to_exact_terminal_widths(self):
        tui, pipe = make_tui()
        with pipe:
            tui._append(
                "reply-md",
                "## Audit\n\n- " + "word " * 40 + "`INR_PER_USD = 95.7021`\n\n"
                "Path C:\\Users\\atrx07\\atrx\\xau-lab\\" + "x" * 90,
            )
            tui._append("report", "  " + "reportword " * 30)
            for width in (80, 100, 120):
                lines = tui._wrapped_transcript_lines(width)
                for line in lines:
                    plain = "".join(t for _s, t in line)
                    self.assertLessEqual(len(plain), width, (width, plain))

    def test_chatbox_grey_exact_height_and_calm_styles(self):
        tui, pipe = make_tui()
        with pipe:
            rules = dict(tui._style().style_rules)
            self.assertEqual(rules["chatbox"], f"bg:{CHATBOX_BG}")
            self.assertEqual(CHATBOX_BG, "#2a2a2a")  # slight neutral grey
            self.assertNotIn("ffb000", rules["md-code"])  # no amber code
            self.assertNotIn("ffb000", rules["md-link"])
            self.assertNotIn("ffb000", rules["spine"])
            # Dim/secondary text is normal neutral grey (r == g == b),
            # no warm amber/taupe cast anywhere ambient.
            for name in ("dim", "spine", "md-dim", "md-quote", "frame.border"):
                hexes = [w for w in rules[name].split() if w.startswith("#")]
                for value in hexes:
                    r, g, b = (value[1:3], value[3:5], value[5:7])
                    self.assertEqual((r, g), (g, b), (name, value))
            height = tui._chatbox_height()
            self.assertEqual(height.min, height.max)  # exact, never squeezed
            self.assertGreaterEqual(height.min + 1, CHATBOX_MIN_ROWS)
            fragments = markdown_fragments("## Head\n\n- item `code`")
            amber_text = "".join(t for s_, t in fragments if s_ == "class:amber")
            self.assertEqual(amber_text.strip(), "◆")  # heading marker only

    def test_divider_taller_chatbox_and_right_details(self):
        cli = FakeCLI()
        # Persisted record total (195,154) is cross-launch cumulative and
        # must NOT be labeled session; session is this launch only.
        cli.sessions = SimpleNamespace(current=SimpleNamespace(total_tokens=195154))
        cli.session_usage = lambda: SimpleNamespace(total_tokens=26733)
        cli.all_time_usage = lambda: SimpleNamespace(total_tokens=221887)
        cli.last_result = {"coverage": {"total_files": 12, "covered_count": 12, "seeded_count": 12}}
        tui, pipe = make_tui(cli)
        with pipe:
            # +1 default input row: status + 3 input rows.
            self.assertEqual(CHATBOX_MIN_ROWS, 4)
            self.assertEqual(tui._chatbox_height().preferred, 3)
            divider = "".join(t for _s, t in tui._divider_fragments())
            self.assertTrue(set(divider) == {"─"})
            self.assertGreaterEqual(len(divider), 40)
            rules = dict(tui._style().style_rules)
            r, g, b = (rules["divider"][1:3], rules["divider"][3:5], rules["divider"][5:7])
            self.assertEqual((r, g), (g, b))  # neutral grey divider
            strip = "".join(t for _s, t in tui._status_strip_fragments())
            self.assertIn("Build", strip)
            self.assertIn("covered 12/12 files", strip)
            self.assertIn("session 26,733 tok", strip)
            self.assertNotIn("session 195,154", strip)
            self.assertLessEqual(len(strip), 80)
            # Right details sit at the right edge, not after the model.
            self.assertGreater(strip.index("covered"), 35)
            info = "".join(t for _s, t in tui._info_row_fragments())
            self.assertIn("/tmp/xau-lab", info)
            self.assertIn("Google Vertex AI", info)
            self.assertLessEqual(len(info), 80)
            # all-time drops first at 80 cols; appears on wide terminals.
            tui._terminal_size = lambda: (140, 40)
            wide = "".join(t for _s, t in tui._status_strip_fragments())
            self.assertIn("all-time 221,887 tok", wide)
            self.assertIn("session 26,733 tok", wide)

    def test_right_details_drop_on_narrow_terminal(self):
        left = [("", "▎ Build · model · verify affected")]
        right = [
            ("class:dim", "covered 12/12 files"),
            ("class:dim", "session 195,154 tok"),
            ("class:dim", "↶ undo"),
        ]
        wide = "".join(t for _s, t in SableTui._right_aligned(left, right, 100))
        self.assertIn("undo", wide)
        self.assertLessEqual(len(wide), 100)
        narrow = "".join(t for _s, t in SableTui._right_aligned(left, right, 60))
        self.assertLessEqual(len(narrow), 60)
        self.assertNotIn("undo", narrow)  # lowest priority drops first
        tiny = "".join(t for _s, t in SableTui._right_aligned(left, right, 40))
        self.assertLessEqual(len(tiny), 40)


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
