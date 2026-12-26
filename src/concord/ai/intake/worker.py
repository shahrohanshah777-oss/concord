"""The AI worker. It finishes listing checks (guardrail/worker.py) and reads queued documents:
chunks and embeddings into pgvector, then the pipeline, then proposals.
If no language model can answer, the document waits and is tried again later, with backoff and
without limit: nothing is lost while a provider is down or a budget is used up. With LLM_ENABLED
off, documents are still accepted and wait in the queue.
"""

import asyncio
import os
import random
import re
import shutil
import signal
import socket
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import structlog
from prometheus_client import start_http_server
from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from concord.ai.client import InputTooLargeError, LlmClient, LlmUnavailableError
from concord.ai.connect import budgets, connect_providers
from concord.ai.embeddings import Embedder, FastEmbedder
from concord.ai.guardrail.review import LlmReviewer
from concord.ai.guardrail.worker import GuardrailWorker
from concord.ai.intake.documents import MEDIA_TYPES, UnreadableError, read_pages
from concord.ai.intake.extraction import Extractor, LlmExtractor
from concord.ai.intake.matching import address_text
from concord.ai.intake.pipeline import analyse
from concord.ai.intake.store import (
    Document,
    add_document,
    claim_document,
    finish_document,
    put_back,
)
from concord.db.records import parse_deal
from concord.db.schema import deal_embeddings, deals, document_chunks
from concord.metrics import INTAKE_DOCUMENTS, INTAKE_FIELDS_DROPPED
from concord.models import PropertyDeal
from concord.retry import RetryPolicy, describe
from concord.settings import AiSettings

log = structlog.get_logger()

CHUNK_CHARACTERS = 700
MIN_PAUSE_SECONDS = 5
# Room the instructions take in a prompt, in tokens, around the document itself.
PROMPT_OVERHEAD_TOKENS = 1_000
# What a long document is searched for, to keep the parts the prompt needs.
RELEVANCE_QUERY = "property address asking price inspection date due diligence result findings"


def chunk(pages: list[str]) -> list[tuple[int, str]]:
    """Paragraphs, joined up to about CHUNK_CHARACTERS, never across pages."""
    chunks: list[tuple[int, str]] = []
    for number, page in enumerate(pages, 1):
        current = ""
        for paragraph in re.split(r"\n\s*\n", page):
            if current and len(current) + len(paragraph) > CHUNK_CHARACTERS:
                chunks.append((number, current))
                current = ""
            current = f"{current}\n\n{paragraph}".strip()
        if current:
            chunks.append((number, current))
    return chunks


def fit(
    pages: list[str], chunks: list[tuple[int, str]], scores: list[float], budget: int
) -> list[str]:
    """The pages, or if they are too long, only their most relevant chunks, in page order."""
    if sum(len(page) for page in pages) <= budget:
        return pages
    kept: set[int] = set()
    used = 0
    for index in sorted(range(len(chunks)), key=lambda i: -scores[i]):
        size = len(chunks[index][1])
        if used + size <= budget:
            kept.add(index)
            used += size
    shown = [""] * len(pages)
    for index in sorted(kept):
        page, text = chunks[index]
        shown[page - 1] = f"{shown[page - 1]}\n\n{text}".strip()
    return shown


@dataclass(frozen=True)
class Prepared:
    chunks: list[tuple[int, str]]
    vectors: list[list[float]]
    shown: list[str]  # what the prompt gets: the pages, or their most relevant parts


def prepare(pages: list[str], embedder: Embedder, budget_characters: int) -> Prepared:
    chunks = chunk(pages)
    vectors = embedder.embed([RELEVANCE_QUERY, *(text for _, text in chunks)])
    query, chunk_vectors = vectors[0], vectors[1:]
    scores = [sum(q * c for q, c in zip(query, v, strict=True)) for v in chunk_vectors]
    return Prepared(chunks, chunk_vectors, fit(pages, chunks, scores, budget_characters))


def characters_for(max_input_tokens: int) -> int:
    return (max_input_tokens - PROMPT_OVERHEAD_TOKENS) * 4


