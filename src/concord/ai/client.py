"""Every question to a language model goes through here, with the same care as a write to a target.

- Each provider sits behind a Gateway: the shared rate limit and circuit breaker in Postgres.
- Retryable failures are retried with backoff and jitter, honouring Retry-After, for as long as
  the provider is worth waiting for. Then the next provider is asked: Groq, then Ollama.
- If none can answer, LlmUnavailableError tells the caller to queue the work for later.
- Answers are cached by content hash, and only answers that match the schema are kept.
- Daily budgets of requests and tokens per provider are kept in Postgres.
- Every call is traced in llm_calls and counted in Prometheus.
"""

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from pydantic import BaseModel, ValidationError
from sqlalchemy import Date, cast, func, insert, select
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.adapters.base import CallError, RetryableError
from concord.ai.prompts import Prompt
from concord.ai.providers.base import ChatRequest, ChatResponse, Provider
from concord.db.schema import llm_cache, llm_calls, llm_usage
from concord.metrics import LLM_CALLS, LLM_FALLBACKS, LLM_LATENCY, LLM_TOKENS
from concord.models import LlmProvider
from concord.retry import RetryPolicy, describe

log = structlog.get_logger()


class LlmUnavailableError(Exception):
    """No provider can answer now. Not a reason to give up on the work: try it again later."""


class InputTooLargeError(Exception):
    """The question is larger than any provider is allowed to take. Trying again won't help."""


@dataclass(frozen=True)
class DailyBudget:
    requests: int | None = None
    tokens: int | None = None


@dataclass(frozen=True)
class Answer[T: BaseModel]:
    value: T
    provider: LlmProvider
    model: str
    input_tokens: int
    output_tokens: int
    cache_hit: bool
    seconds: float


@dataclass(frozen=True)
class _Trace:
    request: ChatRequest
    document_id: int | None
    correlation_id: UUID | None


