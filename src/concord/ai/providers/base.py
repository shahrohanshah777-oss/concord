"""What every language model provider offers: one structured answer to one question."""

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Protocol

from concord.adapters.base import PermanentError
from concord.models import LlmProvider

type Message = dict[str, str]


@dataclass(frozen=True)
class ChatRequest:
    prompt_id: str  # name@vN, for the trace
    prompt_digest: str  # of the prompt file, so a changed prompt never matches an old recording
    messages: list[Message]
    schema_name: str
    schema: dict[str, Any]  # JSON Schema of the answer
    max_tokens: int

    def key(self, provider: LlmProvider, model: str) -> str:
        """The content hash that caches and recordings are keyed by."""
        content = {
            "provider": provider.value,
            "model": model,
            "prompt": self.prompt_digest,
            "messages": self.messages,
            "schema": self.schema,
            "max_tokens": self.max_tokens,
        }
        return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()

    def estimated_tokens(self) -> int:
        """Input tokens, roughly: four characters each. Used before sending, for rate limits."""
        return sum(len(message["content"]) for message in self.messages) // 4 + 50

    def estimated_total(self) -> int:
        return self.estimated_tokens() + self.max_tokens


@dataclass(frozen=True)
class ChatResponse:
    content: dict[str, Any]  # parsed, but not yet checked against the schema
    input_tokens: int
    output_tokens: int


class NotJsonError(PermanentError):
    """The model answered, but not with a JSON object."""


class Provider(Protocol):
    @property
    def name(self) -> LlmProvider: ...

    @property
    def model(self) -> str: ...

    async def complete(self, request: ChatRequest) -> ChatResponse:
        """Raises RetryableError, PermanentError or NotSentError, like the sync adapters."""
        ...


def parse_object(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise NotJsonError(f"the answer isn't JSON: {error}") from error
    if not isinstance(value, dict):
        raise NotJsonError("the answer isn't a JSON object")
    return value
