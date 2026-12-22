import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sable.config import resolve_config_dir
from sable.providers.anthropic import AnthropicProvider
from sable.providers.base import ModelUsage
from sable.runtime import (
    RuntimeEventType,
    RuntimePhase,
    RuntimeTask,
    TerminalStatus,
    TerminationReason,
)
from sable.sessions import SessionManager
from sable.sessions import manager as manager_module


class FakeResponse:
    def __init__(self, status_code, data=None, text="", headers=None):
        self.status_code = status_code
        self._data = data or {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._data


class ModelUsageMappingTests(unittest.TestCase):
    def test_anthropic_cache_buckets_and_total(self):
        usage = ModelUsage.from_mapping(
            {
                "input_tokens": 100,
                "output_tokens": 40,
                "cache_creation_input_tokens": 25,
                "cache_read_input_tokens": 60,
            }
        )
        self.assertEqual(usage.cache_read_tokens, 60)
        self.assertEqual(usage.cache_write_tokens, 25)
        # Anthropic input excludes cache buckets, so the derived total
        # adds them back in.
        self.assertEqual(usage.total_tokens, 225)

    def test_anthropic_cache_creation_ttl_split(self):
        usage = ModelUsage.from_mapping(
            {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 7,
                    "ephemeral_1h_input_tokens": 3,
                },
                "cache_read_input_tokens": 2,
            }
        )
        self.assertEqual(usage.cache_write_tokens, 10)
        self.assertEqual(usage.total_tokens, 27)

    def test_openai_compatible_details_are_subsets(self):
        usage = ModelUsage.from_mapping(
            {
                "prompt_tokens": 200,
                "completion_tokens": 80,
                "total_tokens": 280,
                "prompt_tokens_details": {"cached_tokens": 150},
                "completion_tokens_details": {"reasoning_tokens": 30},
            }
        )
        self.assertEqual(usage.cache_read_tokens, 150)
        self.assertEqual(usage.reasoning_tokens, 30)
        # Prompt/completion already include the subsets; total is as reported.
        self.assertEqual(usage.total_tokens, 280)

    def test_generic_aliases_and_to_dict_shape(self):
        usage = ModelUsage.from_mapping(
            {
                "input_tokens": 10,
                "output_tokens": 4,
                "cached_content_tokens": 6,
                "thoughts_tokens": 2,
            }
        )
        self.assertEqual(
            usage.to_dict(),
            {
                "input_tokens": 10,
                "output_tokens": 4,
                "total_tokens": 14,
                "cache_read_tokens": 6,
                "cache_write_tokens": 0,
                "reasoning_tokens": 2,
            },
        )

    def test_malformed_usage_values_become_zero(self):
        usage = ModelUsage.from_mapping(
            {"prompt_tokens": "many", "completion_tokens": None, "total_tokens": []}
        )
        self.assertEqual(usage, ModelUsage())


class AnthropicUsagePopulationTests(unittest.TestCase):
    @patch("sable.providers.anthropic.requests.post")
    def test_complete_populates_cache_buckets(self, post):
        post.return_value = FakeResponse(
            200,
            data={
                "content": [{"type": "text", "text": "done"}],
                "stop_reason": "end_turn",
                "model": "claude-test",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 40,
                    "cache_creation_input_tokens": 25,
                    "cache_read_input_tokens": 60,
                },
            },
        )
        provider = AnthropicProvider({"anthropic_key": "test-key"}, "claude-test")
        result = provider.complete([{"role": "user", "content": "inspect"}])
        self.assertEqual(result.usage.cache_read_tokens, 60)
        self.assertEqual(result.usage.cache_write_tokens, 25)
        self.assertEqual(result.usage.total_tokens, 225)


class SableHomeTests(unittest.TestCase):
    def test_unset_or_empty_uses_default_home(self):
        self.assertEqual(resolve_config_dir({}), Path.home() / ".sable")
        self.assertEqual(resolve_config_dir({"SABLE_HOME": "  "}), Path.home() / ".sable")

    def test_absolute_override_and_tilde_expansion(self):
        self.assertEqual(
            resolve_config_dir({"SABLE_HOME": "/tmp/sable-fixture"}),
            Path("/tmp/sable-fixture"),
        )
        self.assertEqual(
            resolve_config_dir({"SABLE_HOME": "~/sable-fixture"}),
            Path.home() / "sable-fixture",
        )

    def test_relative_or_control_char_override_is_rejected(self):
        with self.assertRaises(ValueError):
            resolve_config_dir({"SABLE_HOME": "relative/path"})
        with self.assertRaises(ValueError):
            resolve_config_dir({"SABLE_HOME": "/tmp/bad\npath"})


