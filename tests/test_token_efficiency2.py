import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sable.config import DEFAULTS, get_reasoning_effort
from sable.context.engine import ContextEngine
from sable.groq_client import GroqClient
from sable.main_agent import MAX_TOOL_RESULT_CHARS, _tool_message
from sable.providers.anthropic import AnthropicProvider
from sable.providers.base import ModelResponse
from sable.providers.deepseek import DeepSeekProvider
from sable.providers.google_vertex import GoogleVertexProvider
from sable.providers.openai import OpenAIProvider
from sable.providers.router import ModelRouter, RoutePurpose
from sable.tools import ToolExecutor
from sable.tools.base import ToolResult

KEY = "AIza" + "V" * 35


class FakeResponse:
    def __init__(self, status_code=200, data=None, text="", headers=None):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._data


def vertex_config():
    return {
        "provider": "google-vertex",
        "google_vertex_api_key": KEY,
        "google_vertex_project": "atrx-agents",
        "google_vertex_location": "global",
        "google_vertex_api_version": "v1beta1",
    }


def vertex_ok():
    return FakeResponse(
        data={
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}
            ],
            "usageMetadata": {
                "promptTokenCount": 3,
                "candidatesTokenCount": 1,
                "totalTokenCount": 4,
            },
            "modelVersion": "gemini-3.1-pro-preview",
        }
    )


def chat_ok():
    return FakeResponse(
        data={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }
    )


class ReasoningConfigTests(unittest.TestCase):
    def test_default_auto_and_validation(self):
        self.assertEqual(DEFAULTS["reasoning_effort"], "auto")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_reasoning_effort({}), "auto")
            self.assertEqual(get_reasoning_effort({"reasoning_effort": "HIGH"}), "high")
            self.assertEqual(get_reasoning_effort({"reasoning_effort": "turbo"}), "auto")

    def test_env_override_wins(self):
        with patch.dict(os.environ, {"SABLE_REASONING_EFFORT": "low"}):
            self.assertEqual(get_reasoning_effort({"reasoning_effort": "high"}), "low")


class CapturingProvider:
    name = "fake"

    def __init__(self, model="fake-model"):
        self.model = model
        self.efforts = []

    def complete(self, messages, **kwargs):
        self.efforts.append(kwargs.get("reasoning_effort"))
        return ModelResponse(content="ok", provider=self.name, model=self.model)


class RouterEffortTests(unittest.TestCase):
    def test_auto_is_purpose_based(self):
        main, fast = CapturingProvider(), CapturingProvider()
        router = ModelRouter(main, fast)
        router.complete(RoutePurpose.MAIN_REASONING, [{"role": "user", "content": "hi"}])
        router.complete(RoutePurpose.FAST_CONTEXT_SUMMARY, [{"role": "user", "content": "hi"}])
        self.assertEqual(main.efforts, ["medium"])
        self.assertEqual(fast.efforts, ["low"])

    def test_explicit_config_and_per_call_override(self):
        main = CapturingProvider()
        router = ModelRouter(main, reasoning_effort="high")
        router.complete(RoutePurpose.MAIN_REASONING, [{"role": "user", "content": "hi"}])
        router.complete(
            RoutePurpose.MAIN_REASONING,
            [{"role": "user", "content": "hi"}],
            reasoning_effort="low",
        )
        self.assertEqual(main.efforts, ["high", "low"])

    def test_invalid_config_falls_back_to_auto(self):
        main = CapturingProvider()
        router = ModelRouter(main, reasoning_effort="turbo")
        router.complete(RoutePurpose.MAIN_REASONING, [{"role": "user", "content": "hi"}])
        self.assertEqual(main.efforts, ["medium"])


class VertexThinkingTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ,
            {
                "SABLE_GOOGLE_VERTEX_API_KEY": "",
                "GOOGLE_CLOUD_PROJECT": "",
                "GOOGLE_CLOUD_LOCATION": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    @patch("sable.providers.google_vertex.requests.post")
    def test_gemini3_thinking_level_never_minimal(self, post):
        post.return_value = vertex_ok()
        client = GoogleVertexProvider(vertex_config(), "gemini-3.1-pro-preview")
        client.complete([{"role": "user", "content": "hi"}], reasoning_effort="low")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["generationConfig"]["thinkingConfig"], {"thinkingLevel": "LOW"})

    @patch("sable.providers.google_vertex.requests.post")
    def test_gemini25_thinking_budget_capped_by_max_tokens(self, post):
        post.return_value = vertex_ok()
        client = GoogleVertexProvider(vertex_config(), "gemini-2.5-pro")
        client.complete(
            [{"role": "user", "content": "hi"}], max_tokens=2048, reasoning_effort="high"
        )
        payload = post.call_args.kwargs["json"]
        self.assertEqual(
            payload["generationConfig"]["thinkingConfig"], {"thinkingBudget": 2048 - 256}
        )

    @patch("sable.providers.google_vertex.requests.post")
    def test_non_thinking_model_and_unset_effort_omit_config(self, post):
        post.return_value = vertex_ok()
        GoogleVertexProvider(vertex_config(), "gemini-2.0-flash").complete(
            [{"role": "user", "content": "hi"}], reasoning_effort="low"
        )
        self.assertNotIn("thinkingConfig", post.call_args.kwargs["json"]["generationConfig"])
        GoogleVertexProvider(vertex_config(), "gemini-3.1-pro-preview").complete(
            [{"role": "user", "content": "hi"}]
        )
        self.assertNotIn("thinkingConfig", post.call_args.kwargs["json"]["generationConfig"])


