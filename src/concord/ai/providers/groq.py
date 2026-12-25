"""Groq's OpenAI-compatible chat API, on its free tier.

Docs: https://console.groq.com/docs/api-reference#chat-create and
https://console.groq.com/docs/structured-outputs. First run against the real API on 25 December
2026, with openai/gpt-oss-120b, for the ops eval (evals/README.md). What could differ from the docs
is listed in docs/decisions/0013.
"""

from typing import Any

import httpx
from pydantic import SecretStr

from concord.adapters.gateway import Gateway
from concord.ai.providers.base import ChatRequest, ChatResponse, parse_object
from concord.models import LlmProvider


class GroqProvider:
    def __init__(
        self,
        gateway: Gateway,
        base_url: str,
        api_key: SecretStr,
        model: str,
        reasoning_effort: str | None = None,
    ) -> None:
        self._gateway = gateway
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._key = api_key
        self._model = model
        self._reasoning_effort = reasoning_effort

    @property
    def name(self) -> LlmProvider:
        return LlmProvider.GROQ

    @property
    def model(self) -> str:
        return self._model

    async def complete(self, request: ChatRequest) -> ChatResponse:
        body: dict[str, Any] = {
            "model": self._model,
            "messages": request.messages,
            "temperature": 0,
            "max_completion_tokens": request.max_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": request.schema_name, "schema": request.schema},
            },
        }
        if self._reasoning_effort:
            body["reasoning_effort"] = self._reasoning_effort
        headers = {"Authorization": f"Bearer {self._key.get_secret_value()}"}
        http_request = httpx.Request("POST", self._url, json=body, headers=headers)
        # The token bucket counts tokens: the per-minute token limit is the one that binds first.
        response = await self._gateway.send(http_request, cost=request.estimated_total())
        answer = response.json()
        usage = answer.get("usage") or {}
        return ChatResponse(
            parse_object(answer["choices"][0]["message"]["content"] or ""),
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
        )
