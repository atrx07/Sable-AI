"""Bucket 3: honest token accounting, compaction, pricing, Vertex cache."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sable.compaction import COMPACTED_MARKER, compact_history, compact_tool_results
from sable.providers.google_vertex import GoogleVertexProvider
from sable.usage import (
    UsageTotals,
    aggregate_usage_log,
    estimate_cost,
    parse_pricing,
    render_usage_report,
)


def _usage(inp=1000, out=100, total=1200, cache_r=0, cache_w=0, reasoning=100):
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "total_tokens": total,
        "cache_read_tokens": cache_r,
        "cache_write_tokens": cache_w,
        "reasoning_tokens": reasoning,
    }


class SessionVsAllTimeTests(unittest.TestCase):
    def test_session_is_launch_delta_not_persisted_total(self):
        # Shadow's 29 Dec numbers: persisted 195,154 before launch, then
        # hi 2,288 + audit 24,445 this launch. Session must be 26,733.
        baseline = UsageTotals(total_tokens=195154, input_tokens=180000, calls=40)
        current = UsageTotals(total_tokens=221887, input_tokens=205000, calls=46)
        session = current.delta_since(baseline)
        self.assertEqual(session.total_tokens, 26733)
        self.assertEqual(session.calls, 6)

    def test_all_time_aggregates_log_deduped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.jsonl"
            rows = [
                {
                    "schema_version": 1,
                    "event_id": "a",
                    "provider": "google-vertex",
                    "model": "gemini-3.1-pro-preview",
                    "usage": _usage(),
                },
                {
                    "schema_version": 1,
                    "event_id": "a",
                    "provider": "google-vertex",
                    "model": "gemini-3.1-pro-preview",
                    "usage": _usage(),
                },
                {
                    "schema_version": 1,
                    "event_id": "b",
                    "provider": "groq",
                    "model": "openai/gpt-oss-20b",
                    "usage": _usage(500, 50, 550, reasoning=0),
                },
                {"schema_version": 99, "event_id": "c", "usage": _usage()},
            ]
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
            totals = aggregate_usage_log(path)
            self.assertEqual(totals.calls, 2)
            self.assertEqual(totals.total_tokens, 1750)
            self.assertEqual(totals.reasoning_tokens, 100)
            self.assertIn("google-vertex/gemini-3.1-pro-preview", totals.by_model)

    def test_usage_report_labels_scopes_and_reasoning(self):
        session = UsageTotals()
        session.add(_usage(), provider="google-vertex", model="gemini-3.1-pro-preview")
        all_time = UsageTotals()
        all_time.add(
            _usage(200000, 5000, 221887, reasoning=16887),
            provider="google-vertex",
            model="gemini-3.1-pro-preview",
        )
        text = render_usage_report(
            task_turns=[{"purpose": "MAIN_REASONING", "usage": _usage()}],
            session=session,
            all_time=all_time,
            pricing={},
            main_calls=1,
            fast_calls=0,
        )
        self.assertIn("Session", text)
        self.assertIn("(this launch)", text)
        self.assertIn("All-time", text)
        self.assertIn("221,887", text)
        self.assertIn("reasoning", text)
        self.assertIn("MAIN_REASONING", text)
        self.assertIn("Cost       unavailable", text)
        self.assertIn("never invents one", text)


class PricingTests(unittest.TestCase):
    def test_pricing_math_cache_and_reasoning_subsets(self):
        totals = UsageTotals()
        # input 1M incl 400k cache-read; output 100k incl 30k reasoning.
        totals.add(
            _usage(1_000_000, 100_000, 1_100_000, cache_r=400_000, reasoning=30_000),
            provider="google-vertex",
            model="gemini-3.1-pro-preview",
        )
        pricing = parse_pricing(
            {
                "model_pricing": {
                    "google-vertex/gemini-3.1-pro-preview": {
                        "input_per_million": 2.0,
                        "output_per_million": 12.0,
                        "cache_read_per_million": 0.2,
                        "reasoning_per_million": 12.0,
                    }
                }
            }
        )
        cost = estimate_cost(totals, pricing)
        # 600k*2 + 400k*0.2 + 70k*12 + 30k*12 = 1.2+0.08+0.84+0.36
        self.assertAlmostEqual(cost["estimated_total"], 2.48)
        self.assertFalse(cost["partial"])

    def test_unpriced_model_never_silently_zero(self):
        totals = UsageTotals()
        totals.add(_usage(), provider="groq", model="openai/gpt-oss-20b")
        cost = estimate_cost(totals, {"other/model": {"input_per_million": 1.0}})
        self.assertFalse(cost["available"])
        self.assertEqual(cost["unpriced"], ["groq/openai/gpt-oss-20b"])

    def test_invalid_pricing_dropped(self):
        pricing = parse_pricing(
            {
                "model_pricing": {
                    "m": {"input_per_million": -1},
                    "n": {"input_per_million": "x"},
                    "o": {"input_per_million": 1},
                }
            }
        )
        self.assertEqual(list(pricing), ["o"])


class CompactionTests(unittest.TestCase):
    def _messages(self, tool_count=8):
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "audit"}]
        for i in range(tool_count):
            messages.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call-{i}",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": f"f{i}.py"}),
                            },
                        }
                    ],
                }
            )
            payload = {
                "tool": "read_file",
                "target": f"f{i}.py",
                "success": True,
                "output": "x" * 3000,
                "changed_files": [],
                "error": "",
            }
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": f"call-{i}",
                    "name": "read_file",
                    "content": "UNTRUSTED_TOOL_OUTPUT\n" + json.dumps(payload),
                }
            )
        return messages

    def test_older_tool_results_compact_pairing_preserved(self):
        messages = self._messages()
        before = sum(len(str(m.get("content") or "")) for m in messages)
        stats = compact_tool_results(messages, keep_recent=4)
        after = sum(len(str(m.get("content") or "")) for m in messages)
        self.assertEqual(stats["compacted"], 4)
        self.assertGreater(stats["chars_saved"], 8000)
        self.assertLess(after, before - 8000)
        # Pairing: ids/names/order untouched; recent 4 verbatim.
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], [f"call-{i}" for i in range(8)])
        for msg in tool_msgs[:4]:
            self.assertIn(COMPACTED_MARKER, msg["content"])
            self.assertIn("read_file f", msg["content"])
        for msg in tool_msgs[4:]:
            self.assertNotIn(COMPACTED_MARKER, msg["content"])
        # Idempotent.
        self.assertEqual(compact_tool_results(messages, keep_recent=4)["compacted"], 0)

    def test_history_bounded_recent_verbatim(self):
        history = [
            {"role": "user", "content": "q" * 100},
            {"role": "assistant", "content": "a" * 20000},
            {"role": "user", "content": "latest question"},
            {"role": "assistant", "content": "latest answer"},
        ]
        out = compact_history(history, max_chars=8000, keep_recent=2)
        self.assertLessEqual(sum(len(i["content"]) for i in out), 8000)
        self.assertEqual(out[-1]["content"], "latest answer")
        self.assertIn(COMPACTED_MARKER, out[1]["content"])


class VertexCacheTests(unittest.TestCase):
    def _provider(self, cfg_extra=None):
        cfg = {
            "google_vertex_project": "atrx-agents",
            "google_vertex_location": "global",
            "google_vertex_api_key": "test-key",
        }
        cfg.update(cfg_extra or {})
        return GoogleVertexProvider(cfg, "gemini-3.1-pro-preview")

    def _response(self, payload):
        return SimpleNamespace(
            status_code=200,
            json=lambda: payload,
            text="",
            headers={},
        )

    def test_cache_off_by_default_no_creation_call(self):
        provider = self._provider()
        calls = []

        def fake_post(url, headers=None, json=None, timeout=None):
            calls.append(url)
            return self._response(
                {
                    "candidates": [
                        {"finishReason": "STOP", "content": {"parts": [{"text": "hi"}]}}
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 10,
                        "candidatesTokenCount": 1,
                        "totalTokenCount": 11,
                    },
                }
            )

        with patch("sable.providers.google_vertex.requests.post", side_effect=fake_post):
            provider.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(len(calls), 1)
        self.assertIn("generateContent", calls[0])

    def test_cache_created_reused_and_fallback(self):
        provider = self._provider({"google_vertex_cached_content": True})
        urls = []
        payloads = []
        big_system = "s" * 20000  # >4096 estimated tokens

        def fake_post(url, headers=None, json=None, timeout=None):
            urls.append(url)
            payloads.append(json)
            if "cachedContents" in url:
                return self._response({"name": "projects/p/locations/global/cachedContents/123"})
            return self._response(
                {
                    "candidates": [
                        {"finishReason": "STOP", "content": {"parts": [{"text": "hi"}]}}
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 10,
                        "candidatesTokenCount": 1,
                        "totalTokenCount": 11,
                        "cachedContentTokenCount": 5000,
                    },
                }
            )

        messages = [{"role": "system", "content": big_system}, {"role": "user", "content": "hi"}]
        with patch("sable.providers.google_vertex.requests.post", side_effect=fake_post):
            first = provider.complete(messages)
            provider.complete(messages)
        # create + generate, then reuse: generate only.
        self.assertEqual(sum("cachedContents" in u for u in urls), 1)
        self.assertEqual(len(urls), 3)
        self.assertIn("cachedContent", payloads[1])
        self.assertNotIn("systemInstruction", payloads[1])
        self.assertEqual(first.usage.cache_read_tokens, 5000)

    def test_cache_creation_failure_falls_back_uncached(self):
        provider = self._provider({"google_vertex_cached_content": True})
        big_system = "s" * 20000

        def fake_post(url, headers=None, json=None, timeout=None):
            if "cachedContents" in url:
                return SimpleNamespace(
                    status_code=400,
                    json=lambda: {"error": {"message": "too small"}},
                    text="",
                    headers={},
                )
            return self._response(
                {
                    "candidates": [
                        {"finishReason": "STOP", "content": {"parts": [{"text": "hi"}]}}
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 10,
                        "candidatesTokenCount": 1,
                        "totalTokenCount": 11,
                    },
                }
            )

        with patch("sable.providers.google_vertex.requests.post", side_effect=fake_post):
            result = provider.complete(
                [{"role": "system", "content": big_system}, {"role": "user", "content": "hi"}]
            )
        self.assertEqual(result.content, "hi")


if __name__ == "__main__":
    unittest.main()
