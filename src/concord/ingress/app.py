"""The HTTP side of Concord. Answering 2xx means the event is stored and can't be lost."""

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import structlog
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from concord.ingress.events import Batch, parse_crm, parse_lists, parse_wordpress
from concord.ingress.store import store_events
from concord.ingress.verification import RejectedError, verify_hubspot, verify_wordpress
from concord.logs import configure_logging
from concord.metrics import WEBHOOK_EVENTS, WEBHOOK_REQUESTS_FAILED, WEBHOOK_SECONDS
from concord.models import System
from concord.settings import IngressSettings

MAX_BODY_BYTES = 1024 * 1024
DATABASE_UNAVAILABLE = (OperationalError, InterfaceError, PoolTimeoutError, TimeoutError)

log = structlog.get_logger()


def create_app(
    settings: IngressSettings | None = None,
    engine: AsyncEngine | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    configure_logging()
    settings = settings or IngressSettings()
    database = engine or create_async_engine(settings.database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await database.dispose()

    # No docs pages: this app faces the internet and its only clients are webhook senders.
    app = FastAPI(title="Concord", lifespan=lifespan, openapi_url=None)

    async def receive(source: System, request: Request, read: Callable[[bytes], Batch]) -> Response:
        started = time.perf_counter()
        try:
            return await handle(source, request, read)
        finally:
            WEBHOOK_SECONDS.labels(source).observe(time.perf_counter() - started)

    async def handle(source: System, request: Request, read: Callable[[bytes], Batch]) -> Response:
        def fail(status: int, reason: str) -> Response:
            WEBHOOK_REQUESTS_FAILED.labels(source, reason).inc()
            log.warning("webhook_failed", source=source, reason=reason, status=status)
            # The sender doesn't learn which check failed.
            return JSONResponse({"error": "webhook not accepted"}, status_code=status)

        try:
            batch = read(await _read_body(request))
        except RejectedError as rejection:
            return fail(rejection.status, rejection.reason)
        try:
            async with asyncio.timeout(settings.store_timeout_seconds):
                stored = await store_events(database, source, batch.events)
        except DATABASE_UNAVAILABLE:
            # The sender tries again later. If the commit did go through, that is a duplicate.
            return fail(503, "database_unavailable")

        duplicates = len(batch.events) - len(stored)
        WEBHOOK_EVENTS.labels(source, "accepted").inc(len(stored))
        WEBHOOK_EVENTS.labels(source, "duplicate").inc(duplicates)
        WEBHOOK_EVENTS.labels(source, "ignored").inc(batch.ignored)
        log.info(
            "webhook_received",
            source=source,
            correlation_ids=[str(correlation_id) for correlation_id in stored],
            duplicates=duplicates,
            ignored=batch.ignored,
        )
        return Response(status_code=202)

    @app.post("/webhooks/crm")
    async def crm(request: Request) -> Response:
        def read(body: bytes) -> Batch:
            verify_hubspot(
                secret=settings.crm_webhook_secret,
                url=settings.crm_webhook_url,
                body=body,
                signature=request.headers.get("x-hubspot-signature-v3", ""),
                timestamp=request.headers.get("x-hubspot-request-timestamp", ""),
                now=clock(),
            )
            return parse_crm(body)

        return await receive(System.CRM, request, read)

    @app.post("/webhooks/lists")
    async def lists(request: Request) -> Response:
        if token := request.query_params.get("validationToken"):
            # Graph checks that we control this address before it creates a subscription.
            return PlainTextResponse(token, headers={"X-Content-Type-Options": "nosniff"})

        def read(body: bytes) -> Batch:
            return parse_lists(body, settings.lists_client_state)

        return await receive(System.LISTS, request, read)

    @app.post("/webhooks/wordpress")
    async def wordpress(request: Request) -> Response:
        def read(body: bytes) -> Batch:
            verify_wordpress(
                secret=settings.wordpress_shared_secret,
                body=body,
                signature=request.headers.get("x-concord-signature", ""),
                timestamp=request.headers.get("x-concord-timestamp", ""),
                now=clock(),
            )
            return parse_wordpress(body)

        return await receive(System.WORDPRESS, request, read)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """The process is up. Says nothing about the database, so an outage doesn't restart us."""
        return {"status": "ok", "service": "concord"}

    @app.get("/readyz")
    async def readyz() -> Response:
        """We can store webhooks: the database answers and has the schema this code expects."""
        expected = ScriptDirectory.from_config(Config(toml_file="pyproject.toml")).get_heads()
        try:
            async with asyncio.timeout(settings.store_timeout_seconds), database.connect() as db:
                current = await db.run_sync(
                    lambda sync: MigrationContext.configure(sync).get_current_heads()
                )
        except DATABASE_UNAVAILABLE:
            return JSONResponse({"status": "database unavailable"}, status_code=503)
        if set(current) != set(expected):
            return JSONResponse({"status": "migrations pending"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


async def _read_body(request: Request) -> bytes:
    """Read the raw body, which is what gets signed, without trusting Content-Length."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise RejectedError(413, "too_large")
    return bytes(body)
