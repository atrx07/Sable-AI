"""Google Vertex AI provider through the generateContent REST API.

Two credential shapes are supported, and they bill differently:

- Standard Vertex API key with a configured project: requests go to the
  project-scoped endpoint and bill that Google Cloud project (including
  promotional credits attached to it).
- Express mode API key without a project: requests go to the unscoped
  endpoint. Express mode has a limited model catalogue and quotas, may not
  serve preview models, and does not bill a project the same way.

An AI Studio Gemini API key is neither of these and will not work here.
REST only: no Google SDK dependency is added for this provider.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any

import requests

from ..config import (
    GOOGLE_VERTEX_DEFAULT_API_VERSION,
    GOOGLE_VERTEX_DEFAULT_LOCATION,
    get_provider_key,
    redact_secrets,
)
from .base import (
    ModelCapabilities,
    ModelResponse,
    ModelToolCall,
    ModelUsage,
    ProviderCancelled,
    ProviderError,
    StreamDelta,
)

PROVIDER_ID = "google-vertex"
DISPLAY_NAME = "Google Vertex AI"

# Vertex has no simple API-key-only catalogue endpoint for publisher models,
# so discovery returns this curated list plus the configured model. It is a
# convenience for /models, not a guarantee of availability in a project.
CURATED_MODELS = ("gemini-3.1-pro-preview",)

# Project, location, API version, and model IDs become URL path segments.
# Restrict them to a conservative alphabet so a config value can never
# reshape the request path (same strictness as ollama_base_url).
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Gemini functionDeclarations accept an OpenAPI subset. Sable's schemas carry
# JSON-schema keys Gemini rejects (additionalProperties, minimum, minItems,
# ...), so conversion keeps an allowlist and uppercases type names.
_SCHEMA_KEYS = {"type", "description", "properties", "required", "items", "enum", "format"}

_BLOCKED_FINISH_REASONS = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}


@dataclass(frozen=True)
class GoogleVertexSettings:
    project: str
    location: str
    api_version: str

    @property
    def express(self) -> bool:
        return not self.project

    @property
    def host(self) -> str:
        if self.express or self.location == "global":
            return "aiplatform.googleapis.com"
        return f"{self.location}-aiplatform.googleapis.com"

    def generate_content_url(self, model: str) -> str:
        _validate_segment("model", model)
        base = f"https://{self.host}/{self.api_version}"
        if self.express:
            return f"{base}/publishers/google/models/{model}:generateContent"
        return (
            f"{base}/projects/{self.project}/locations/{self.location}"
            f"/publishers/google/models/{model}:generateContent"
        )

    def stream_generate_content_url(self, model: str) -> str:
        return (
            self.generate_content_url(model).replace(":generateContent", ":streamGenerateContent")
            + "?alt=sse"
        )

    def cached_contents_url(self) -> str:
        return (
            f"https://{self.host}/{self.api_version}/projects/{self.project}"
            f"/locations/{self.location}/cachedContents"
        )

    def describe(self) -> str:
        if self.express:
            return f"express mode (no project) · api {self.api_version}"
        return f"project {self.project} · location {self.location} · api {self.api_version}"


def _validate_segment(label: str, value: str) -> str:
    if not _SEGMENT_RE.match(value or ""):
        raise ValueError(
            f"Google Vertex AI {label} {value!r} is invalid; use only letters, "
            "digits, dots, underscores, and hyphens."
        )
    return value


def google_vertex_settings(cfg: dict) -> GoogleVertexSettings:
    """Resolve project/location/API version at use time; env wins over config."""
    project = str(os.environ.get("GOOGLE_CLOUD_PROJECT") or cfg.get("google_vertex_project") or "")
    project = project.strip()
    location = str(
        os.environ.get("GOOGLE_CLOUD_LOCATION")
        or cfg.get("google_vertex_location")
        or GOOGLE_VERTEX_DEFAULT_LOCATION
    ).strip()
    api_version = str(
        cfg.get("google_vertex_api_version") or GOOGLE_VERTEX_DEFAULT_API_VERSION
    ).strip()
    if project:
        _validate_segment("project", project)
    _validate_segment("location", location)
    _validate_segment("api_version", api_version)
    return GoogleVertexSettings(project=project, location=location, api_version=api_version)


class GoogleVertexProvider:
    """Vertex AI adapter; generateContent + SSE streamGenerateContent.

    Live-verified 2026-12-22 on gemini-3.1-pro-preview (standard
    project key, global location).
    """

    name = PROVIDER_ID
    display_name = DISPLAY_NAME

    def __init__(self, cfg: dict, model: str, temperature: float = 0.2):
        self.cfg = cfg
        self.model = model
        self.temperature = float(temperature)
        # Gemini 3 returns a thoughtSignature on functionCall parts and
        # requires it echoed back in later turns. Sable's ModelToolCall has
        # no signature field, so signatures are cached per provider instance
        # keyed by the generated call ID. Limitation: a resumed session (new
        # provider instance) loses the cache, and replaying old tool calls to
        # a Gemini 3 model may then be rejected by the API.
        self._thought_signatures: dict[str, str] = {}
        self._call_counter = 0
        # Explicit cachedContent (opt-in, default off): name + expiry for
        # the stable system+tools prefix, keyed by content hash so a
        # workspace/model/mode change creates a fresh cache instead of
        # silently reusing a stale prefix.
        self._cache_name: str = ""
        self._cache_key: str = ""
        self._cache_expires_at: float = 0.0
        self._cache_failed_until: float = 0.0

    def _key(self) -> str:
        # Environment wins at use time and is never persisted (ollama/agentrouter
        # precedent); the configured /keys value is the fallback.
        return str(os.environ.get("SABLE_GOOGLE_VERTEX_API_KEY") or "") or get_provider_key(
            self.cfg, self.name
        )

    def _settings(self) -> GoogleVertexSettings:
        try:
            return google_vertex_settings(self.cfg)
        except ValueError as exc:
            raise ProviderError(str(exc), provider=self.name, code="invalid_configuration") from exc

    def _headers(self, settings: GoogleVertexSettings) -> dict[str, str]:
        key = self._key()
        if not key:
            raise ProviderError(
                "No Google Vertex AI API key configured. Use /keys or SABLE_GOOGLE_VERTEX_API_KEY.",
                provider=self.name,
                code="missing_key",
            )
        headers = {"x-goog-api-key": key, "content-type": "application/json"}
        if settings.project:
            headers["x-goog-user-project"] = settings.project
        return headers

    @staticmethod
    def _tool_arguments(call: dict[str, Any]) -> dict[str, Any]:
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        raw = function.get("arguments", "{}")
        if isinstance(raw, dict):
            return raw
        try:
            parsed = json.loads(str(raw))
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _append_content(
        output: list[dict[str, Any]], role: str, parts: list[dict[str, Any]]
    ) -> None:
        if not parts:
            return
        if output and output[-1].get("role") == role:
            output[-1]["parts"].extend(parts)
            return
        output.append({"role": role, "parts": list(parts)})

    def _normalize_messages(
        self, messages: list[dict[str, Any]]
    ) -> tuple[str, list[dict[str, Any]]]:
        system_parts: list[str] = []
        output: list[dict[str, Any]] = []
        call_names: dict[str, str] = {}
        for raw in messages:
            role = str(raw.get("role", "user"))
            content = raw.get("content", "")
            if role == "system":
                if isinstance(content, (dict, list)):
                    content = json.dumps(content)
                system_parts.append(redact_secrets(str(content or "")))
                continue

            if role == "assistant":
                parts: list[dict[str, Any]] = []
                if content:
                    if isinstance(content, (dict, list)):
                        content = json.dumps(content)
                    parts.append({"text": redact_secrets(str(content))})
                for call in raw.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    function = call.get("function")
                    if not isinstance(function, dict):
                        continue
                    call_id = str(call.get("id", ""))
                    name = str(function.get("name", ""))
                    if call_id:
                        call_names[call_id] = name
                    part: dict[str, Any] = {
                        "functionCall": {"name": name, "args": self._tool_arguments(call)}
                    }
                    signature = self._thought_signatures.get(call_id)
                    if signature:
                        part["thoughtSignature"] = signature
                    parts.append(part)
                self._append_content(output, "model", parts)
                continue

            if role == "tool":
                name = str(raw.get("name") or call_names.get(str(raw.get("tool_call_id", "")), ""))
                part = {
                    "functionResponse": {
                        "name": name,
                        "response": {"result": redact_secrets(str(content or ""))},
                    }
                }
                self._append_content(output, "user", [part])
                continue

            if isinstance(content, (dict, list)):
                content = json.dumps(content)
            self._append_content(output, "user", [{"text": redact_secrets(str(content or ""))}])
        return "\n\n".join(part for part in system_parts if part), output

    @classmethod
    def _sanitize_schema(cls, value: Any) -> Any:
        if isinstance(value, dict):
            cleaned: dict[str, Any] = {}
            for key, item in value.items():
                if key not in _SCHEMA_KEYS:
                    continue
                if key == "type" and isinstance(item, str):
                    cleaned[key] = item.upper()
                elif key == "properties" and isinstance(item, dict):
                    cleaned[key] = {
                        str(name): cls._sanitize_schema(schema) for name, schema in item.items()
                    }
                elif key == "required" and isinstance(item, list):
                    cleaned[key] = [str(name) for name in item]
                else:
                    cleaned[key] = cls._sanitize_schema(item)
            return cleaned
        if isinstance(value, list):
            return [cls._sanitize_schema(item) for item in value]
        return value

    @classmethod
    def _normalize_tools(cls, tools: list[dict] | None) -> list[dict[str, Any]]:
        declarations: list[dict[str, Any]] = []
        for tool in tools or []:
            function = tool.get("function") if isinstance(tool, dict) else None
            if not isinstance(function, dict):
                continue
            parameters = function.get("parameters")
            declaration: dict[str, Any] = {
                "name": str(function.get("name", "")),
                "parameters": cls._sanitize_schema(parameters)
                if isinstance(parameters, dict)
                else {"type": "OBJECT", "properties": {}},
            }
            if function.get("description"):
                declaration["description"] = str(function["description"])
            declarations.append(declaration)
        return [{"functionDeclarations": declarations}] if declarations else []

    @staticmethod
    def _tool_config(tool_choice: str) -> dict[str, Any]:
        mode = {
            "auto": "AUTO",
            "none": "NONE",
            "required": "ANY",
            "any": "ANY",
        }.get(str(tool_choice or "auto").lower(), "AUTO")
        return {"functionCallingConfig": {"mode": mode}}

    def _error_detail(self, response: requests.Response) -> str:
        detail = ""
        try:
            payload = response.json()
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                detail = str(error.get("message") or "")
        if not detail:
            detail = response.text[:500]
        key = self._key()
        if key:
            detail = detail.replace(key, "[REDACTED]")
        return redact_secrets(detail)[:500]

    def _post(self, settings: GoogleVertexSettings, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            url = settings.generate_content_url(self.model)
        except ValueError as exc:
            raise ProviderError(str(exc), provider=self.name, code="invalid_configuration") from exc
        return self._post_url(settings, url, payload)

    def _post_url(
        self, settings: GoogleVertexSettings, url: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            response = requests.post(
                url,
                headers=self._headers(settings),
                json=payload,
                timeout=120,
            )
        except requests.RequestException as exc:
            raise ProviderError(
                f"Google Vertex AI network error: {redact_secrets(str(exc))}. "
                "Check network access to aiplatform.googleapis.com.",
                provider=self.name,
                code="network_error",
                retryable=True,
            ) from exc

        if response.status_code == 200:
            try:
                data = response.json()
            except (ValueError, TypeError) as exc:
                raise ProviderError(
                    "Google Vertex AI returned a non-JSON response.",
                    provider=self.name,
                    code="invalid_response",
                ) from exc
            if not isinstance(data, dict):
                raise ProviderError(
                    "Google Vertex AI returned an invalid response.",
                    provider=self.name,
                    code="invalid_response",
                )
            return data

        detail = self._error_detail(response)
        suffix = f": {detail}" if detail else ""
        if response.status_code in (401, 403):
            raise ProviderError(
                "Google Vertex AI rejected the configured API key or project access"
                f"{suffix}. Use a Vertex AI API key (not an AI Studio key) and "
                "check the configured project.",
                provider=self.name,
                code="authentication",
            )
        if response.status_code == 404:
            raise ProviderError(
                f"Google Vertex AI model not found{suffix}. Check the model ID, "
                "project, location, and API version; preview models such as "
                "gemini-3.1-pro-preview are served from the global location only.",
                provider=self.name,
                code="model_not_found",
            )
        if response.status_code == 429:
            retry_after = response.headers.get("retry-after", "")
            hint = f" Retry after about {retry_after}s." if retry_after else ""
            raise ProviderError(
                f"Google Vertex AI quota or rate limit reached{suffix}.{hint}",
                provider=self.name,
                code="rate_limited",
                retryable=True,
            )
        raise ProviderError(
            f"Google Vertex AI API error {response.status_code}{suffix}",
            provider=self.name,
            code=f"http_{response.status_code}",
            retryable=response.status_code >= 500,
        )

    def _thinking_config(self, reasoning_effort: str | None, max_tokens: int) -> dict | None:
        """Map effort to Vertex thinking controls, gated by model family.

        Gemini 3 uses thinkingConfig.thinkingLevel (LOW/MEDIUM/HIGH;
        MINIMAL is rejected by gemini-3.1-pro-preview and the unset
        default is HIGH, which burned 82-1103 thought tokens on trivial
        live turns). Gemini 2.5 uses thinkingBudget instead. Other
        models get nothing: sending thinkingConfig to a model without
        thinking support is an error.
        """

        if reasoning_effort not in {"low", "medium", "high"}:
            return None
        model = self.model.lower()
        if model.startswith("gemini-3"):
            return {"thinkingLevel": reasoning_effort.upper()}
        if model.startswith("gemini-2.5"):
            budget = {"low": 1024, "medium": 8192, "high": 24576}[reasoning_effort]
            # Thoughts count against maxOutputTokens; keep headroom for
            # the visible reply.
            budget = min(budget, max(0, int(max_tokens) - 256))
            return {"thinkingBudget": budget} if budget > 0 else None
        return None

    # Explicit context caching has minimum-token thresholds (thousands of
    # tokens, model-dependent) and storage billing; below this estimate
    # Sable does not attempt creation and uses implicit caching only.
    CACHE_MIN_ESTIMATED_TOKENS = 4096

    def _cached_content_name(
        self,
        settings: GoogleVertexSettings,
        system: str,
        native_tools: list[dict[str, Any]],
        tool_choice: str,
    ) -> str:
        """Return a cachedContent resource name, or "" to send uncached.

        Opt-in via ``google_vertex_cached_content`` (default off): the
        cache is stateful, expires, bills storage, and has minimum-token
        thresholds Sable's per-run prefix does not reliably meet, so it is
        never enabled silently. Any failure falls back to an uncached
        request; a failed creation is not retried for 10 minutes.
        """
        if not self.cfg.get("google_vertex_cached_content"):
            return ""
        if settings.express:
            return ""  # cachedContents is project-scoped only
        prefix_chars = len(system) + len(json.dumps(native_tools))
        if prefix_chars // 4 < self.CACHE_MIN_ESTIMATED_TOKENS:
            return ""
        key = hashlib.sha256(
            json.dumps(
                {
                    "project": settings.project,
                    "location": settings.location,
                    "model": self.model,
                    "system": system,
                    "tools": native_tools,
                    "tool_choice": tool_choice,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        now = time.monotonic()
        if self._cache_name and self._cache_key == key and now < self._cache_expires_at:
            return self._cache_name
        if now < self._cache_failed_until:
            return ""
        try:
            ttl = int(self.cfg.get("google_vertex_cache_ttl_seconds") or 3600)
        except (TypeError, ValueError):
            ttl = 3600
        ttl = min(max(ttl, 60), 86400)
        payload: dict[str, Any] = {
            "model": (
                f"projects/{settings.project}/locations/{settings.location}"
                f"/publishers/google/models/{self.model}"
            ),
            "ttl": f"{ttl}s",
            "displayName": "sable-prefix",
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if native_tools:
            payload["tools"] = native_tools
            payload["toolConfig"] = self._tool_config(tool_choice)
        try:
            data = self._post_url(settings, settings.cached_contents_url(), payload)
        except ProviderError:
            self._cache_failed_until = now + 600
            return ""
        name = str(data.get("name") or "")
        if not name:
            self._cache_failed_until = now + 600
            return ""
        self._cache_name = name
        self._cache_key = key
        # Refresh a minute before expiry so a turn never races the TTL.
        self._cache_expires_at = now + max(30, ttl - 60)
        return name

    def _complete_stream(self, settings, payload, *, on_delta, cancel_event, started):
        try:
            url = settings.stream_generate_content_url(self.model)
        except ValueError as exc:
            raise ProviderError(str(exc), provider=self.name, code="invalid_configuration") from exc
        try:
            response = requests.post(
                url, headers=self._headers(settings), json=payload, timeout=120, stream=True
            )
        except requests.RequestException as exc:
            raise ProviderError(
                f"Google Vertex AI network error: {redact_secrets(str(exc))}",
                provider=self.name,
                code="network_error",
                retryable=True,
            ) from exc
        text_parts = []
        tool_calls = []
        usage = ModelUsage()
        finish = ""
        model = self.model
        try:
            if response.status_code != 200:
                detail = self._error_detail(response)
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
                    f"Google Vertex AI API error {response.status_code}: {detail}",
                    provider=self.name,
                    code=code,
                    retryable=response.status_code >= 500,
                )
            for raw in response.iter_lines(decode_unicode=True):
                if cancel_event is not None and cancel_event.is_set():
                    response.close()
                    raise ProviderCancelled(
                        provider=self.name,
                        model=model,
                        partial_content="".join(text_parts),
                        usage=usage,
                    )
                if not raw:
                    continue
                line = (
                    raw.strip() if isinstance(raw, str) else raw.decode("utf-8", "replace").strip()
                )
                if line.startswith("data:"):
                    line = line[5:].strip()
                if not line or line == "[DONE]":
                    continue
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                model = str(data.get("modelVersion") or model)
                cand = (
                    (data.get("candidates") or [{}])[0]
                    if isinstance(data.get("candidates"), list)
                    else {}
                )
                if isinstance(cand, dict):
                    finish = str(cand.get("finishReason") or finish)
                    content = cand.get("content") if isinstance(cand.get("content"), dict) else {}
                    for part in content.get("parts") or []:
                        if not isinstance(part, dict):
                            continue
                        if (
                            isinstance(part.get("text"), str)
                            and part["text"]
                            and not part.get("thought")
                        ):
                            text_parts.append(part["text"])
                            if on_delta:
                                on_delta(
                                    StreamDelta(text=part["text"], provider=self.name, model=model)
                                )
                        fc = part.get("functionCall")
                        if isinstance(fc, dict):
                            self._call_counter += 1
                            cid = f"vertex-call-{self._call_counter}"
                            sig = part.get("thoughtSignature")
                            if isinstance(sig, str) and sig:
                                self._thought_signatures[cid] = sig
                            args = fc.get("args", {})
                            tool_calls.append(
                                ModelToolCall(
                                    call_id=cid,
                                    name=str(fc.get("name", "")),
                                    arguments=args if isinstance(args, dict) else None,
                                    parse_error=None
                                    if isinstance(args, dict)
                                    else "tool arguments must be an object",
                                )
                            )
                raw_usage = (
                    data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
                )
                if raw_usage:

                    def c(f):
                        try:
                            return max(0, int(raw_usage.get(f) or 0))
                        except (TypeError, ValueError):
                            return 0

                    usage = ModelUsage(
                        input_tokens=c("promptTokenCount"),
                        output_tokens=c("candidatesTokenCount"),
                        total_tokens=c("totalTokenCount")
                        or c("promptTokenCount") + c("candidatesTokenCount"),
                        cache_read_tokens=c("cachedContentTokenCount"),
                        reasoning_tokens=c("thoughtsTokenCount"),
                    )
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
            tool_calls=tool_calls,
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
        settings = self._settings()
        system, contents = self._normalize_messages(messages)
        generation_config: dict[str, Any] = {
            "temperature": self.temperature,
            "maxOutputTokens": int(max_tokens),
        }
        thinking = self._thinking_config(reasoning_effort, int(max_tokens))
        if thinking is not None:
            generation_config["thinkingConfig"] = thinking
        native_tools = self._normalize_tools(tools)
        cache_name = self._cached_content_name(settings, system, native_tools, tool_choice)
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if cache_name:
            # System/tools live in the cache; resending them alongside
            # cachedContent is rejected by the API.
            payload["cachedContent"] = cache_name
        else:
            if system:
                payload["systemInstruction"] = {"parts": [{"text": system}]}
            if native_tools:
                payload["tools"] = native_tools
                payload["toolConfig"] = self._tool_config(tool_choice)

        started = time.monotonic()
        if on_delta is not None:
            return self._complete_stream(
                settings, payload, on_delta=on_delta, cancel_event=cancel_event, started=started
            )
        try:
            data = self._post(settings, payload)
        except ProviderError:
            if not cache_name:
                raise
            # Expired/deleted cache: drop it and retry once uncached.
            self._cache_name = ""
            self._cache_key = ""
            self._cache_expires_at = 0.0
            payload.pop("cachedContent", None)
            if system:
                payload["systemInstruction"] = {"parts": [{"text": system}]}
            if native_tools:
                payload["tools"] = native_tools
                payload["toolConfig"] = self._tool_config(tool_choice)
            data = self._post(settings, payload)
        latency_ms = max(0, int((time.monotonic() - started) * 1000))

        feedback = (
            data.get("promptFeedback") if isinstance(data.get("promptFeedback"), dict) else {}
        )
        block_reason = str(feedback.get("blockReason") or "")
        candidates = data.get("candidates")
        candidate = (
            candidates[0]
            if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict)
            else None
        )
        if candidate is None:
            if block_reason:
                raise ProviderError(
                    f"Google Vertex AI blocked the prompt ({block_reason}).",
                    provider=self.name,
                    code="content_blocked",
                )
            raise ProviderError(
                "Google Vertex AI returned no candidates.",
                provider=self.name,
                code="invalid_response",
            )

        finish_reason = str(candidate.get("finishReason") or "")
        content = candidate.get("content") if isinstance(candidate.get("content"), dict) else {}
        text_parts: list[str] = []
        tool_calls: list[ModelToolCall] = []
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str) and not part.get("thought"):
                text_parts.append(part["text"])
            function_call = part.get("functionCall")
            if isinstance(function_call, dict):
                self._call_counter += 1
                call_id = f"vertex-call-{self._call_counter}"
                signature = part.get("thoughtSignature")
                if isinstance(signature, str) and signature:
                    self._thought_signatures[call_id] = signature
                raw_args = function_call.get("args", {})
                if isinstance(raw_args, dict):
                    arguments, parse_error = raw_args, None
                else:
                    arguments = None
                    parse_error = "tool arguments must be an object"
                tool_calls.append(
                    ModelToolCall(
                        call_id=call_id,
                        name=str(function_call.get("name", "")),
                        arguments=arguments,
                        parse_error=parse_error,
                    )
                )

        if (
            not text_parts
            and not tool_calls
            and (block_reason or finish_reason in _BLOCKED_FINISH_REASONS)
        ):
            reason = block_reason or finish_reason
            raise ProviderError(
                f"Google Vertex AI blocked the response ({reason}).",
                provider=self.name,
                code="content_blocked",
            )

        usage_raw = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}

        def _count(field: str) -> int:
            try:
                return max(0, int(usage_raw.get(field) or 0))
            except (TypeError, ValueError):
                return 0

        input_tokens = _count("promptTokenCount")
        output_tokens = _count("candidatesTokenCount")
        total_tokens = _count("totalTokenCount") or input_tokens + output_tokens
        metadata: dict[str, Any] = {}
        if usage_raw.get("cachedContentTokenCount") is not None:
            metadata["cached_content_tokens"] = _count("cachedContentTokenCount")
        if usage_raw.get("thoughtsTokenCount") is not None:
            metadata["thoughts_tokens"] = _count("thoughtsTokenCount")

        return ModelResponse(
            content="".join(text_parts) or None,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=ModelUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                cache_read_tokens=metadata.get("cached_content_tokens", 0),
                reasoning_tokens=metadata.get("thoughts_tokens", 0),
            ),
            provider=self.name,
            model=str(data.get("modelVersion") or self.model),
            latency_ms=latency_ms,
            metadata=metadata,
        )

    def list_models(self) -> list[str]:
        # No network call: Vertex publisher-model discovery is not available
        # with a bare API key, so this is the configured model plus the
        # curated known list (see CURATED_MODELS).
        models = {str(self.model)} if self.model else set()
        models.update(CURATED_MODELS)
        return sorted(models)

    def capabilities(self, model: str | None = None) -> ModelCapabilities:
        selected = str(model or self.model or "")
        return ModelCapabilities(
            tool_calling=True,
            parallel_tool_calls=True,
            streaming=True,
            structured_output=None,
            context_window=1048576 if selected == "gemini-3.1-pro-preview" else None,
            reasoning=True if selected.startswith("gemini-3") else None,
        )
