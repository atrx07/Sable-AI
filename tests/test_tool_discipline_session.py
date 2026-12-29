"""Buckets 4+5: tool discipline and session continuity."""

import json
import tempfile
import unittest
from pathlib import Path

from sable.main_agent import MainAgent, deterministic_plan
from sable.orchestrator import Orchestrator
from sable.runtime import runtime_outcome_line
from sable.security import PermissionPolicy
from sable.task_intent import classify_action_intent
from sable.text import plural
from sable.tools import ToolExecutor
from sable.verifier import Verifier


class IntentTests(unittest.TestCase):
    def test_read_only_questions_and_audits(self):
        for text in (
            "audit the full project and tell me what you think",
            "For each of the 6 CSV files, give me the header row and total PnL",
            "what does paper_challenge_v4_4.py do?",
            "explain how to fix the momentum logic",
            "how do I create a file in Python?",
        ):
            self.assertEqual(classify_action_intent(text).kind, "read_only", text)

    def test_explicit_mutation_wins(self):
        for text in (
            "create a file called plan-test.txt containing hello",
            "audit the project and fix the slippage bug",
            "do it",
            "please update the README",
        ):
            self.assertEqual(classify_action_intent(text).kind, "mutate", text)

    def test_neutral(self):
        self.assertEqual(classify_action_intent("hi").kind, "neutral")


class _WriteAttemptClient:
    """Tries to write a scratch script, then answers."""

    def __init__(self):
        self.calls = 0
        self.tool_names = []

    def complete(self, messages, **kwargs):
        self.calls += 1
        self.tool_names = [t["function"]["name"] for t in (kwargs.get("tools") or [])]
        if self.calls == 1:
            return {
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps(
                                {"path": "get_stats.py", "content": "print(1)"}
                            ),
                        },
                    }
                ],
            }
        return {"content": "The CSV has 5 rows.", "tool_calls": []}


class ReadOnlyEnforcementTests(unittest.TestCase):
    def test_question_in_build_mode_cannot_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "trades.csv").write_text("ts,pnl\nt1,1.5\n")
            client = _WriteAttemptClient()
            agent = MainAgent(client, ToolExecutor(tmp))
            result = agent.run("For each CSV file, give me the header and total PnL", mode="build")
            self.assertFalse(Path(tmp, "get_stats.py").exists())
            self.assertEqual(result["action_intent"]["kind"], "read_only")
            self.assertNotIn("write_file", client.tool_names)
            self.assertIn("data_stats", client.tool_names)
            denied = [r for r in result["tool_results"] if not r.success]
            self.assertTrue(any("Read-only task" in r.error for r in denied))

    def test_data_stats_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "trades.csv").write_text(
                "ts,realized_inr\n2026-01-01,-10.5\n2026-01-02,-3.25\n"
            )
            executor = ToolExecutor(tmp)
            result = executor.dispatch("data_stats", {"path": "trades.csv"}, mode="plan")
            self.assertTrue(result.success, result.error)
            payload = json.loads(result.output)
            self.assertEqual(payload["header"], ["ts", "realized_inr"])
            self.assertEqual(payload["data_rows"], 2)
            col = payload["columns"]["realized_inr"]
            self.assertEqual(col["sum"], -13.75)
            self.assertEqual(payload["columns"]["ts"]["first"], "2026-01-01")
            self.assertEqual(payload["columns"]["ts"]["last"], "2026-01-02")


class OsAwareTests(unittest.TestCase):
    def test_wc_on_windows_points_at_data_stats(self):
        allowed, reason = PermissionPolicy("build", platform_name="win32").validate(
            "run_command", {"argv": ["wc", "-l", "trades.csv"]}
        )
        self.assertFalse(allowed)
        self.assertIn("not available on Windows", reason)
        self.assertIn("data_stats", reason)

    def test_plan_denial_suggests_build_not_yolo(self):
        allowed, reason = PermissionPolicy("plan").validate("write_file", {"path": "a.txt"})
        self.assertFalse(allowed)
        self.assertIn("/mode build", reason)
        self.assertNotIn("yolo", reason)


