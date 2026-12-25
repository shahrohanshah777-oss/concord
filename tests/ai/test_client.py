"""Language models are treated like any target: retries, fallback, budgets, a cache."""

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from sqlalchemy import Engine, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from concord.adapters.base import PermanentError, RetryableError
from concord.ai.client import DailyBudget, InputTooLargeError, LlmClient, LlmUnavailableError
from concord.ai.prompts import load_prompt
from concord.ai.providers.base import ChatRequest, ChatResponse, NotJsonError
from concord.ai.providers.recorded import (
    MissingRecordingError,
    RecordedProvider,
    RecordingProvider,
)
from concord.db.schema import llm_calls, llm_usage
from concord.models import LlmProvider
from concord.retry import RetryPolicy

pytestmark = pytest.mark.integration

PROMPT = load_prompt("intake_extract")
FAST = RetryPolicy(0.01, 0.05, 4)


class Answer(BaseModel):
    price: int


class Scripted:
    """Answers, or raises, from a list, in order; counts the calls."""

    def __init__(self, name: LlmProvider, *script: Any, model: str = "m") -> None:
        self._name = name
        self._model = model
        self._script = list(script)
        self.calls = 0

    @property
    def name(self) -> LlmProvider:
        return self._name

    @property
    def model(self) -> str:
        return self._model

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.calls += 1
        step = self._script.pop(0) if len(self._script) > 1 else self._script[0]
        if isinstance(step, Exception):
            raise step
        return ChatResponse(step, 100, 20)


@pytest.fixture
async def database(engine: Engine) -> AsyncIterator[AsyncEngine]:
    found = create_async_engine(engine.url)
    async with found.begin() as db:
        await db.execute(text("TRUNCATE llm_calls, llm_cache, llm_usage"))
    yield found
    await found.dispose()


def client_for(database: AsyncEngine, *providers: Any, **options: Any) -> LlmClient:
    return LlmClient(database, providers, FAST, **options)


async def ask(client: LlmClient, document: str = "Price $5") -> Any:
    return await client.ask(PROMPT, Answer, max_tokens=50, document=document)


async def outcomes(database: AsyncEngine) -> list[tuple[str, str]]:
    async with database.connect() as db:
        rows = await db.execute(select(llm_calls.c.provider, llm_calls.c.outcome).order_by("id"))
    return [(row.provider, row.outcome) for row in rows]


async def test_an_answer_is_validated_cached_and_traced(database: AsyncEngine) -> None:
    groq = Scripted(LlmProvider.GROQ, {"price": 5})
    client = client_for(database, groq)

    first, second = await ask(client), await ask(client)

    assert (first.value.price, first.cache_hit, second.cache_hit) == (5, False, True)
    assert groq.calls == 1
    assert await outcomes(database) == [("groq", "ok"), ("groq", "cached")]
    async with database.connect() as db:
        usage = (await db.execute(select(llm_usage.c.requests, llm_usage.c.tokens))).one()
    assert tuple(usage) == (1, 120)  # a cached answer costs nothing


async def test_a_retryable_error_is_retried_with_the_same_provider(database: AsyncEngine) -> None:
    groq = Scripted(LlmProvider.GROQ, RetryableError("503"), {"price": 7})
    answer = await ask(client_for(database, groq))
    assert (answer.value.price, answer.provider, groq.calls) == (7, "groq", 2)


@pytest.mark.parametrize(
    "failure",
    [
        RetryableError("429", retry_after=600),  # longer than we will wait
        PermanentError("401 invalid key"),
        {"price": "five"},  # doesn't match the schema
    ],
)
async def test_a_provider_that_cannot_answer_passes_to_the_next(
    database: AsyncEngine, failure: Any
) -> None:
    groq = Scripted(LlmProvider.GROQ, failure)
    ollama = Scripted(LlmProvider.OLLAMA, {"price": 9})
    answer = await ask(client_for(database, groq, ollama, patience_seconds=1))
    assert (answer.value.price, answer.provider) == (9, "ollama")
    assert (await outcomes(database))[-1] == ("ollama", "ok")


async def test_no_provider_left_means_unavailable_and_nothing_is_cached(
    database: AsyncEngine,
) -> None:
    groq = Scripted(LlmProvider.GROQ, RetryableError("timeout"))
    ollama = Scripted(LlmProvider.OLLAMA, {"wrong": True})
    client = client_for(database, groq, ollama, patience_seconds=0.2)
    with pytest.raises(LlmUnavailableError, match=r"groq: .*ollama: answer didn't match"):
        await ask(client)
    ollama_fixed = Scripted(LlmProvider.OLLAMA, {"price": 3})
    answer = await ask(client_for(database, ollama_fixed))
    assert answer.cache_hit is False


async def test_a_daily_budget_stops_calls_before_they_are_made(database: AsyncEngine) -> None:
    groq = Scripted(LlmProvider.GROQ, {"price": 1})
    ollama = Scripted(LlmProvider.OLLAMA, {"price": 2})
    budgets = {LlmProvider.GROQ: DailyBudget(requests=1, tokens=None)}
    client = client_for(database, groq, ollama, budgets=budgets)

    assert (await ask(client, "one")).provider == "groq"
    assert (await ask(client, "two")).provider == "ollama"
    assert groq.calls == 1


async def test_a_document_too_large_for_the_budget_is_refused_unsent(
    database: AsyncEngine,
) -> None:
    groq = Scripted(LlmProvider.GROQ, {"price": 1})
    client = client_for(database, groq, max_input_tokens=500)
    with pytest.raises(InputTooLargeError):
        await ask(client, "x" * 4_000)
    assert groq.calls == 0


async def test_recorded_answers_replay_and_a_missing_one_fails_loudly(
    database: AsyncEngine, tmp_path: Path
) -> None:
    live = Scripted(LlmProvider.OLLAMA, {"price": 4}, model="small")
    await ask(client_for(database, RecordingProvider(live, tmp_path)), "recorded")
    async with database.begin() as db:
        await db.execute(text("TRUNCATE llm_cache"))

    replay: Callable[[], RecordedProvider] = lambda: RecordedProvider(  # noqa: E731
        tmp_path, LlmProvider.OLLAMA, "small"
    )
    assert (await ask(client_for(database, replay()), "recorded")).value.price == 4

    # A request nobody recorded, such as one from a changed prompt, is an error, not a fallback.
    backup = Scripted(LlmProvider.GROQ, {"price": 1})
    with pytest.raises(MissingRecordingError):
        await ask(client_for(database, replay(), backup), "never recorded")
    assert backup.calls == 0


async def test_an_answer_that_was_not_json_replays_as_the_same_failure(
    database: AsyncEngine, tmp_path: Path
) -> None:
    live = Scripted(
        LlmProvider.OLLAMA, NotJsonError("the answer isn't JSON: line 2"), model="small"
    )
    with pytest.raises(LlmUnavailableError, match="isn't JSON: line 2"):
        await ask(client_for(database, RecordingProvider(live, tmp_path)), "broken")

    replay = RecordedProvider(tmp_path, LlmProvider.OLLAMA, "small")
    with pytest.raises(LlmUnavailableError, match="isn't JSON: line 2"):
        await ask(client_for(database, replay), "broken")