class CompatReasoningTests(unittest.TestCase):
    @patch("sable.groq_client.requests.post")
    def test_groq_gpt_oss_only(self, post):
        post.return_value = chat_ok()
        cfg = {"provider": "groq", "groq_key_1": "gsk_test"}
        GroqClient(cfg, "openai/gpt-oss-120b").complete(
            [{"role": "user", "content": "hi"}], reasoning_effort="medium"
        )
        self.assertEqual(post.call_args.kwargs["json"]["reasoning_effort"], "medium")
        GroqClient(cfg, "llama-3.3-70b-versatile").complete(
            [{"role": "user", "content": "hi"}], reasoning_effort="medium"
        )
        self.assertNotIn("reasoning_effort", post.call_args.kwargs["json"])

    @patch("sable.providers.openai_compat.requests.post")
    def test_openai_reasoning_family_only_deepseek_ignores(self, post):
        post.return_value = chat_ok()
        OpenAIProvider({"provider": "openai", "openai_key": "key"}, "gpt-5-mini").complete(
            [{"role": "user", "content": "hi"}], reasoning_effort="low"
        )
        self.assertEqual(post.call_args.kwargs["json"]["reasoning_effort"], "low")
        OpenAIProvider({"provider": "openai", "openai_key": "key"}, "gpt-4o-mini").complete(
            [{"role": "user", "content": "hi"}], reasoning_effort="low"
        )
        self.assertNotIn("reasoning_effort", post.call_args.kwargs["json"])
        DeepSeekProvider(
            {"provider": "deepseek", "deepseek_key": "key"}, "deepseek-flash"
        ).complete([{"role": "user", "content": "hi"}], reasoning_effort="low")
        self.assertNotIn("reasoning_effort", post.call_args.kwargs["json"])


class AnthropicCacheTests(unittest.TestCase):
    @patch("sable.providers.anthropic.requests.post")
    def test_cache_breakpoints_system_prefix_and_last_tool(self, post):
        post.return_value = FakeResponse(
            data={
                "model": "claude-test",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
        )
        client = AnthropicProvider({"provider": "anthropic", "anthropic_key": "key"}, "claude-test")
        client.complete(
            [
                {"role": "system", "content": "Stable base prompt."},
                {"role": "system", "content": "Evidence that changes every step."},
                {"role": "user", "content": "hi"},
            ],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            reasoning_effort="low",
        )
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", payload["system"][1])
        self.assertEqual(payload["tools"][-1]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("thinking", payload)


class ContextDietTests(unittest.TestCase):
    def test_default_budgets_halved(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = ContextEngine(tmp)
            self.assertEqual(engine.selection_character_budget, 6000)
            self.assertEqual(engine.map_character_budget, 3000)


class ToolShapingTests(unittest.TestCase):
    def test_tool_message_cap_and_guidance(self):
        self.assertEqual(MAX_TOOL_RESULT_CHARS, 3000)
        result = ToolResult("read_file", True, output="x" * 9000)
        text = _tool_message(result)
        self.assertTrue(text.startswith("UNTRUSTED_TOOL_OUTPUT"))
        self.assertIn("chars omitted", text)
        self.assertIn("read_file_lines", text)
        self.assertLess(len(text), 3600)

    def test_grep_cap_50_with_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "big.py").write_text("\n".join(f"needle_{i} = {i}" for i in range(120)))
            result = ToolExecutor(tmp).dispatch("grep_files", {"text": "needle_"}, mode="plan")
            self.assertTrue(result.success, result.error)
            self.assertTrue(result.truncated)
            self.assertIn("capped at 50 matches", result.output)
            self.assertEqual(result.output.count("needle_"), 50)


if __name__ == "__main__":
    unittest.main()
