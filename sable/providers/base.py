"""Provider-neutral model contracts and normalized response structures."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


class ProviderError(RuntimeError):
    def __init__(
        self, message: str, *, provider: str, code: str = "provider_error", retryable: bool = False
    ):
        super().__init__(message)
        self.provider = provider
        self.code = code
        self.retryable = retryable


class ProviderCapabilityError(ProviderError):
    pass


@dataclass(frozen=True)
class StreamDelta:
    """One structured streaming event (Node-port protocol shape)."""

    type: str = "text_delta"
    text: str = ""
    provider: str = "unknown"
    model: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "text": self.text,
            "provider": self.provider,
            "model": self.model,
        }


class ProviderCancelled(ProviderError):
    """HTTP stream aborted by user; carries partial text + reported usage."""

    def __init__(
        self,
        *,
        provider: str,
        model: str = "unknown",
        partial_content: str = "",
        usage: "ModelUsage | None" = None,
    ):
        super().__init__(
            "Model request cancelled by the user.", provider=provider, code="cancelled"
        )
        self.model = model
        self.partial_content = partial_content
        self.usage = usage or ModelUsage()


@dataclass(frozen=True)
class ModelCapabilities:
    tool_calling: bool | None = None
    parallel_tool_calls: bool | None = None
    streaming: bool | None = None
    structured_output: bool | None = None
    context_window: int | None = None
    reasoning: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_calling": self.tool_calling,
            "parallel_tool_calls": self.parallel_tool_calls,
            "streaming": self.streaming,
            "structured_output": self.structured_output,
            "context_window": self.context_window,
            "reasoning": self.reasoning,
        }


@dataclass(frozen=True)
class ModelUsage:
    """Normalized token counts for one model response.

    Cache/reasoning buckets are reported exactly as each provider API
    reports them; no cross-provider adjustment is invented here:

    - OpenAI-compatible APIs (OpenAI, Groq, DeepSeek, AgentRouter, Ollama):
      ``input_tokens`` (prompt_tokens) already includes cached tokens and
      ``output_tokens`` (completion_tokens) already includes reasoning
      tokens. The cache/reasoning fields are informational subsets.
    - Anthropic: ``input_tokens`` excludes cache reads/writes, which are
      reported separately as cache_read_input_tokens /
      cache_creation_input_tokens. When the API omits a total, the total
      therefore adds the cache buckets back in.

    External parsers that split buckets must account for that difference
    (see docs/sessions.md).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0

    @classmethod
    def from_mapping(cls, value: Any) -> "ModelUsage":
        raw = value if isinstance(value, dict) else {}

        def count(*keys: str) -> int:
            for key in keys:
                if raw.get(key) is not None:
                    return _usage_int(raw.get(key))
            return 0

        def detail_count(container: str, key: str) -> int:
            details = raw.get(container)
            if isinstance(details, dict) and details.get(key) is not None:
                return _usage_int(details.get(key))
            return 0

        input_tokens = count("prompt_tokens", "input_tokens")
        output_tokens = count("completion_tokens", "output_tokens")
        cache_read = (
            count(
                "cache_read_tokens",
                "cache_read_input_tokens",
                "cached_tokens",
                "cached_content_tokens",
            )
            or detail_count("prompt_tokens_details", "cached_tokens")
            or detail_count("input_tokens_details", "cached_tokens")
        )
        cache_write = count(
            "cache_write_tokens",
            "cache_creation_input_tokens",
            "cache_creation_tokens",
        )
        if not cache_write and isinstance(raw.get("cache_creation"), dict):
            # Anthropic reports cache writes split by TTL.
            cache_write = sum(_usage_int(item) for item in raw["cache_creation"].values())
        reasoning = (
            count("reasoning_tokens", "thoughts_tokens")
            or detail_count("completion_tokens_details", "reasoning_tokens")
            or detail_count("output_tokens_details", "reasoning_tokens")
        )
        if raw.get("total_tokens") is not None:
            total = _usage_int(raw.get("total_tokens"))
        elif "cache_read_input_tokens" in raw or "cache_creation_input_tokens" in raw:
            # Anthropic-style accounting: input excludes the cache buckets.
            total = input_tokens + output_tokens + cache_read + cache_write
        else:
            total = input_tokens + output_tokens
        return cls(
            input_tokens=max(0, input_tokens),
            output_tokens=max(0, output_tokens),
            total_tokens=max(0, total),
            cache_read_tokens=max(0, cache_read),
            cache_write_tokens=max(0, cache_write),
            reasoning_tokens=max(0, reasoning),
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "reasoning_tokens": self.reasoning_tokens,
        }


def _usage_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class ModelToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any] | None
    parse_error: str | None = None

    @classmethod
    def from_raw(cls, value: Any) -> "ModelToolCall":
        raw = value if isinstance(value, dict) else {}
        function = raw.get("function") if isinstance(raw.get("function"), dict) else {}
        raw_arguments = function.get("arguments", "{}")
        try:
            arguments = (
                json.loads(raw_arguments)
                if isinstance(raw_arguments, str)
                else dict(raw_arguments or {})
            )
            if not isinstance(arguments, dict):
                raise ValueError("tool arguments must be an object")
            error = None
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            arguments = None
            error = str(exc)
        return cls(
            call_id=str(raw.get("id", "")),
            name=str(function.get("name", "")),
            arguments=arguments,
            parse_error=error,
        )

    def to_message_dict(self) -> dict[str, Any]:
        arguments = json.dumps(self.arguments or {}, separators=(",", ":"))
        return {
            "id": self.call_id,
            "type": "function",
            "function": {"name": self.name, "arguments": arguments},
        }


@dataclass
class ModelResponse:
    content: str | None
    tool_calls: list[ModelToolCall] = field(default_factory=list)
    finish_reason: str = ""
    usage: ModelUsage = field(default_factory=ModelUsage)
    provider: str = "unknown"
    model: str = "unknown"
    latency_ms: int = 0
    purpose: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": self.content,
            "tool_calls": [call.to_message_dict() for call in self.tool_calls],
            "finish_reason": self.finish_reason,
            "usage": self.usage.to_dict(),
            "provider": self.provider,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "purpose": self.purpose,
            "metadata": dict(self.metadata),
        }

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]


def normalize_model_response(
    value: Any, *, provider: str = "unknown", model: str = "unknown"
) -> ModelResponse:
    if isinstance(value, ModelResponse):
        return value
    raw = value if isinstance(value, dict) else {}
    return ModelResponse(
        content=raw.get("content"),
        tool_calls=[ModelToolCall.from_raw(call) for call in raw.get("tool_calls", [])],
        finish_reason=str(raw.get("finish_reason", "")),
        usage=ModelUsage.from_mapping(raw.get("usage", {})),
        provider=str(raw.get("provider", provider)),
        model=str(raw.get("model", model)),
        latency_ms=int(raw.get("latency_ms", 0) or 0),
        purpose=str(raw.get("purpose", "")),
    )


@runtime_checkable
class ModelProvider(Protocol):
    name: str
    model: str

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        on_delta: Any | None = None,
        cancel_event: Any | None = None,
    ) -> ModelResponse: ...

    def list_models(self) -> list[str]: ...

    def capabilities(self, model: str | None = None) -> ModelCapabilities: ...
