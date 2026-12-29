"""Purpose-based main/fast model routing without autonomous sub-agents."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ..config import redact_secrets
from .base import (
    ModelProvider,
    ModelResponse,
    ProviderCancelled,
    ProviderCapabilityError,
    ProviderError,
    normalize_model_response,
)


class RoutePurpose(str, Enum):
    MAIN_REASONING = "MAIN_REASONING"
    FAST_CLASSIFICATION = "FAST_CLASSIFICATION"
    FAST_CONTEXT_SUMMARY = "FAST_CONTEXT_SUMMARY"
    FAST_RESULT_SUMMARY = "FAST_RESULT_SUMMARY"

    @property
    def is_fast(self) -> bool:
        return self is not RoutePurpose.MAIN_REASONING


@dataclass(frozen=True)
class RouteDecision:
    purpose: RoutePurpose
    provider: str
    model: str


class ModelRouter:
    def __init__(
        self,
        main_provider: ModelProvider,
        fast_provider: ModelProvider | None = None,
        reasoning_effort: str = "auto",
    ):
        self.main_provider = main_provider
        self.fast_provider = fast_provider or main_provider
        # auto = purpose-based: medium for main reasoning, low for fast
        # helpers. An explicit low/medium/high applies to every purpose;
        # callers may still override per call (final summaries pass low).
        self.reasoning_effort = (
            reasoning_effort if reasoning_effort in {"low", "medium", "high"} else "auto"
        )

    def _resolve_effort(self, purpose: RoutePurpose, override: str | None) -> str:
        if override in {"low", "medium", "high"}:
            return str(override)
        if self.reasoning_effort != "auto":
            return self.reasoning_effort
        return "low" if purpose.is_fast else "medium"

    @staticmethod
    def _provider_name(provider: Any) -> str:
        return str(getattr(provider, "name", provider.__class__.__name__.lower()))

    @staticmethod
    def _model_name(provider: Any) -> str:
        return str(getattr(provider, "model", "unknown"))

    @property
    def main_model(self) -> str:
        return self._model_name(self.main_provider)

    @property
    def fast_model(self) -> str:
        return self._model_name(self.fast_provider)

    @property
    def provider_name(self) -> str:
        return self._provider_name(self.main_provider)

    def decision(self, purpose: RoutePurpose) -> tuple[ModelProvider, RouteDecision]:
        provider = self.fast_provider if purpose.is_fast else self.main_provider
        return provider, RouteDecision(
            purpose, self._provider_name(provider), self._model_name(provider)
        )

    def complete(
        self,
        purpose: RoutePurpose,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        max_tokens: int = 4096,
        reasoning_effort: str | None = None,
        on_delta=None,
        cancel_event=None,
    ) -> ModelResponse:
        provider, decision = self.decision(purpose)
        if purpose.is_fast and tools:
            raise ProviderCapabilityError(
                "Fast helper routes cannot receive tools or mutate files.",
                provider=decision.provider,
                code="fast_tools_forbidden",
            )
        kwargs = {
            "tools": tools,
            "tool_choice": tool_choice,
            "max_tokens": max_tokens,
            "reasoning_effort": self._resolve_effort(purpose, reasoning_effort),
        }
        try:
            params = inspect.signature(provider.complete).parameters
        except (TypeError, ValueError):
            params = {}

        def accepts(name):
            return name in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )

        streamed = {"seen": False}
        if on_delta is not None and accepts("on_delta"):

            def _delta(event):
                streamed["seen"] = True
                on_delta(event)

            kwargs["on_delta"] = _delta
        if cancel_event is not None and accepts("cancel_event"):
            kwargs["cancel_event"] = cancel_event
        try:
            raw = provider.complete(messages, **kwargs)
        except ProviderError as exc:
            # Streaming unsupported and nothing emitted yet: one honest
            # non-streaming retry. Never retry after partial output
            # (would double-bill / duplicate), never retry a cancel.
            if (
                on_delta is not None
                and not streamed["seen"]
                and exc.code == "streaming_unsupported"
                and not isinstance(exc, ProviderCancelled)
            ):
                kwargs.pop("on_delta", None)
                raw = provider.complete(messages, **kwargs)
                if isinstance(raw, ModelResponse):
                    raw.metadata["stream_fallback"] = "non-streaming (streaming unsupported)"
            else:
                raise
        response = normalize_model_response(raw, provider=decision.provider, model=decision.model)
        if purpose.is_fast and response.tool_calls:
            raise ProviderCapabilityError(
                "Fast helper response attempted a tool call and was discarded.",
                provider=decision.provider,
                code="fast_tool_response_forbidden",
            )
        response.purpose = purpose.value
        return response

    def fast_or_fallback(
        self,
        purpose: RoutePurpose,
        messages: list[dict[str, Any]],
        *,
        fallback: str,
        max_tokens: int = 800,
    ) -> ModelResponse:
        if not purpose.is_fast:
            raise ValueError("fast_or_fallback requires a fast helper purpose")
        try:
            return self.complete(
                purpose, messages, tools=None, tool_choice="none", max_tokens=max_tokens
            )
        except Exception as exc:
            return ModelResponse(
                content=fallback,
                finish_reason="fallback",
                provider="deterministic",
                model="fallback",
                purpose=purpose.value,
                metadata={"fallback_reason": redact_secrets(str(exc))[:300]},
            )
