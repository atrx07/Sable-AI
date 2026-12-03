"""AgentRouter OpenAI-compatible Chat Completions provider."""

from __future__ import annotations

import os
from typing import Any

import requests

from .config import AGENTROUTER_DEFAULT_BASE_URL, redact_secrets
from .providers.base import ModelCapabilities, ProviderError
from .providers.openai_compat import OpenAICompatibleProvider


class AgentRouterClient(OpenAICompatibleProvider):
    """Use AgentRouter through its OpenAI-compatible API surface."""

    name = "agentrouter"

    def __init__(self, cfg: dict, model: str, temperature: float = 0.2):
        super().__init__(cfg, model, temperature)
        self.base_url = str(
            os.environ.get("AGENTROUTER_BASE_URL")
            or cfg.get("agentrouter_base_url")
            or AGENTROUTER_DEFAULT_BASE_URL
        ).strip()

    def _headers(self) -> dict[str, str]:
        key = self._key()
        if not key:
            raise ProviderError(
                "No AgentRouter API key configured. Use /keys or AGENTROUTER_API_KEY.",
                provider=self.name,
                code="missing_key",
            )
        return {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "Sable-AI/2.0",
        }

    def capabilities(self, model: str | None = None) -> ModelCapabilities:
        # AgentRouter's catalogue changes independently of Sable, including the
        # capabilities of individual routed models. Unknown properties remain
        # None rather than pretending every model supports the same features.
        return ModelCapabilities(
            tool_calling=None,
            parallel_tool_calls=None,
            streaming=None,
            structured_output=None,
            context_window=None,
            reasoning=None,
        )

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            response = requests.post(
                self.chat_url,
                headers=self._headers(),
                json=payload,
                timeout=120,
            )
        except requests.RequestException as exc:
            raise ProviderError(
                f"AgentRouter network error: {redact_secrets(str(exc))}",
                provider=self.name,
                code="network_error",
                retryable=True,
            ) from exc

        if response.status_code == 200:
            try:
                data = response.json()
            except (ValueError, TypeError) as exc:
                raise ProviderError(
                    "AgentRouter returned a non-JSON response.",
                    provider=self.name,
                    code="invalid_response",
                ) from exc
            if not isinstance(data, dict):
                raise ProviderError(
                    "AgentRouter returned an invalid response.",
                    provider=self.name,
                    code="invalid_response",
                )
            return data

        body = redact_secrets(response.text[:500])
        if response.status_code in (401, 403):
            raise ProviderError(
                f"AgentRouter authentication/client rejection: {body or response.status_code}",
                provider=self.name,
                code="authentication",
            )
        if response.status_code == 402:
            raise ProviderError(
                f"AgentRouter quota or model allocation unavailable: {body or 'HTTP 402'}",
                provider=self.name,
                code="quota_unavailable",
                retryable=True,
            )
        if response.status_code == 429:
            retry_after = response.headers.get("retry-after", "")
            suffix = f" Retry after about {retry_after}s." if retry_after else ""
            raise ProviderError(
                f"AgentRouter rate limit reached.{suffix}",
                provider=self.name,
                code="rate_limited",
                retryable=True,
            )
        raise ProviderError(
            f"AgentRouter API error {response.status_code}: {body}",
            provider=self.name,
            code=f"http_{response.status_code}",
            retryable=response.status_code >= 500,
        )

    def list_models(self) -> list[str]:
        try:
            response = requests.get(self.models_url, headers=self._headers(), timeout=30)
        except requests.RequestException as exc:
            raise ProviderError(
                f"AgentRouter network error: {redact_secrets(str(exc))}",
                provider=self.name,
                code="network_error",
                retryable=True,
            ) from exc

        if response.status_code != 200:
            body = redact_secrets(response.text[:300])
            code = (
                "authentication"
                if response.status_code in (401, 403)
                else f"http_{response.status_code}"
            )
            raise ProviderError(
                f"Could not fetch AgentRouter models ({response.status_code}): {body}",
                provider=self.name,
                code=code,
                retryable=response.status_code in (402, 429) or response.status_code >= 500,
            )
        try:
            payload = response.json()
        except (ValueError, TypeError) as exc:
            raise ProviderError(
                "AgentRouter returned a non-JSON model catalogue.",
                provider=self.name,
                code="invalid_response",
            ) from exc
        data = payload.get("data", []) if isinstance(payload, dict) else None
        if not isinstance(data, list):
            raise ProviderError(
                "AgentRouter returned an invalid model catalogue.",
                provider=self.name,
                code="invalid_response",
            )
        return sorted(
            str(item.get("id")) for item in data if isinstance(item, dict) and item.get("id")
        )