class IntakeWorker:
    def __init__(
        self,
        engine: AsyncEngine,
        extractor: Extractor,
        embedder: Embedder,
        retry: RetryPolicy,
        *,
        lease_seconds: float = 900,
        max_input_tokens: int = 6_000,
        today: date | None = None,
    ) -> None:
        self._engine = engine
        self._extractor = extractor
        self._embedder = embedder
        self._retry = retry
        self._lease_seconds = lease_seconds
        self._budget = characters_for(max_input_tokens)
        self._today = today

    async def run_next(self, worker: str) -> bool:
        document = await claim_document(self._engine, worker, self._lease_seconds)
        if document is None:
            return False
        bound = log.bind(document_id=document.id, correlation_id=str(document.correlation_id))
        try:
            await self._read(document, bound)
        except LlmUnavailableError as error:
            # Waits as long as it takes; attempts only set the pause, which has a floor so that a
            # worker doesn't spin on one document while every provider is down.
            pause = max(MIN_PAUSE_SECONDS, self._retry.delay(min(document.attempts, 12)))
            await put_back(self._engine, document, retry_in=pause, error=str(error))
            INTAKE_DOCUMENTS.labels("deferred").inc()
            bound.info("intake_deferred", retry_in=round(pause, 1), error=str(error))
        except (UnreadableError, InputTooLargeError) as error:
            await put_back(self._engine, document, retry_in=None, error=describe(error))
            INTAKE_DOCUMENTS.labels("failed").inc()
            bound.info("intake_failed", error=describe(error))
        except Exception as error:  # a bug, or a dependency down: try again, but not forever
            again = self._retry.next_try(error, document.attempts)
            await put_back(self._engine, document, retry_in=again, error=describe(error))
            INTAKE_DOCUMENTS.labels("failed" if again is None else "retrying").inc()
            bound.exception("intake_error", attempts=document.attempts, retry_in=again)
        return True

    async def _read(self, document: Document, bound: Any) -> None:
        pages = read_pages(document.content, document.media_type)
        prepared = await asyncio.to_thread(prepare, pages, self._embedder, self._budget)
        await self._save_chunks(document.id, prepared.chunks, prepared.vectors)
        shown = prepared.shown

        known = await self._deals()
        await self._refresh_embeddings(known)
        analysis = await analyse(
            shown,
            known,
            self._extractor,
            self._similar,
            self._today or datetime.now(UTC).date(),
            document_id=document.id,
            correlation_id=document.correlation_id,
        )
        result = analysis.summary() | {"pages": len(pages), "shortened": shown is not pages}
        proposal_ids = await finish_document(
            self._engine,
            document,
            deal_id=analysis.match.deal_id,
            match=analysis.match.as_json(),
            result=result,
            planned=analysis.planned,
        )
        INTAKE_DOCUMENTS.labels(analysis.outcome).inc()
        for dropped in analysis.dropped:
            INTAKE_FIELDS_DROPPED.labels(dropped.field, dropped.reason.split(":")[0]).inc()
        bound.info("intake_done", outcome=analysis.outcome, proposals=proposal_ids)

    async def _save_chunks(
        self, document_id: int, chunks: list[tuple[int, str]], vectors: list[list[float]]
    ) -> None:
        rows = [
            {"document_id": document_id, "page": page, "ordinal": n, "text": text, "embedding": v}
            for n, ((page, text), v) in enumerate(zip(chunks, vectors, strict=True))
        ]
        async with self._engine.begin() as db:
            await db.execute(
                delete(document_chunks).where(document_chunks.c.document_id == document_id)
            )
            if rows:
                await db.execute(insert(document_chunks), rows)

    async def _deals(self) -> list[PropertyDeal]:
        async with self._engine.connect() as db:
            rows = (await db.execute(select(deals.c.deal_id, deals.c.fields))).all()
        return [parse_deal(row.deal_id, row.fields) for row in rows]

    async def _refresh_embeddings(self, known: Sequence[PropertyDeal]) -> None:
        async with self._engine.connect() as db:
            rows = (
                await db.execute(select(deal_embeddings.c.deal_id, deal_embeddings.c.text))
            ).all()
        stored = {row.deal_id: row.text for row in rows}
        stale = [d for d in known if stored.get(d.deal_id) != address_text(d.address)]
        if not stale:
            return
        texts = [address_text(d.address) for d in stale]
        vectors = await asyncio.to_thread(self._embedder.embed, texts)
        async with self._engine.begin() as db:
            for deal, text, vector in zip(stale, texts, vectors, strict=True):
                row = {"deal_id": deal.deal_id, "text": text, "embedding": vector}
                await db.execute(
                    upsert(deal_embeddings)
                    .values(row)
                    .on_conflict_do_update(index_elements=["deal_id"], set_=row)
                )

    async def _similar(self, text: str) -> list[tuple[UUID, float]]:
        (vector,) = await asyncio.to_thread(self._embedder.embed, [text])
        distance = deal_embeddings.c.embedding.cosine_distance(vector)
        query = select(deal_embeddings.c.deal_id, distance.label("d")).order_by(distance).limit(3)
        async with self._engine.connect() as db:
            rows = (await db.execute(query)).all()
        return [(row.deal_id, 1.0 - float(row.d)) for row in rows]