class VerificationScopeTests(unittest.TestCase):
    def test_no_verification_section_for_read_only_or_txt(self):
        self.assertEqual(runtime_outcome_line(verification=None, changed_files=[]), "")
        self.assertEqual(
            runtime_outcome_line(
                verification={"overall_status": "SKIPPED"}, changed_files=["a.txt"]
            ),
            "",
        )

    def test_code_change_keeps_verification_line(self):
        line = runtime_outcome_line(verification=None, changed_files=["a.py"])
        self.assertIn("Verification: not run", line)


class _PlanExecClient:
    def __init__(self):
        self.calls = 0
        self.seen = []

    def complete(self, messages, **kwargs):
        self.calls += 1
        self.seen.append(list(messages))
        if self.calls == 1:
            return {
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": "plan-test.txt", "content": "hello"}),
                        },
                    }
                ],
            }
        return {"content": "Created plan-test.txt.", "tool_calls": []}


class PlanContinuityTests(unittest.TestCase):
    def test_deterministic_plan_no_model_call_then_do_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = _PlanExecClient()
            agent = MainAgent(client, ToolExecutor(tmp))
            planned = agent.run("Create a file called plan-test.txt containing hello", mode="plan")
            self.assertEqual(planned["model_calls"], 0)
            self.assertEqual(client.calls, 0)
            self.assertIn("Plan (stored", planned["chat_reply"])
            self.assertFalse(Path(tmp, "plan-test.txt").exists())
            self.assertEqual(planned["stored_plan"]["steps"][0]["path"], "plan-test.txt")

            done = agent.run("do it", mode="build")
            self.assertEqual(Path(tmp, "plan-test.txt").read_text(), "hello")
            self.assertIsNotNone(done["executed_plan"])
            history_text = json.dumps(agent.history)
            self.assertIn("[MODE EVENT]", history_text)
            self.assertIn("do not apologise", history_text)
            # The stored plan reached the model on execution.
            sent = json.dumps(client.seen[0])
            self.assertIn("[STORED PLAN", sent)

    def test_deterministic_plan_rejects_escape(self):
        self.assertIsNone(deterministic_plan("create a file called ../evil.txt"))


class UndoTests(unittest.TestCase):
    def test_undo_names_paths_and_preview(self):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as store:
            executor = ToolExecutor(tmp, transaction_storage_dir=store)
            executor.begin_transaction("test")
            self.assertTrue(executor.write_file("plan-test.txt", "hello").success)
            executor.finish_transaction("COMPLETED")
            preview = executor.undo_transaction(dry_run=True)
            self.assertIn("plan-test.txt", preview.output)
            self.assertIn("run /undo to apply", preview.output)
            self.assertTrue(Path(tmp, "plan-test.txt").exists())
            undone = executor.undo_transaction()
            self.assertIn("Restored 1 path: plan-test.txt", undone.output)
            self.assertIn("/undo --dry-run", undone.output)
            self.assertFalse(Path(tmp, "plan-test.txt").exists())


class ScratchCleanupTests(unittest.TestCase):
    def test_scratch_created_during_mutate_task_is_cleaned(self):
        class ScratchClient:
            def __init__(self):
                self.calls = 0

            def complete(self, messages, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps(
                                        {"path": "get_stats.py", "content": "print(1)"}
                                    ),
                                },
                            }
                        ],
                    }
                return {"content": "Done.", "tool_calls": []}

        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as store:
            executor = ToolExecutor(tmp, transaction_storage_dir=store)
            orchestrator = Orchestrator(
                MainAgent(ScratchClient(), executor),
                Verifier(executor),
                executor,
                auto_commit=False,
            )
            result = orchestrator.handle("fix the stats reporting", mode="build")
            self.assertFalse(Path(tmp, "get_stats.py").exists())
            self.assertEqual(result.get("scratch_cleaned"), ["get_stats.py"])


class PluralTests(unittest.TestCase):
    def test_plural(self):
        self.assertEqual(plural(1, "file"), "1 file")
        self.assertEqual(plural(2, "file"), "2 files")
        self.assertEqual(plural(1, "tool call"), "1 tool call")


if __name__ == "__main__":
    unittest.main()