class LlmClient:
    def __init__(
        self,
        engine: AsyncEngine,
        providers: Sequence[Provider],
        retry: RetryPolicy,
        *,
        budgets: Mapping[LlmProvider, DailyBudget] | None = None,
        max_input_tokens: int = 6_000,
        patience_seconds: float = 30,
    ) -> None:
        self._engine = engine
        self._providers = list(providers)
        self._retry = retry
        self._budgets = dict(budgets or {})
        self._max_input_tokens = max_input_tokens
        self._patience_seconds = patience_seconds

    @property
    def providers(self) -> list[Provider]:
        return list(self._providers)

    async def ask[T: BaseModel](
        self,
        prompt: Prompt,
        answer: type[T],
        *,
        max_tokens: int,
        document_id: int | None = None,
        correlation_id: UUID | None = None,
        **values: str,
    ) -> Answer[T]:
        request = ChatRequest(
            prompt_id=prompt.id,
            prompt_digest=prompt.digest,
            messages=prompt.messages(**values),
            schema_name=answer.__name__,
            schema=answer.model_json_schema(),
            max_tokens=max_tokens,
        )
        if request.estimated_tokens() > self._max_input_tokens:
            raise InputTooLargeError(
                f"about {request.estimated_tokens()} tokens, more than {self._max_input_tokens}"
            )
        trace = _Trace(request, document_id, correlation_id)
        reasons = []
        for provider in self._providers:
            started = time.monotonic()
            try:
                found = await self._ask_one(provider, answer, trace, started)
            except _PassOn as passed:
                reasons.append(f"{provider.name}: {passed}")
                LLM_FALLBACKS.labels(provider.name).inc()
                continue
            return found
        raise LlmUnavailableError("; ".join(reasons) or "no provider is configured")

    async def _ask_one[T: BaseModel](
        self, provider: Provider, answer: type[T], trace: _Trace, started: float
    ) -> Answer[T]:
        key = trace.request.key(provider.name, provider.model)
        cached = await self._cached(key)
        if cached is not None:
            # Only valid answers are cached, but the schema may have changed since.
            value = answer.model_validate(cached.content)
            await self._record(provider, trace, key, cached, started, "cached")
            return Answer(
                value,
                provider.name,
                provider.model,
                cached.input_tokens,
                cached.output_tokens,
                cache_hit=True,
                seconds=time.monotonic() - started,
            )

        if not await self._within_budget(provider.name, trace.request):
            await self._record(provider, trace, key, None, started, "unavailable", "daily budget")
            raise _PassOn("daily budget used up")

        try:
            response = await self._call(provider, trace.request)
        except CallError as error:
            outcome = "unavailable" if isinstance(error, RetryableError) else "error"
            await self._record(provider, trace, key, None, started, outcome, describe(error))
            raise _PassOn(describe(error)) from error
        await self._count(provider.name, response)

        try:
            value = answer.model_validate(response.content)
        except ValidationError as error:
            reason = f"{error.error_count()} schema errors, first: {error.errors()[0]['msg']}"
            await self._record(provider, trace, key, response, started, "invalid", reason)
            raise _PassOn(f"answer didn't match the schema ({reason})") from error

        await self._store(key, provider, response)
        await self._record(provider, trace, key, response, started, "ok")
        return Answer(
            value,
            provider.name,
            provider.model,
            response.input_tokens,
            response.output_tokens,
            cache_hit=False,
            seconds=time.monotonic() - started,
        )

    async def _call(self, provider: Provider, request: ChatRequest) -> ChatResponse:
        give_up_at = time.monotonic() + self._patience_seconds
        attempts = 0
        while True:
            try:
                return await provider.complete(request)
            except RetryableError as error:  # includes not being sent: paused or rate limited
                attempts += error.counts
                pause = self._retry.next_try(error, attempts)
                if pause is None or time.monotonic() + pause > give_up_at:
                    raise
                log.info(
                    "llm_retry", provider=provider.name, pause=round(pause, 2), error=str(error)
                )
                await asyncio.sleep(pause)

    async def _cached(self, key: str) -> ChatResponse | None:
        async with self._engine.connect() as db:
            row = (
                await db.execute(select(llm_cache).where(llm_cache.c.request_hash == key))
            ).first()
        if row is None:
            return None
        return ChatResponse(row.response, row.input_tokens, row.output_tokens)

    async def _store(self, key: str, provider: Provider, response: ChatResponse) -> None:
        values = {
            "request_hash": key,
            "provider": provider.name.value,
            "model": provider.model,
            "response": response.content,
            "input_tokens": response.input_tokens,
            "output_tokens": response.output_tokens,
        }
        async with self._engine.begin() as db:
            await db.execute(upsert(llm_cache).values(values).on_conflict_do_nothing())

    async def _within_budget(self, provider: LlmProvider, request: ChatRequest) -> bool:
        budget = self._budgets.get(provider)
        if budget is None:
            return True
        async with self._engine.connect() as db:
            used = (
                await db.execute(
                    select(llm_usage.c.requests, llm_usage.c.tokens).where(
                        llm_usage.c.provider == provider.value, llm_usage.c.day == _today()
                    )
                )
            ).first()
        requests, tokens = (used.requests, used.tokens) if used else (0, 0)
        if budget.requests is not None and requests >= budget.requests:
            return False
        return budget.tokens is None or tokens + request.estimated_total() <= budget.tokens

    async def _count(self, provider: LlmProvider, response: ChatResponse) -> None:
        tokens = response.input_tokens + response.output_tokens
        row = {"provider": provider.value, "day": _today(), "requests": 1, "tokens": tokens}
        query = upsert(llm_usage).values(row)
        query = query.on_conflict_do_update(
            index_elements=["provider", "day"],
            set_={
                "requests": llm_usage.c.requests + 1,
                "tokens": llm_usage.c.tokens + tokens,
            },
        )
        async with self._engine.begin() as db:
            await db.execute(query)
        LLM_TOKENS.labels(provider, "input").inc(response.input_tokens)
        LLM_TOKENS.labels(provider, "output").inc(response.output_tokens)

    async def _record(
        self,
        provider: Provider,
        trace: _Trace,
        key: str,
        response: ChatResponse | None,
        started: float,
        outcome: str,
        error: str | None = None,
    ) -> None:
        seconds = time.monotonic() - started
        LLM_CALLS.labels(provider.name, outcome).inc()
        if response is not None and outcome != "cached":
            LLM_LATENCY.labels(provider.name).observe(seconds)
        row: dict[str, Any] = {
            "prompt": trace.request.prompt_id,
            "provider": provider.name.value,
            "model": provider.model,
            "request_hash": key,
            "input_tokens": response.input_tokens if response else 0,
            "output_tokens": response.output_tokens if response else 0,
            "latency_ms": round(seconds * 1000),
            "cache_hit": outcome == "cached",
            "outcome": outcome,
            "error": error,
            "document_id": trace.document_id,
            "correlation_id": trace.correlation_id,
        }
        async with self._engine.begin() as db:
            await db.execute(insert(llm_calls).values(row))
        shown = {k: str(v) if isinstance(v, UUID) else v for k, v in row.items()}
        log.info("llm_call", **{k: v for k, v in shown.items() if k != "request_hash"})


class _PassOn(Exception):
    """This provider can't answer now; ask the next one."""


def _today() -> Any:
    return cast(func.timezone("UTC", func.now()), Date)
