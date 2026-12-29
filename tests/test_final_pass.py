"""Bucket 1 remainder: streaming/abort, patch dialect, help/model/diff."""

from __future__ import annotations

import json
import threading
import unittest
from unittest import mock

from sable.patches import PatchError, apply_file_patch, parse_unified_diff
from sable.providers.anthropic import AnthropicProvider
from sable.providers.base import ProviderCancelled, StreamDelta
from sable.providers.google_vertex import GoogleVertexProvider
from sable.providers.openai_compat import OpenAICompatibleProvider
from sable.providers.router import ModelRouter, RoutePurpose
from sable.ui import render_help


class FakeResponse:
    def __init__(self, lines, status_code=200, text=""):
        self._lines = lines
        self.status_code = status_code
        self.text = text
        self.closed = False
        self.headers = {}

    def iter_lines(self, decode_unicode=True):
        yield from self._lines

    def close(self):
        self.closed = True

    def json(self):
        return json.loads(self.text or "{}")


def sse(payloads):
    return [f"data: {json.dumps(p)}" for p in payloads] + ["data: [DONE]"]


class StreamingTests(unittest.TestCase):
    def test_openai_compat_sse_text_tools_usage(self):
        provider = OpenAICompatibleProvider({"openai_key": "k"}, "m")
        provider.name = "openai"
        provider.base_url = "https://example.invalid/v1"
        lines = sse(
            [
                {"model": "m", "choices": [{"delta": {"content": "Hel"}}]},
                {"choices": [{"delta": {"content": "lo"}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "c1",
                                        "function": {"name": "read_", "arguments": '{"pa'},
                                    }
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {"name": "file", "arguments": 'th":"a.py"}'},
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
                {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
            ]
        )
        deltas = []
        with mock.patch.object(provider, "_request", return_value=FakeResponse(lines)) as request:
            response = provider.complete(
                [{"role": "user", "content": "hi"}], on_delta=deltas.append
            )
        self.assertTrue(request.call_args.kwargs["stream"])
        self.assertTrue(request.call_args.kwargs["json"]["stream"])
        self.assertEqual([d.text for d in deltas], ["Hel", "lo"])
        self.assertEqual(response.content, "Hello")
        self.assertEqual(response.tool_calls[0].name, "read_file")
        self.assertEqual(response.tool_calls[0].arguments, {"path": "a.py"})
        self.assertEqual(response.usage.total_tokens, 15)

    def test_cancel_aborts_and_carries_partial_usage(self):
        provider = OpenAICompatibleProvider({"openai_key": "k"}, "m")
        provider.name = "openai"
        provider.base_url = "https://example.invalid/v1"
        cancel = threading.Event()
        lines = sse(
            [
                {"choices": [{"delta": {"content": "partial "}}]},
                {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 2}},
                {"choices": [{"delta": {"content": "never"}}]},
            ]
        )
        fake = FakeResponse(lines)
        seen = []

        def on_delta(event):
            seen.append(event.text)
            cancel.set()

        with mock.patch.object(provider, "_request", return_value=fake):
            with self.assertRaises(ProviderCancelled) as ctx:
                provider.complete(
                    [{"role": "user", "content": "hi"}],
                    on_delta=on_delta,
                    cancel_event=cancel,
                )
        self.assertTrue(fake.closed)
        self.assertEqual(ctx.exception.partial_content, "partial ")
        self.assertEqual(seen, ["partial "])

    def test_anthropic_sse(self):
        provider = AnthropicProvider({"anthropic_key": "k"}, "claude-x")
        lines = sse(
            [
                {
                    "type": "message_start",
                    "message": {"model": "claude-x", "usage": {"input_tokens": 9}},
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Hi"},
                },
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 3},
                },
            ]
        )
        deltas = []
        with mock.patch(
            "sable.providers.anthropic.requests.post", return_value=FakeResponse(lines)
        ):
            response = provider.complete(
                [{"role": "user", "content": "hi"}], on_delta=deltas.append
            )
        self.assertEqual(response.content, "Hi")
        self.assertEqual(response.usage.input_tokens, 9)
        self.assertEqual(response.usage.output_tokens, 3)

    def test_vertex_sse(self):
        provider = GoogleVertexProvider(
            {"google_vertex_api_key": "k", "google_vertex_project": "p"}, "gemini-3.1-pro-preview"
        )
        lines = sse(
            [
                {
                    "candidates": [{"content": {"parts": [{"text": "Hel"}]}}],
                    "usageMetadata": {"promptTokenCount": 5},
                },
                {
                    "candidates": [
                        {
                            "content": {"parts": [{"text": "lo"}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 5,
                        "candidatesTokenCount": 2,
                        "totalTokenCount": 7,
                    },
                },
            ]
        )
        deltas = []
        with mock.patch(
            "sable.providers.google_vertex.requests.post", return_value=FakeResponse(lines)
        ) as post:
            response = provider.complete(
                [{"role": "user", "content": "hi"}], on_delta=deltas.append
            )
        self.assertIn(":streamGenerateContent?alt=sse", post.call_args.args[0])
        self.assertEqual(response.content, "Hello")
        self.assertEqual(response.usage.total_tokens, 7)

    def test_router_fallback_when_streaming_unsupported(self):
        class Fake:
            name = "fake"
            model = "m"

            def __init__(self):
                self.calls = 0

            def complete(self, messages, **kwargs):
                self.calls += 1
                if kwargs.get("on_delta") is not None:
                    from sable.providers.base import ProviderError

                    raise ProviderError("no stream", provider="fake", code="streaming_unsupported")
                from sable.providers.base import ModelResponse

                return ModelResponse(content="ok", provider="fake", model="m")

        fake = Fake()
        router = ModelRouter(fake)
        response = router.complete(
            RoutePurpose.MAIN_REASONING,
            [{"role": "user", "content": "hi"}],
            on_delta=lambda e: None,
        )
        self.assertEqual(response.content, "ok")
        self.assertEqual(fake.calls, 2)
        self.assertIn("stream_fallback", response.metadata)

    def test_stream_delta_shape(self):
        self.assertEqual(
            StreamDelta(text="x", provider="p", model="m").to_dict(),
            {"type": "text_delta", "text": "x", "provider": "p", "model": "m"},
        )


class PatchDialectTests(unittest.TestCase):
    def test_update_add_delete(self):
        patches = parse_unified_diff(
            "*** Begin Patch\n"
            "*** Update File: a.txt\n@@\n one\n-two\n+TWO\n three\n"
            "*** Add File: b.txt\n+hello\n"
            "*** Delete File: c.txt\n"
            "*** End Patch\n"
        )
        self.assertEqual(apply_file_patch(patches[0], "one\ntwo\nthree\n"), "one\nTWO\nthree\n")
        self.assertEqual(apply_file_patch(patches[1], None), "hello\n")
        self.assertIsNone(apply_file_patch(patches[2], "gone\n"))

    def test_ambiguous_context_rejected(self):
        patches = parse_unified_diff(
            "*** Begin Patch\n*** Update File: a.txt\n@@\n-x\n+y\n*** End Patch\n"
        )
        with self.assertRaises(PatchError):
            apply_file_patch(patches[0], "x\nx\n")

    def test_missing_context_rejected(self):
        patches = parse_unified_diff(
            "*** Begin Patch\n*** Update File: a.txt\n@@\n-nope\n+y\n*** End Patch\n"
        )
        with self.assertRaises(PatchError):
            apply_file_patch(patches[0], "x\n")


class HelpTests(unittest.TestCase):
    def test_help_search_and_start_here(self):
        self.assertIn("Start here", render_help())
        self.assertIn("/model", render_help("model"))
        self.assertIn("No help matches", render_help("zzzznope"))
        self.assertIn("ctrl+c", render_help("ctrl+c").lower())


if __name__ == "__main__":
    unittest.main()
