"""Bucket 2: context intent, seeding, coverage, status/report honesty."""

import io
import tempfile
import unittest
from pathlib import Path

from sable.context import ContextEngine, classify_context_intent
from sable.orchestrator import Orchestrator
from sable.presentation import PlainRenderer
from sable.runtime import RuntimeEvent, RuntimeEventType, RuntimePhase, runtime_outcome_line
from sable.tools import ToolExecutor, ToolResult


def make_xau_lab(root: Path) -> None:
    for index in range(6):
        (root / f"paper_challenge_v{index}.py").write_text(
            f"INR_PER_USD = 95.7021\nENGINE = {index}\n"
        )
        (root / f"paper_trades_v{index}.csv").write_text(
            "ts,realized_inr\n2026-12-01,10.5\n2026-12-02,-3.25\n"
        )


class IntentTests(unittest.TestCase):
    def test_broad_intents(self):
        for request in (
            "audit the full project",
            "audit this project and tell me what you think",
            "review the whole codebase",
            "give me a full audit",
            "read every file and summarize",
            "explain the entire repository",
            "project overview please",
        ):
            self.assertEqual(classify_context_intent(request).kind, "broad", request)

    def test_enumeration_intents(self):
        for request in (
            "for each of the 6 CSV files, give me the header row",
            "for each file, list its size",
            "list all files in the workspace",
        ):
            self.assertEqual(classify_context_intent(request).kind, "enumeration", request)

    def test_no_files_wins_over_broad(self):
        for request in (
            "without reading any files, explain momentum trading",
            "don't read files, just answer from memory",
            "do not open any files; audit the full project from memory",
        ):
            self.assertEqual(classify_context_intent(request).kind, "no_files", request)

    def test_narrow_requests_stay_normal(self):
        for request in (
            "hi",
            "audit the auth module",
            "explain this file",
            "fix the login bug in auth.py",
            "what does paper_challenge_v4_4.py do?",
        ):
            self.assertEqual(classify_context_intent(request).kind, "normal", request)


class SeedingTests(unittest.TestCase):
    def test_broad_audit_seeds_all_small_workspace_files_incl_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_xau_lab(root)
            selection = ContextEngine(root).select("audit the full project")
            self.assertEqual(selection.intent, "broad")
            self.assertEqual(len(selection.items), 12)
            self.assertEqual(selection.files_considered, 12)
            self.assertFalse(selection.coverage_partial)
            csv_items = [i for i in selection.items if i.path.endswith(".csv")]
            self.assertEqual(len(csv_items), 6)
            for item in csv_items:
                self.assertIn("header: ts,realized_inr", item.snippet)
                self.assertIn("data rows: 2", item.snippet)
            rendered = selection.render_for_prompt()
            self.assertIn("Coverage: all 12 workspace files are seeded", rendered)
            self.assertIn("paper_trades_v0.csv", rendered)

    def test_no_files_seeds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_xau_lab(root)
            selection = ContextEngine(root).select(
                "without reading any files, write about momentum trading"
            )
            self.assertEqual(selection.intent, "no_files")
            self.assertEqual(selection.items, [])
            rendered = selection.render_for_prompt()
            self.assertNotIn("paper_challenge", rendered)
            self.assertIn("without reading files", rendered)

    def test_broad_large_workspace_is_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(40):
                (root / f"module_{index}.py").write_text(f"VALUE = {index}\n")
            selection = ContextEngine(root).select("audit the full project")
            self.assertEqual(selection.intent, "broad")
            self.assertTrue(selection.coverage_partial)
            self.assertLess(len(selection.items), 40)
            self.assertIn("Coverage: PARTIAL", selection.render_for_prompt())

    def test_csv_content_is_searchable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "trades.csv").write_text("ts,realized_inr\n1,10\n")
            (root / "main.py").write_text("print('hi')\n")
            selection = ContextEngine(root).select("what is realized_inr?")
            self.assertIn("trades.csv", {item.path for item in selection.items})


class FakeMain:
    def __init__(self, tool_results, reply):
        self.tool_results = tool_results
        self.reply = reply

    def run(self, _message, mode="build", **_kwargs):
        return {
            "chat_reply": self.reply,
            "changes_summary": [],
            "tool_results": list(self.tool_results),
            "changed_files": [],
            "steps": 2,
            "model_calls": 2,
            "tool_calls": len(self.tool_results),
            "context_selection": {
                "intent": "broad",
                "files_considered": 12,
                "files_selected": 12,
                "coverage_partial": False,
                "all_files": [f"f{i}.py" for i in range(12)],
                "items": [{"path": f"f{i}.py", "reasons": ["seeded"]} for i in range(12)],
            },
        }


