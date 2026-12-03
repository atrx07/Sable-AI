import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from sable.cli_app import run_cli
from sable.config import DEFAULTS
from sable.groq_client import GroqClient
from sable.providers import ProviderError
from sable.providers.ollama import OllamaProvider, ollama_base_url


class LocalModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(size))
        self.server.requests.append((self.path, self.headers.get("Authorization"), payload))
        message = {"content": "Fixture completed."}
        if payload.get("tools") and not any(m["role"] == "tool" for m in payload["messages"]):
            message = {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-fixture",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({"path": "result.txt", "content": "local\n"}),
                        },
                    }
                ],
            }
        body = json.dumps({"model": "local-fixture", "choices": [{"message": message}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class OllamaTests(unittest.TestCase):
    def setUp(self):
        endpoint = patch.dict(os.environ, {"SABLE_OLLAMA_BASE_URL": ""})
        endpoint.start()
        self.addCleanup(endpoint.stop)

    def test_only_loopback_urls_are_accepted(self):
        self.assertEqual(ollama_base_url({}), "http://127.0.0.1:11434/v1")
        for address, expected in (
            ("http://localhost:1234/v1/", "http://127.0.0.1:1234/v1"),
            ("http://[::1]:1234/v1", "http://[::1]:1234/v1"),
        ):
            with self.subTest(address=address):
                self.assertEqual(ollama_base_url({"ollama_base_url": address}), expected)
        for address in ("https://remote.invalid/v1", "http://127.0.0.1:0/v1", "http://[::1"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                ollama_base_url({"ollama_base_url": address})

    def test_model_discovery_never_uses_hosted_credentials_proxies_or_redirects(self):
        provider = GroqClient({"provider": "ollama", "groq_key_1": "fixture-key"}, "local")
        self.assertIsInstance(provider, OllamaProvider)
        with patch("sable.providers.ollama.requests.Session") as new_session:
            session = new_session.return_value.__enter__.return_value
            session.request.return_value = Mock(
                status_code=200, json=Mock(return_value={"data": [{"id": "local"}]})
            )
            self.assertEqual(provider.list_models(), ["local"])
            self.assertFalse(session.trust_env)
            session.request.assert_called_once_with(
                "GET",
                "http://127.0.0.1:11434/v1/models",
                timeout=(3.05, 30),
                allow_redirects=False,
            )
            session.request.side_effect = requests.ConnectionError("fixture stopped")
            with self.assertRaisesRegex(ProviderError, "Start Ollama") as caught:
                provider.complete([{"role": "user", "content": "hello"}])
            self.assertEqual(caught.exception.code, "network_error")

    def test_malformed_completion_is_a_provider_error(self):
        provider = OllamaProvider({}, "local")
        with patch.object(provider, "_post", return_value={"choices": [{"message": None}]}):
            with self.assertRaises(ProviderError) as caught:
                provider.complete([{"role": "user", "content": "hello"}])
        self.assertEqual(caught.exception.code, "invalid_response")

    def test_keyless_one_shot_calls_tools_over_local_http(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), LocalModelHandler) as server:
            server.requests = []
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    cfg = {
                        **DEFAULTS,
                        "provider": "ollama",
                        "ollama_base_url": f"http://127.0.0.1:{server.server_port}/v1",
                        "main_model": "local-fixture",
                        "fast_model": "local-fixture",
                        "git_auto_commit": False,
                    }
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with (
                        patch("sable.cli.load_config", return_value=cfg),
                        patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1"}),
                    ):
                        status = run_cli(
                            [
                                "run",
                                "Write the fixture result",
                                str(root),
                                "--verify",
                                "off",
                                "--json",
                            ],
                            stdout=stdout,
                            stderr=stderr,
                            stdin_isatty=False,
                        )
                    self.assertEqual(status, 0, stderr.getvalue())
                    result = json.loads(stdout.getvalue())
                    self.assertEqual(result["provider"], "ollama")
                    self.assertEqual(result["main_model"], "local-fixture")
                    self.assertEqual(result["schema_version"], 1)
                    self.assertEqual(result["changed_files"], ["result.txt"])
                    self.assertEqual((root / "result.txt").read_text(), "local\n")
                    failed, diagnostics = io.StringIO(), io.StringIO()
                    with (
                        patch("sable.cli.load_config", return_value=cfg),
                        patch(
                            "requests.Session.request",
                            side_effect=requests.ConnectionError("offline fixture"),
                        ),
                    ):
                        status = run_cli(
                            ["run", "Read the fixture", str(root), "--json"],
                            stdout=failed,
                            stderr=diagnostics,
                            stdin_isatty=False,
                        )
                    self.assertEqual(status, 30, diagnostics.getvalue())
                    self.assertEqual(
                        json.loads(failed.getvalue())["exit_reason"], "PROVIDER_FAILURE"
                    )
                self.assertGreaterEqual(len(server.requests), 2)
                self.assertTrue(
                    all(
                        path == "/v1/chat/completions" and key is None
                        for path, key, _ in server.requests
                    )
                )
            finally:
                server.shutdown()
                worker.join()
