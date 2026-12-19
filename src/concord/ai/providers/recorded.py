"""Recorded answers, so tests and CI never call a live model.

A recording is a JSON file named after the request's content hash, which covers the provider, model,
prompt file, messages, schema and token limit. Replaying a request that was never recorded fails
loudly, so a changed prompt can't pass on an old answer.
"""

import json
from dataclasses import asdict
from pathlib import Path

from concord.ai.providers.base import ChatRequest, ChatResponse, Provider
from concord.models import LlmProvider


class MissingRecordingError(Exception):
    """Not a CallError: no retry or fallback can fix it. Record answers for the new request."""


def _path(directory: Path, request: ChatRequest, key: str) -> Path:
    name = request.prompt_id.split("@")[0]
    return directory / name / f"{key}.json"


class RecordedProvider:
    """Answers from recordings only, as the provider and model that were recorded."""

    def __init__(self, directory: Path, name: LlmProvider, model: str) -> None:
        self._directory = directory
        self._name = name
        self._model = model

    @property
    def name(self) -> LlmProvider:
        return self._name

    @property
    def model(self) -> str:
        return self._model

    async def complete(self, request: ChatRequest) -> ChatResponse:
        key = request.key(self._name, self._model)
        path = _path(self._directory, request, key)
        if not path.exists():
            raise MissingRecordingError(
                f"no recording of {request.prompt_id} for {self._name}/{self._model} ({key[:12]})."
                " Record one with a live model: see evals/README.md"
            )
        recorded = json.loads(path.read_text(encoding="utf-8"))
        return ChatResponse(**recorded["response"])


class RecordingProvider:
    """Asks a live provider, and keeps each answer for replaying later."""

    def __init__(self, live: Provider, directory: Path) -> None:
        self._live = live
        self._directory = directory

    @property
    def name(self) -> LlmProvider:
        return self._live.name

    @property
    def model(self) -> str:
        return self._live.model

    async def complete(self, request: ChatRequest) -> ChatResponse:
        response = await self._live.complete(request)
        key = request.key(self.name, self.model)
        path = _path(self._directory, request, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        recording = {
            "prompt": request.prompt_id,
            "provider": self.name.value,
            "model": self.model,
            "response": asdict(response),
        }
        path.write_text(json.dumps(recording, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return response