class FakeVerifier:
    def verify(self, changed_files, run_command=None, mode="build"):
        return {"status": "pass", "summary": "ok", "checks": []}


def make_orchestrator(root, store, tool_results, reply):
    executor = ToolExecutor(root, transaction_storage_dir=store)
    return Orchestrator(FakeMain(tool_results, reply), FakeVerifier(), executor, auto_commit=False)


AUDIT_REPLY = (
    "Here is a comprehensive audit of the project covering architecture, "
    "risk management, data logging, and code quality in detail."
)


class StatusHonestyTests(unittest.TestCase):
    def test_denied_optional_wc_recovered_not_blocked(self):
        tools = [
            ToolResult("read_file", True, output="x", target="f0.py"),
            ToolResult(
                "run_command",
                False,
                error="Generic executable 'wc' is not allow-listed in build mode.",
                approval_required=True,
                risk="blocked",
                security={"allowed": False},
                target="wc -l f0.py",
            ),
            ToolResult("read_file_lines", True, output="y", target="f1.py:1-10"),
        ]
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as store:
            result = make_orchestrator(root, store, tools, AUDIT_REPLY).handle(
                "audit the full project"
            )
            self.assertNotEqual(result["final_status"], "blocked")
            self.assertEqual(result["runtime_task"]["terminal_status"], "COMPLETED")
            failures = result["tool_failures"]
            self.assertEqual(len(failures), 1)
            self.assertTrue(failures[0]["denied"])
            self.assertTrue(failures[0]["recovered"])
            self.assertEqual(failures[0]["target"], "wc -l f0.py")
            self.assertNotIn("Policy:", result["chat_reply"])
            self.assertNotIn("git_push", result["chat_reply"])

    def test_required_action_denial_still_blocks(self):
        tools = [
            ToolResult(
                "delete_file",
                False,
                error="denied",
                approval_required=True,
                risk="high",
                target="protected.py",
            )
        ]
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as store:
            result = make_orchestrator(root, store, tools, AUDIT_REPLY).handle(
                "delete protected.py"
            )
            self.assertEqual(result["final_status"], "blocked")
            self.assertFalse(result["tool_failures"][0]["recovered"])

    def test_single_security_denial_without_work_still_blocks(self):
        tools = [ToolResult("run_shell", False, security={"allowed": False}, target="ls")]
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as store:
            result = make_orchestrator(root, store, tools, "done").handle("run ls")
            self.assertEqual(result["final_status"], "blocked")
            self.assertEqual(result["runtime_task"]["termination_reason"], "CAPABILITY_DENIED")

    def test_coverage_tracked_from_seeded_and_read(self):
        tools = [
            ToolResult("read_file", True, output="x", target="f0.py"),
            ToolResult("read_file_lines", True, output="y", target="f1.py:1-5"),
        ]
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as store:
            result = make_orchestrator(root, store, tools, AUDIT_REPLY).handle(
                "audit the full project"
            )
            coverage = result["coverage"]
            self.assertEqual(coverage["total_files"], 12)
            self.assertEqual(coverage["seeded_count"], 12)
            self.assertEqual(coverage["read_count"], 2)
            self.assertEqual(coverage["covered_count"], 12)
            self.assertFalse(coverage["partial"])
            self.assertEqual(coverage["unread_files"], [])

    def test_coverage_claim_mismatch_flagged(self):
        tools = [ToolResult("read_file", True, output="x", target="f0.py")]
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as store:
            orchestrator = make_orchestrator(
                root, store, tools, "I read all 12 files including every CSV."
            )
            # Seed only 1 of 12 for this case.
            orchestrator.main.run.__self__.tool_results = tools
            result = orchestrator.handle("audit the full project")
            # FakeMain seeds 12/12, so covered is full: no mismatch.
            self.assertFalse(result["coverage"]["claim_mismatch"])
            # Direct annotation with partial seeding flags the claim.
            partial = {
                "chat_reply": "I read all 12 files including every CSV.",
                "tool_results": tools,
                "context_selection": {
                    "intent": "broad",
                    "files_considered": 12,
                    "all_files": [f"f{i}.py" for i in range(12)],
                    "items": [{"path": "f0.py", "reasons": ["seeded"]}],
                },
            }
            Orchestrator._annotate_coverage(partial)
            self.assertTrue(partial["coverage"]["partial"])
            self.assertTrue(partial["coverage"]["claim_mismatch"])
            self.assertEqual(len(partial["coverage"]["unread_files"]), 11)


