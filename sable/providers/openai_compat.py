"""Shared OpenAI-compatible Chat Completions transport."""

from __future__ import annotations

import json
import time
from typing import Any

import requests

from ..config import get_provider_key, redact_secrets
from .base import (
    ModelCapabilities,
    ModelResponse,
    ModelToolCall,
    ModelUsage,
    ProviderCancelled,
    ProviderError,
    StreamDelta,
)


class OpenAICompatibleProvider:
    name = "openai-compatible"
    base_url = ""
    token_field = "max_tokens"
    completion_timeout = 120
    network_error_hint = ""

    def __init__(self, cfg: dict, model: str, temperature: float = 0.2):
        self.cfg = cfg
        self.model = model
        self.temperature = float(temperature)

    @property
    def chat_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/chat/completions"

    @property
    def models_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/models"

    def _key(self) -> str:
        return get_provider_key(self.cfg, self.name)

    def _headers(self) -> dict[str, str]:
        key = self._key()
        if not key:
            raise ProviderError(
                f"No {self.name} API key configured. Use /keys to add one.",
                provider=self.name,
                code="missing_key",
            )
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _request(self, method: str, url: str, *, timeout: int, **kwargs) -> requests.Response:
        send = requests.get if method == "GET" else requests.post
        return send(url, headers=self._headers(), timeout=timeout, **kwargs)

    @staticmethod
    def _normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        clean: list[dict[str, Any]] = []
        for raw in messages:
            role = str(raw.get("role", "user"))
            msg: dict[str, Any] = {"role": role}
            if role == "assistant" and raw.get("tool_calls"):
                msg["content"] = raw.get("content")
                msg["tool_calls"] = raw["tool_calls"]
            elif role == "tool":
                msg["tool_call_id"] = str(raw.get("tool_call_id", ""))
                if raw.get("name"):
                    msg["name"] = str(raw["name"])
                msg["content"] = redact_secrets(str(raw.get("content", "")))
            else:
                content = raw.get("content", "")
                if isinstance(content, (dict, list)):
                    content = json.dumps(content)
                msg["content"] = redact_secrets(str(content or ""))
            clean.append(msg)
        return clean

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            response = self._request(
                "POST", self.chat_url, json=payload, timeout=self.completion_timeout
            )
        except requests.RequestException as exc:
            raise ProviderError(
                f"{self.name} network error: {redact_secrets(str(exc))}{self.network_error_hint}",
                provider=self.name,
                code="network_error",
                retryable=True,
            ) from exc

        if response.status_code in (401, 403):
            raise ProviderError(
                f"{self.name} rejected the configured API key.",
                provider=self.name,
                code="authentication",
            )
        if response.status_code == 429:
            raise ProviderError(
                f"{self.name} rate limit reached.",
                provider=self.name,
                code="rate_limited",
                retryable=True,
            )
        if response.status_code != 200:
            body = redact_secrets(response.text[:500])
            raise ProviderError(
                f"{self.name} API error {response.status_code}: {body}",
                provider=self.name,
                code=f"http_{response.status_code}",
                retryable=response.status_code >= 500,
            )
        try:
            data = response.json()
        except (ValueError, TypeError) as exc:
            raise ProviderError(
                f"{self.name} returned a non-JSON response.",
                provider=self.name,
                code="invalid_response",
            ) from exc
        if not isinstance(data, dict):
            raise ProviderError(
                f"{self.name} returned an invalid response.",
                provider=self.name,
                code="invalid_response",
            )
        return data

    def _complete_stream(self, payload, *, on_delta, cancel_event, started):
        payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        if self.name == "ollama":
            payload.pop("stream_options", None)
            payload["reasoning_effort"] = "none"
        try:
            response = self._request(
                "POST", self.chat_url, json=payload, timeout=self.completion_timeout, stream=True
            )
        except requests.RequestException as exc:
            raise ProviderError(
                f"{self.name} network error: {redact_secrets(str(exc))}{self.network_error_hint}",
                provider=self.name,
                code="network_error",
                retryable=True,
            ) from exc
        text_parts: list[str] = []
        tool_acc: dict[int, dict] = {}
        usage = ModelUsage()
        finish = ""
        model = self.model

        def cancelled():
            return cancel_event is not None and cancel_event.is_set()

        try:
            if response.status_code != 200:
                body = redact_secrets(getattr(response, "text", "")[:500])
                code = (
                    "streaming_unsupported"
                    if response.status_code in (400, 404, 422)
                    else f"http_{response.status_code}"
                )
                if response.status_code in (401, 403):
                    code = "authentication"
                elif response.status_code == 429:
                    code = "rate_limited"
                raise ProviderError(
                    f"{self.name} API error {response.status_code}: {body}",
                    provider=self.name,
                    code=code,
                    retryable=response.status_code >= 500 or code == "rate_limited",
                )
            for raw_line in response.iter_lines(decode_unicode=True):
                if cancelled():
                    response.close()
                    raise ProviderCancelled(
                        provider=self.name,
                        model=model,
                        partial_content="".join(text_parts),
                        usage=usage,
                    )
                if not raw_line:
                    continue
                line = (
                    raw_line.strip()
                    if isinstance(raw_line, str)
                    else raw_line.decode("utf-8", "replace").strip()
                )
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line == "[DONE]":
                    break
                try:
                    data = json.loads(line)  # SSE JSON or Ollama NDJSON line
                except (ValueError, TypeError):
                    continue
                if not isinstance(data, dict):
                    continue
                model = str(data.get("model") or model)
                if isinstance(data.get("usage"), dict):
                    usage = ModelUsage.from_mapping(data["usage"])
                # Ollama native NDJSON shape
                msg = data.get("message") if isinstance(data.get("message"), dict) else None
                if msg is not None:
                    chunk = str(msg.get("content") or "")
                    if chunk:
                        text_parts.append(chunk)
                        if on_delta:
                            on_delta(StreamDelta(text=chunk, provider=self.name, model=model))
                    if data.get("done"):
                        finish = str(data.get("done_reason") or "stop")
                        usage = ModelUsage.from_mapping(
                            {
                                "prompt_tokens": data.get("prompt_eval_count", 0),
                                "completion_tokens": data.get("eval_count", 0),
                            }
                        )
                    continue
                for choice in data.get("choices") or []:
                    if not isinstance(choice, dict):
                        continue
                    finish = str(choice.get("finish_reason") or finish)
                    delta = choice.get("delta") or choice.get("message") or {}
                    chunk = delta.get("content") if isinstance(delta, dict) else None
                    if isinstance(chunk, str) and chunk:
                        text_parts.append(chunk)
                        if on_delta:
                            on_delta(StreamDelta(text=chunk, provider=self.name, model=model))
                    for call in (delta.get("tool_calls") or []) if isinstance(delta, dict) else []:
                        if not isinstance(call, dict):
                            continue
                        idx = int(call.get("index") or 0)
                        acc = tool_acc.setdefault(
                            idx,
                            {
                                "id": "",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        if call.get("id"):
                            acc["id"] = str(call["id"])
                        fn = call.get("function") or {}
                        if fn.get("name"):
                            acc["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            acc["function"]["arguments"] += str(fn["arguments"])
        except KeyboardInterrupt:
            try:
                response.close()
            except Exception:
                pass
            raise ProviderCancelled(
                provider=self.name, model=model, partial_content="".join(text_parts), usage=usage
            ) from None
        finally:
            try:
                response.close()
            except Exception:
                pass
        return ModelResponse(
            content="".join(text_parts) or None,
            tool_calls=[ModelToolCall.from_raw(tool_acc[k]) for k in sorted(tool_acc)],
            finish_reason=finish,
            usage=usage,
            provider=self.name,
            model=model,
            latency_ms=max(0, int((time.monotonic() - started) * 1000)),
            metadata={"streamed": True},
        )

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        on_delta=None,
        cancel_event=None,
    ) -> ModelResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": self._normalize_messages(messages),
            "temperature": self.temperature,
            self.token_field: int(max_tokens),
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice
        # reasoning_effort is only sent where the shape is verified:
        # OpenAI reasoning-model families. DeepSeek/AgentRouter shapes are
        # unverified and Ollama forces "none" in its _post, so both ignore
        # the parameter rather than risk a 400 on every call.
        if (
            reasoning_effort in {"low", "medium", "high"}
            and self.name == "openai"
            and self.model.lower().startswith(("o1", "o3", "o4", "gpt-5"))
        ):
            payload["reasoning_effort"] = reasoning_effort

        started = time.monotonic()
        if on_delta is not None:
            return self._complete_stream(
                payload, on_delta=on_delta, cancel_event=cancel_event, started=started
            )
        data = self._post(payload)
        latency_ms = max(0, int((time.monotonic() - started) * 1000))
        try:
            choice = data["choices"][0]
            message = choice["message"]
            content = message.get("content")
            calls = message.get("tool_calls") or []
            if (content is not None and not isinstance(content, str)) or not isinstance(
                calls, list
            ):
                raise TypeError("unexpected message field type")
            usage = ModelUsage.from_mapping(data.get("usage", {}))
        except (AttributeError, KeyError, IndexError, OverflowError, TypeError, ValueError) as exc:
            raise ProviderError(
                f"{self.name} returned an unexpected response shape.",
                provider=self.name,
                code="invalid_response",
            ) from exc

        return ModelResponse(
            content=content,
            tool_calls=[ModelToolCall.from_raw(call) for call in calls],
            finish_reason=str(choice.get("finish_reason", "")),
            usage=usage,
            provider=self.name,
            model=str(data.get("model") or self.model),
            latency_ms=latency_ms,
        )

    def list_models(self) -> list[str]:
        try:
            response = self._request("GET", self.models_url, timeout=30)
        except requests.RequestException as exc:
            raise ProviderError(
                f"{self.name} network error: {redact_secrets(str(exc))}{self.network_error_hint}",
                provider=self.name,
                code="network_error",
                retryable=True,
            ) from exc
        if response.status_code in (401, 403):
            raise ProviderError(
                f"{self.name} rejected the configured API key.",
                provider=self.name,
                code="authentication",
            )
        if response.status_code != 200:
            body = redact_secrets(response.text[:300])
            raise ProviderError(
                f"Could not fetch {self.name} models ({response.status_code}): {body}",
                provider=self.name,
                code=f"http_{response.status_code}",
                retryable=response.status_code >= 500,
            )
        try:
            data = response.json().get("data", [])
            if not isinstance(data, list):
                raise TypeError("expected a model list")
        except (AttributeError, ValueError, TypeError) as exc:
            raise ProviderError(
                f"{self.name} returned an invalid model catalogue.",
                provider=self.name,
                code="invalid_response",
            ) from exc
        return sorted(
            str(item.get("id")) for item in data if isinstance(item, dict) and item.get("id")
        )

    def capabilities(self, model: str | None = None) -> ModelCapabilities:
        return ModelCapabilities(
            tool_calling=True,
            parallel_tool_calls=True,
            streaming=True,
            structured_output=None,
            context_window=None,
            reasoning=None,
        )
