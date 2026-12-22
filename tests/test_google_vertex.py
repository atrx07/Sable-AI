import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from sable.config import (
    DEFAULTS,
    SUPPORTED_PROVIDERS,
    get_active_key,
    get_provider,
    get_provider_key,
    provider_label,
)
from sable.doctor import diagnose, render_text
from sable.groq_client import GroqClient
from sable.providers import ProviderError
from sable.providers.google_vertex import GoogleVertexProvider, google_vertex_settings

KEY = "AIza" + "V" * 35
ENV_KEYS = ("SABLE_GOOGLE_VERTEX_API_KEY", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION")


class FakeResponse:
    def __init__(self, status_code, data=None, text="", headers=None):
        self.status_code = status_code
        self._data = data if data is not None else {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._data


def config(**updates):
    value = {
        "provider": "google-vertex",
        "google_vertex_api_key": KEY,
        "google_vertex_project": "atrx-agents",
        "google_vertex_location": "global",
        "google_vertex_api_version": "v1beta1",
        "main_model": "gemini-3.1-pro-preview",
        "fast_model": "gemini-3.1-pro-preview",
    }
    value.update(updates)
    return value


def text_response(text="hello", **extra):
    data = {
        "candidates": [
            {"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}
        ],
        "usageMetadata": {
            "promptTokenCount": 11,
            "candidatesTokenCount": 7,
            "totalTokenCount": 18,
        },
        "modelVersion": "gemini-3.1-pro-preview",
    }
    data.update(extra)
    return FakeResponse(200, data=data)


class GoogleVertexProviderTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {key: "" for key in ENV_KEYS})
        env.start()
        self.addCleanup(env.stop)

    def test_registration_and_dispatch_without_becoming_default(self):
        self.assertIn("google-vertex", SUPPORTED_PROVIDERS)
        self.assertEqual(DEFAULTS["provider"], "groq")
        self.assertEqual(get_provider(config()), "google-vertex")
        self.assertEqual(provider_label("google-vertex"), "Google Vertex AI")
        client = GroqClient(config(), "gemini-3.1-pro-preview")
        self.assertIsInstance(client, GoogleVertexProvider)
        self.assertEqual(client.name, "google-vertex")

    @patch("sable.providers.google_vertex.requests.post")
    def test_project_global_endpoint_headers_and_body(self, post):
        post.return_value = text_response()
        result = GoogleVertexProvider(config(), "gemini-3.1-pro-preview", 0.3).complete(
            [
                {"role": "system", "content": "Be terse."},
                {"role": "system", "content": "Use tools."},
                {"role": "user", "content": "inspect"},
            ],
            max_tokens=321,
        )
        url = post.call_args.args[0]
        self.assertEqual(
            url,
            "https://aiplatform.googleapis.com/v1beta1/projects/atrx-agents"
            "/locations/global/publishers/google/models/"
            "gemini-3.1-pro-preview:generateContent",
        )
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(headers["x-goog-api-key"], KEY)
        self.assertEqual(headers["x-goog-user-project"], "atrx-agents")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(
            payload["systemInstruction"], {"parts": [{"text": "Be terse.\n\nUse tools."}]}
        )
        self.assertEqual(payload["contents"], [{"role": "user", "parts": [{"text": "inspect"}]}])
        self.assertEqual(payload["generationConfig"], {"temperature": 0.3, "maxOutputTokens": 321})
        self.assertEqual(result.content, "hello")
        self.assertEqual(result.provider, "google-vertex")
        self.assertEqual(result.finish_reason, "STOP")
        self.assertEqual(
            (result.usage.input_tokens, result.usage.output_tokens, result.usage.total_tokens),
            (11, 7, 18),
        )

    @patch("sable.providers.google_vertex.requests.post")
    def test_regional_endpoint_uses_regional_host(self, post):
        post.return_value = text_response()
        GoogleVertexProvider(
            config(google_vertex_location="us-central1"), "gemini-3.1-pro-preview"
        ).complete([{"role": "user", "content": "hi"}])
        self.assertTrue(
            post.call_args.args[0].startswith(
                "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/atrx-agents"
                "/locations/us-central1/"
            )
        )

    @patch("sable.providers.google_vertex.requests.post")
    def test_express_mode_has_no_project_scope_or_header(self, post):
        post.return_value = text_response()
        GoogleVertexProvider(config(google_vertex_project=""), "gemini-3.1-pro-preview").complete(
            [{"role": "user", "content": "hi"}]
        )
        self.assertEqual(
            post.call_args.args[0],
            "https://aiplatform.googleapis.com/v1beta1/publishers/google/models/"
            "gemini-3.1-pro-preview:generateContent",
        )
        self.assertNotIn("x-goog-user-project", post.call_args.kwargs["headers"])

    @patch("sable.providers.google_vertex.requests.post")
    def test_environment_overrides_config_at_use_time(self, post):
        post.return_value = text_response()
        env_key = "AIza" + "E" * 35
        with patch.dict(
            os.environ,
            {
                "SABLE_GOOGLE_VERTEX_API_KEY": env_key,
                "GOOGLE_CLOUD_PROJECT": "env-project",
                "GOOGLE_CLOUD_LOCATION": "europe-west4",
            },
        ):
            GoogleVertexProvider(config(), "gemini-3.1-pro-preview").complete(
                [{"role": "user", "content": "hi"}]
            )
            self.assertEqual(get_provider_key(config(), "google-vertex"), KEY)
        self.assertIn("/projects/env-project/locations/europe-west4/", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], env_key)
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-user-project"], "env-project")

    def test_missing_key_fails_before_network(self):
        provider = GoogleVertexProvider(config(google_vertex_api_key=""), "gemini-3.1-pro-preview")
        with (
            patch(
                "sable.providers.google_vertex.requests.post",
                side_effect=AssertionError("network must not be used"),
            ),
            self.assertRaises(ProviderError) as caught,
        ):
            provider.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(caught.exception.code, "missing_key")

    def test_invalid_segments_are_rejected(self):
        for updates, model in (
            ({"google_vertex_project": "../escape"}, "gemini-3.1-pro-preview"),
            ({"google_vertex_location": "global/../x"}, "gemini-3.1-pro-preview"),
            ({"google_vertex_api_version": "v1 beta"}, "gemini-3.1-pro-preview"),
            ({}, "models/gemini-3.1-pro-preview"),
            ({}, "gemini 3.1"),
        ):
            with self.subTest(updates=updates, model=model):
                provider = GoogleVertexProvider(config(**updates), model)
                with (
                    patch(
                        "sable.providers.google_vertex.requests.post",
                        side_effect=AssertionError("network must not be used"),
                    ),
                    self.assertRaises(ProviderError) as caught,
                ):
                    provider.complete([{"role": "user", "content": "hi"}])
                self.assertEqual(caught.exception.code, "invalid_configuration")
        with self.assertRaises(ValueError):
            google_vertex_settings(config(google_vertex_project="bad project"))

    @patch("sable.providers.google_vertex.requests.post")
    def test_tool_schema_conversion_strips_rejected_keys(self, post):
        post.return_value = text_response()
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "run_command",
                    "description": "Run a command.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "argv": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 1,
                            },
                            "timeout": {"type": "integer", "minimum": 1, "maximum": 600},
                        },
                        "required": ["argv"],
                        "additionalProperties": False,
                    },
                },
            }
        ]
        provider = GoogleVertexProvider(config(), "gemini-3.1-pro-preview")
        for choice, mode in (("auto", "AUTO"), ("none", "NONE"), ("required", "ANY")):
            with self.subTest(choice=choice):
                provider.complete(
                    [{"role": "user", "content": "run it"}], tools=tools, tool_choice=choice
                )
                payload = post.call_args.kwargs["json"]
                self.assertEqual(payload["toolConfig"], {"functionCallingConfig": {"mode": mode}})
                declaration = payload["tools"][0]["functionDeclarations"][0]
                self.assertEqual(declaration["name"], "run_command")
                self.assertEqual(
                    declaration["parameters"],
                    {
                        "type": "OBJECT",
                        "properties": {
                            "argv": {"type": "ARRAY", "items": {"type": "STRING"}},
                            "timeout": {"type": "INTEGER"},
                        },
                        "required": ["argv"],
                    },
                )

    @patch("sable.providers.google_vertex.requests.post")
    def test_function_call_and_thought_signature_round_trip(self, post):
        post.return_value = FakeResponse(
            200,
            data={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "hidden reasoning", "thought": True},
                                {
                                    "functionCall": {
                                        "name": "read_file",
                                        "args": {"path": "a.py"},
                                    },
                                    "thoughtSignature": "sig-abc",
                                },
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
            },
        )
        provider = GoogleVertexProvider(config(), "gemini-3.1-pro-preview")
        first = provider.complete([{"role": "user", "content": "read a.py"}])
        self.assertIsNone(first.content)
        self.assertEqual(len(first.tool_calls), 1)
        call = first.tool_calls[0]
        self.assertEqual(call.call_id, "vertex-call-1")
        self.assertEqual(call.name, "read_file")
        self.assertEqual(call.arguments, {"path": "a.py"})
        self.assertEqual(first.usage.total_tokens, 8)

        post.return_value = text_response("done")
        history = [
            {"role": "user", "content": "read a.py"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [call.to_message_dict()],
            },
            {"role": "tool", "tool_call_id": call.call_id, "content": "file body"},
        ]
        second = provider.complete(history)
        self.assertEqual(second.content, "done")
        contents = post.call_args.kwargs["json"]["contents"]
        model_parts = contents[1]["parts"]
        self.assertEqual(contents[1]["role"], "model")
        self.assertEqual(model_parts[0]["thoughtSignature"], "sig-abc")
        self.assertEqual(
            model_parts[0]["functionCall"], {"name": "read_file", "args": {"path": "a.py"}}
        )
        self.assertEqual(
            contents[2]["parts"][0]["functionResponse"],
            {"name": "read_file", "response": {"result": "file body"}},
        )

    @patch("sable.providers.google_vertex.requests.post")
    def test_usage_metadata_extras_and_non_dict_args(self, post):
        post.return_value = FakeResponse(
            200,
            data={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"functionCall": {"name": "echo", "args": "not-a-dict"}}]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 100,
                    "candidatesTokenCount": 10,
                    "totalTokenCount": 130,
                    "cachedContentTokenCount": 40,
                    "thoughtsTokenCount": 20,
                },
            },
        )
        result = GoogleVertexProvider(config(), "gemini-3.1-pro-preview").complete(
            [{"role": "user", "content": "echo"}]
        )
        self.assertIsNone(result.tool_calls[0].arguments)
        self.assertIn("object", result.tool_calls[0].parse_error)
        self.assertEqual(result.metadata, {"cached_content_tokens": 40, "thoughts_tokens": 20})
        self.assertEqual(result.usage.cache_read_tokens, 40)
        self.assertEqual(result.usage.reasoning_tokens, 20)

    @patch("sable.providers.google_vertex.requests.post")
    def test_blocked_and_empty_candidates(self, post):
        provider = GoogleVertexProvider(config(), "gemini-3.1-pro-preview")
        cases = (
            (
                {"promptFeedback": {"blockReason": "SAFETY"}},
                "content_blocked",
            ),
            (
                {"candidates": [{"content": {"parts": []}, "finishReason": "SAFETY"}]},
                "content_blocked",
            ),
            ({"candidates": []}, "invalid_response"),
        )
        for data, code in cases:
            with self.subTest(code=code):
                post.return_value = FakeResponse(200, data=data)
                with self.assertRaises(ProviderError) as caught:
                    provider.complete([{"role": "user", "content": "hi"}])
                self.assertEqual(caught.exception.code, code)

    @patch("sable.providers.google_vertex.requests.post")
    def test_error_mapping_never_leaks_the_key(self, post):
        provider = GoogleVertexProvider(config(), "gemini-3.1-pro-preview")
        cases = (
            (401, "authentication", False),
            (403, "authentication", False),
            (404, "model_not_found", False),
            (429, "rate_limited", True),
            (400, "http_400", False),
            (500, "http_500", True),
            (503, "http_503", True),
        )
        for status, code, retryable in cases:
            with self.subTest(status=status):
                post.return_value = FakeResponse(
                    status,
                    data={"error": {"message": f"boom {KEY}", "status": "X"}},
                    headers={"retry-after": "9"},
                )
                with self.assertRaises(ProviderError) as caught:
                    provider.complete([{"role": "user", "content": "hi"}])
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.retryable, retryable)
                self.assertNotIn(KEY, str(caught.exception))
                self.assertIn("boom", str(caught.exception))
        post.return_value = FakeResponse(404, data={"error": {"message": "not found"}})
        with self.assertRaises(ProviderError) as caught:
            provider.complete([{"role": "user", "content": "hi"}])
        self.assertIn("global", str(caught.exception))

    @patch("sable.providers.google_vertex.requests.post")
    def test_network_error_is_retryable_with_hint(self, post):
        post.side_effect = requests.ConnectionError("dns failed")
        provider = GoogleVertexProvider(config(), "gemini-3.1-pro-preview")
        with self.assertRaises(ProviderError) as caught:
            provider.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(caught.exception.code, "network_error")
        self.assertTrue(caught.exception.retryable)
        self.assertIn("aiplatform.googleapis.com", str(caught.exception))

    def test_list_models_is_curated_and_offline(self):
        provider = GoogleVertexProvider(config(), "gemini-3.1-pro-preview")
        with patch(
            "sable.providers.google_vertex.requests.post",
            side_effect=AssertionError("network must not be used"),
        ):
            self.assertEqual(provider.list_models(), ["gemini-3.1-pro-preview"])
            other = GoogleVertexProvider(config(), "custom-model")
            self.assertEqual(other.list_models(), ["custom-model", "gemini-3.1-pro-preview"])

    def test_capabilities(self):
        provider = GoogleVertexProvider(config(), "gemini-3.1-pro-preview")
        caps = provider.capabilities()
        self.assertTrue(caps.tool_calling)
        self.assertTrue(caps.parallel_tool_calls)
        self.assertFalse(caps.streaming)
        self.assertEqual(caps.context_window, 1048576)
        self.assertTrue(caps.reasoning)
        other = provider.capabilities("some-other-model")
        self.assertIsNone(other.context_window)
        self.assertIsNone(other.reasoning)

    def test_active_key_resolution(self):
        self.assertEqual(get_active_key(config()), (KEY, 1))
        with patch.dict(os.environ, {"SABLE_GOOGLE_VERTEX_API_KEY": "AIza" + "E" * 35}):
            self.assertEqual(GoogleVertexProvider(config(), "m")._key(), "AIza" + "E" * 35)


class GoogleVertexDoctorTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {key: "" for key in ENV_KEYS})
        env.start()
        self.addCleanup(env.stop)

    def _diagnose(self, cfg):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as state:
            report = diagnose(root, config=dict(cfg, mode="plan"), config_dir=Path(state))
        return render_text(report)

    def test_doctor_reports_project_endpoint_offline(self):
        text = self._diagnose(config())
        self.assertIn("provider: Google Vertex AI (offline check only)", text)
        self.assertIn(
            "vertex endpoint: project atrx-agents · location global · api v1beta1 (offline check only)",
            text,
        )
        self.assertIn("API key: configured", text)
        self.assertNotIn(KEY, text)

    def test_doctor_reports_express_mode_and_missing_key(self):
        text = self._diagnose(config(google_vertex_project="", google_vertex_api_key=""))
        self.assertIn("vertex endpoint: express mode (no project)", text)
        self.assertIn("API key: not configured", text)

    def test_doctor_flags_invalid_vertex_config(self):
        text = self._diagnose(config(google_vertex_project="bad project"))
        self.assertIn("[FAIL] vertex endpoint:", text)


if __name__ == "__main__":
    unittest.main()
