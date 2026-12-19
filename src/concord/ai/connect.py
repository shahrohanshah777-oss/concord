"""Builds the configured language model providers, each behind its own Gateway."""

from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.adapters.gateway import Gateway, Limits
from concord.ai.client import DailyBudget
from concord.ai.providers.base import Provider
from concord.ai.providers.groq import GroqProvider
from concord.ai.providers.ollama import OllamaProvider
from concord.ai.providers.recorded import RecordedProvider, RecordingProvider
from concord.models import LlmProvider
from concord.settings import AiSettings


def provider_limits(settings: AiSettings) -> dict[LlmProvider, Limits]:
    per_minute = settings.groq_tokens_per_minute
    return {
        # Counted in tokens, the limit that binds first. 429s come with Retry-After on top.
        LlmProvider.GROQ: Limits(
            rate=per_minute / 60, burst=per_minute, failures_to_open=3, timeout_seconds=60
        ),
        # One question at a time is all a laptop CPU can take.
        LlmProvider.OLLAMA: Limits(
            rate=1, burst=1, failures_to_open=3, timeout_seconds=settings.ollama_timeout_seconds
        ),
    }


def budgets(settings: AiSettings) -> dict[LlmProvider, DailyBudget]:
    return {LlmProvider.GROQ: DailyBudget(settings.groq_daily_requests, settings.groq_daily_tokens)}


def connect_providers(
    settings: AiSettings,
    engine: AsyncEngine,
    http: httpx.AsyncClient,
    *,
    record_to: Path | None = None,
    replay_from: Path | None = None,
) -> list[Provider]:
    """The providers in settings.llm_providers, in that order. Groq only if it has a key.

    With `replay_from`, answers come from recordings only; with `record_to`, live answers are kept.
    """
    limits = provider_limits(settings)
    found: list[Provider] = []
    for name in settings.llm_providers:
        if replay_from is not None:
            model = settings.groq_model if name is LlmProvider.GROQ else settings.ollama_model
            found.append(RecordedProvider(replay_from, name, model))
            continue
        gateway = Gateway(name, engine, http, limits[name])
        live: Provider
        if name is LlmProvider.GROQ:
            if settings.groq_api_key is None:
                continue
            live = GroqProvider(
                gateway,
                settings.groq_url,
                settings.groq_api_key,
                settings.groq_model,
                settings.groq_reasoning_effort,
            )
        else:
            live = OllamaProvider(
                gateway, settings.ollama_url, settings.ollama_model, settings.ollama_context_tokens
            )
        found.append(RecordingProvider(live, record_to) if record_to is not None else live)
    return found
