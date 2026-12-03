"""Keyless Ollama inference through the loopback OpenAI-compatible API."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

import requests

from ..config import OLLAMA_DEFAULT_BASE_URL
from .base import ModelCapabilities, ProviderError
from .openai_compat import OpenAICompatibleProvider


def ollama_base_url(cfg: dict) -> str:
    raw = str(
        os.environ.get("SABLE_OLLAMA_BASE_URL")
        or cfg.get("ollama_base_url")
        or OLLAMA_DEFAULT_BASE_URL
    ).strip()
    message = "Ollama needs a loopback HTTP URL ending in /v1, such as " + OLLAMA_DEFAULT_BASE_URL
    try:
        url = urlsplit(raw)
        port = url.port
    except ValueError:
        raise ValueError(message) from None
    if (
        url.scheme != "http"
        or url.hostname not in {"localhost", "127.0.0.1", "::1"}
        or url.username is not None
        or "?" in raw
        or "#" in raw
        or url.path.rstrip("/") != "/v1"
        or port == 0
        or any(ord(char) < 33 or ord(char) == 127 for char in raw)
    ):
        raise ValueError(message)
    # Resolve the accepted hostnames ourselves so the request stays on loopback
    # even when a machine has an unusual hostname resolver configuration.
    host = "[::1]" if url.hostname == "::1" else "127.0.0.1"
    suffix = "" if port is None else f":{port}"
    return f"http://{host}{suffix}/v1"


class OllamaProvider(OpenAICompatibleProvider):
    name = "ollama"
    completion_timeout = 240
    network_error_hint = ". Start Ollama and check its configured loopback address."

    @property
    def base_url(self) -> str:
        try:
            return ollama_base_url(self.cfg)
        except ValueError as exc:
            raise ProviderError(str(exc), provider=self.name, code="invalid_configuration") from exc

    def _request(self, method: str, url: str, *, timeout: int, **kwargs) -> requests.Response:
        with requests.Session() as session:
            session.trust_env = False
            return session.request(
                method, url, timeout=(3.05, timeout), allow_redirects=False, **kwargs
            )

    def _post(self, payload: dict) -> dict:
        # Keep interactive tool turns bounded on local CPU inference.
        return super()._post({**payload, "reasoning_effort": "none"})

    def capabilities(self, model: str | None = None) -> ModelCapabilities:
        # Capabilities vary by installed model. Leave them unknown until proven.
        return ModelCapabilities()
