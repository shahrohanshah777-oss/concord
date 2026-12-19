"""A small model on our own CPU, through Ollama's chat API.

Docs: https://docs.ollama.com/api/chat and https://docs.ollama.com/capabilities/structured-outputs.
The schema goes in `format`, which constrains the output to it.
"""

import httpx

from concord.adapters.gateway import Gateway
from concord.ai.providers.base import ChatRequest, ChatResponse, parse_object
from concord.models import LlmProvider


class OllamaProvider:
    def __init__(self, gateway: Gateway, base_url: str, model: str, context_tokens: int) -> None:
        self._gateway = gateway
        self._url = f"{base_url.rstrip('/')}/api/chat"
        self._model = model
        self._context_tokens = context_tokens

    @property
    def name(self) -> LlmProvider:
        return LlmProvider.OLLAMA

    @property
    def model(self) -> str:
        return self._model

    async def complete(self, request: ChatRequest) -> ChatResponse:
        body = {
            "model": self._model,
            "messages": request.messages,
            "format": request.schema,
            "stream": False,
            # Without a limit, small models in JSON mode can repeat themselves until they time out.
            "options": {
                "temperature": 0,
                "num_predict": request.max_tokens,
                "num_ctx": self._context_tokens,
            },
        }
        response = await self._gateway.send(httpx.Request("POST", self._url, json=body))
        answer = response.json()
        return ChatResponse(
            parse_object(answer["message"]["content"]),
            int(answer.get("prompt_eval_count", 0)),
            int(answer.get("eval_count", 0)),
        )