async def add_from_folder(engine: AsyncEngine, folder: Path) -> int:
    """Queues every file in the folder, then moves it to added/ or refused/. Returns how many."""
    count = 0
    for path in await asyncio.to_thread(_files, folder):
        if path.suffix.lower() in MEDIA_TYPES:
            content = await asyncio.to_thread(path.read_bytes)
            document_id, new = await add_document(engine, path.name, content)
            log.info("intake_added", document_id=document_id, filename=path.name, new=new)
            count += 1
            await asyncio.to_thread(_move, path, folder / "added")
        else:
            await asyncio.to_thread(_move, path, folder / "refused")
    return count


def _files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.iterdir() if path.is_file())


def _move(path: Path, to: Path) -> None:
    to.mkdir(exist_ok=True)
    shutil.move(path, to / path.name)


async def run_intake(settings: AiSettings, *, metrics_port: int = 9000) -> None:
    start_http_server(metrics_port)
    stop = asyncio.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signal_number, stop.set)
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    name = f"{socket.gethostname()}:{os.getpid()}:intake"
    retry = RetryPolicy(
        settings.retry_base_seconds, settings.retry_longest_seconds, settings.retry_max_attempts
    )
    async with httpx.AsyncClient(timeout=settings.ollama_timeout_seconds) as http:
        providers = connect_providers(settings, engine, http)
        client = LlmClient(
            engine,
            providers,
            retry,
            budgets=budgets(settings),
            max_input_tokens=settings.llm_max_input_tokens,
            patience_seconds=settings.llm_patience_seconds,
        )
        worker = IntakeWorker(
            engine,
            LlmExtractor(client),
            FastEmbedder(settings.embedding_model, settings.embedding_cache_dir),
            retry,
            lease_seconds=settings.intake_lease_seconds,
            max_input_tokens=settings.llm_max_input_tokens,
        )
        # In the same process: both need the same providers, budgets and breakers.
        guardrail = GuardrailWorker(
            engine,
            LlmReviewer(client, timeout_seconds=settings.guardrail_timeout_seconds),
            lease_seconds=settings.guardrail_lease_seconds,
            max_attempts=settings.guardrail_max_attempts,
        )
        log.info(
            "intake_started",
            llm_enabled=settings.llm_enabled,
            providers=[f"{p.name}/{p.model}" for p in providers],
        )
        while not stop.is_set():
            busy = False
            try:
                if settings.intake_watch_dir:
                    await add_from_folder(engine, Path(settings.intake_watch_dir))
                if settings.llm_enabled:
                    # Listing copy first: it waits in the publish path, documents don't.
                    busy = await guardrail.run_next(name) or await worker.run_next(name)
            except Exception:
                log.exception("intake_error")
            if not busy:
                pause = settings.intake_poll_seconds * random.uniform(0.5, 1.5)  # noqa: S311
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), pause)
    await engine.dispose()