class UsageLogTests(unittest.TestCase):
    def make_task(self, workspace: str) -> RuntimeTask:
        task = RuntimeTask.create("inspect the secret repository layout", workspace)
        task.start()
        task.transition(RuntimePhase.CONTEXT, reason="test")
        task.transition(RuntimePhase.EXECUTE, reason="test")
        task.emit_event(
            RuntimeEventType.MODEL_RESPONSE,
            purpose="MAIN_REASONING",
            provider="anthropic",
            model="claude-test",
            finish_reason="end_turn",
            latency_ms=1234,
            usage={
                "input_tokens": 100,
                "output_tokens": 40,
                "total_tokens": 225,
                "cache_read_tokens": 60,
                "cache_write_tokens": 25,
                "reasoning_tokens": 0,
            },
            tool_calls=1,
        )
        task.emit_event(
            RuntimeEventType.MODEL_RESPONSE,
            purpose="FAST_CONTEXT_SUMMARY",
            provider="deterministic",
            model="deterministic",
            latency_ms=0,
            usage={"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        )
        task.transition(RuntimePhase.REPORT, reason="test_done")
        task.terminate(TerminalStatus.COMPLETED, TerminationReason.SUCCESS)
        return task

    def read_records(self, path: Path) -> list[dict]:
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_usage_log_shape_is_counts_only(self):
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as storage:
            manager = SessionManager(workspace, storage_dir=storage)
            manager.record_task(self.make_task(workspace))

            path = Path(storage) / "usage.jsonl"
            records = self.read_records(path)
            self.assertEqual(len(records), 2)
            first = records[0]
            self.assertEqual(
                set(first),
                {
                    "schema_version",
                    "timestamp",
                    "event_id",
                    "session_id",
                    "workspace_hash",
                    "provider",
                    "model",
                    "purpose",
                    "usage",
                    "latency_ms",
                },
            )
            self.assertEqual(first["schema_version"], 1)
            self.assertEqual(first["provider"], "anthropic")
            self.assertEqual(first["model"], "claude-test")
            self.assertEqual(first["purpose"], "MAIN_REASONING")
            self.assertEqual(first["latency_ms"], 1234)
            self.assertEqual(first["usage"]["cache_read_tokens"], 60)
            self.assertEqual(first["usage"]["cache_write_tokens"], 25)
            self.assertEqual(len(first["workspace_hash"]), 20)
            text = path.read_text(encoding="utf-8")
            self.assertNotIn(workspace, text)
            self.assertNotIn("secret repository", text)

    def test_re_record_does_not_double_write(self):
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as storage:
            manager = SessionManager(workspace, storage_dir=storage)
            task = self.make_task(workspace)
            manager.record_task(task)
            manager.record_task(task)
            path = Path(storage) / "usage.jsonl"
            self.assertEqual(len(self.read_records(path)), 2)

            # A fresh manager (new process) seeds dedup state from disk.
            reloaded = SessionManager(workspace, storage_dir=storage)
            reloaded.record_task(task)
            self.assertEqual(len(self.read_records(path)), 2)

    def test_unwritable_usage_log_never_fails_record_task(self):
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as storage:
            blocker = Path(storage) / "usage-as-dir"
            blocker.mkdir()
            manager = SessionManager(workspace, storage_dir=storage, usage_log_path=blocker)
            manager.record_task(self.make_task(workspace))
            self.assertIsNotNone(manager.current)
            self.assertEqual(manager.current.total_model_calls, 0)

    def test_explicit_usage_log_path_override(self):
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as storage:
            target = Path(storage) / "nested" / "counts.jsonl"
            manager = SessionManager(workspace, storage_dir=storage, usage_log_path=target)
            manager.record_task(self.make_task(workspace))
            self.assertEqual(len(self.read_records(target)), 2)
            self.assertFalse((Path(storage) / "usage.jsonl").exists())

    def test_default_layout_puts_usage_log_at_config_root(self):
        with tempfile.TemporaryDirectory() as workspace, tempfile.TemporaryDirectory() as home:
            with patch.object(manager_module, "CONFIG_DIR", Path(home)):
                manager = SessionManager(workspace)
                manager.record_task(self.make_task(workspace))
            self.assertTrue((Path(home) / "usage.jsonl").exists())
            self.assertEqual(len(self.read_records(Path(home) / "usage.jsonl")), 2)
            self.assertTrue((Path(home) / "sessions").is_dir())


if __name__ == "__main__":
    unittest.main()