class ReportTrimTests(unittest.TestCase):
    def test_read_only_audit_has_no_policy_boilerplate(self):
        line = runtime_outcome_line(
            verification=None,
            git={"present": True, "branch": "main", "staged": []},
            mode="build",
            tool_results=[ToolResult("read_file", True, target="a.py")],
            changed_files=[],
        )
        self.assertNotIn("Policy:", line)
        self.assertNotIn("git_push", line)
        self.assertNotIn("no commit created", line)
        # Bucket 4: no verification section on read-only tasks.
        self.assertNotIn("Verification:", line)

    def test_git_denial_keeps_policy_line(self):
        line = runtime_outcome_line(
            verification=None,
            mode="build",
            tool_results=[ToolResult("git_push", False, error="denied")],
            changed_files=[],
        )
        self.assertIn("Policy:", line)

    def test_changed_files_keep_git_line(self):
        line = runtime_outcome_line(
            verification=None,
            git={"present": True, "branch": "main", "staged": []},
            mode="build",
            tool_results=[ToolResult("write_file", True, target="a.py")],
            changed_files=["a.py"],
        )
        self.assertIn("Git: no commit created", line)


class PresentationTests(unittest.TestCase):
    def render(self, result):
        stream, errors = io.StringIO(), io.StringIO()
        renderer = PlainRenderer(stream=stream, error_stream=errors, width=100)
        renderer.begin_task()
        renderer.render_result(result, mode="build", model="m")
        return stream.getvalue() + errors.getvalue()

    def test_activity_shows_context_names_and_tool_targets(self):
        stream, errors = io.StringIO(), io.StringIO()
        renderer = PlainRenderer(stream=stream, error_stream=errors, width=120)
        renderer.begin_task()
        renderer.on_event(
            RuntimeEvent(
                "e1",
                "2026-12-28T00:00:00Z",
                RuntimeEventType.CONTEXT_SELECTED,
                RuntimePhase.CONTEXT,
                metadata={
                    "files_selected": 12,
                    "files_considered": 12,
                    "items": [{"path": f"f{i}.py", "reasons": ["seeded"]} for i in range(12)],
                },
            )
        )
        renderer.on_event(
            RuntimeEvent(
                "e2",
                "2026-12-28T00:00:00Z",
                RuntimeEventType.TOOL_RESULT,
                RuntimePhase.EXECUTE,
                metadata={
                    "tool": "read_file",
                    "target": "paper_challenge_v4_4.py",
                    "success": True,
                },
            )
        )
        out = stream.getvalue() + errors.getvalue()
        self.assertIn("context 12/12 files: f0.py", out)
        self.assertIn("+6 more", out)
        self.assertIn("read_file paper_challenge_v4_4.py", out)

    def test_report_coverage_and_recovered_failure(self):
        result = {
            "final_status": "built",
            "chat_reply": AUDIT_REPLY,
            "changed_files": [],
            "tool_results": [
                ToolResult(
                    "run_command",
                    False,
                    error="Generic executable 'wc' is not allow-listed",
                    approval_required=True,
                    risk="blocked",
                    target="wc -l f0.py",
                )
            ],
            "tool_failures": [
                {
                    "tool": "run_command",
                    "target": "wc -l f0.py",
                    "denied": True,
                    "recovered": True,
                }
            ],
            "coverage": {
                "intent": "broad",
                "total_files": 12,
                "seeded_count": 12,
                "read_count": 6,
                "covered_count": 12,
                "partial": False,
                "claim_mismatch": False,
                "unread_files": [],
            },
            "runtime_task": {"duration_ms": 34600, "total_tokens": 23060},
        }
        out = self.render(result)
        self.assertIn("Coverage: seeded 12/12 · read 6/12 · covered 12/12", out)
        self.assertIn("run_command wc -l f0.py denied — recovered", out)
        self.assertNotIn("BLOCKED", out)
        self.assertIn("COMPLETED · UNVERIFIED", out)


class ToolTargetTests(unittest.TestCase):
    def test_dispatch_sets_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("x = 1\ny = 2\n")
            executor = ToolExecutor(tmp)
            self.assertEqual(executor.dispatch("read_file", {"path": "a.py"}).target, "a.py")
            self.assertEqual(
                executor.dispatch("read_file_lines", {"path": "a.py", "start": 1, "end": 2}).target,
                "a.py:1-2",
            )
            denied = executor.dispatch("run_command", {"argv": ["wc", "-l", "a.py"]})
            self.assertFalse(denied.success)
            self.assertEqual(denied.target, "wc -l a.py")


if __name__ == "__main__":
    unittest.main()
