"""Runs the job and write loops until told to stop."""

import asyncio
import os
import random
import signal
import socket
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress

import httpx
import structlog
from prometheus_client import start_http_server
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from concord import gauges
from concord.adapters.connect import connect
from concord.adapters.gateway import DEFAULT_LIMITS, TIMEOUT_SECONDS, Limits
from concord.config_audit import record_settings
from concord.models import System
from concord.outbox.dispatcher import Dispatcher
from concord.reconcile.reconciler import Reconciler
from concord.retry import RetryPolicy
from concord.settings import WorkerSettings
from concord.subscription import ListsSubscription
from concord.worker.maintenance import Maintenance
from concord.worker.processor import Processor

# After an unexpected error, such as a database restart.
ERROR_PAUSE_SECONDS = 1.0

log = structlog.get_logger()


class Runner:
    def __init__(
        self,
        settings: WorkerSettings,
        engine: AsyncEngine,
        http: httpx.AsyncClient,
        limits: Mapping[System, Limits] = DEFAULT_LIMITS,
    ) -> None:
        adapters = connect(settings, engine, http, limits)
        self.adapters = adapters.by_system()
        retry = RetryPolicy(
            settings.retry_base_seconds,
            settings.retry_longest_seconds,
            settings.retry_max_attempts,
        )
        self._settings = settings
        self.processor = Processor(
            engine,
            self.adapters,
            adapters.lists,
            retry,
            settings.lease_seconds,
            model_reads_listings=settings.llm_enabled,
        )
        self.dispatcher = Dispatcher(engine, self.adapters, retry, settings.lease_seconds)
        self.reconciler = Reconciler(engine, self.adapters, retry)
        self.subscription = ListsSubscription(
            engine,
            adapters.lists,
            settings.lists_resource,
            settings.lists_webhook_url,
            settings.lists_client_state,
        )
        self.maintenance = Maintenance(
            engine, self.reconciler, self.subscription, settings.reconcile_at
        )

    async def run(self, stop: asyncio.Event) -> None:
        """Work until `stop` is set, then finish what is in progress or hand it back."""
        name = f"{socket.gethostname()}:{os.getpid()}"
        loops = [
            asyncio.create_task(self._loop(step, f"{name}:{kind}{number}", stop))
            for kind, step, count in (
                ("job", self.processor.run_next, self._settings.job_workers),
                ("write", self.dispatcher.run_next, self._settings.write_workers),
            )
            for number in range(count)
        ]
        log.info("worker_started", worker=name)
        await stop.wait()
        _, unfinished = await asyncio.wait(loops, timeout=self._settings.shutdown_seconds)
        for task in unfinished:
            task.cancel()  # puts its job or write back in the queue
        await asyncio.gather(*loops, return_exceptions=True)
        log.info("worker_stopped", worker=name, handed_back=len(unfinished))

    async def _loop(
        self, step: Callable[[str], Awaitable[bool]], worker: str, stop: asyncio.Event
    ) -> None:
        while not stop.is_set():
            try:
                if await step(worker):
                    continue
                pause = self._settings.poll_seconds * random.uniform(0.5, 1.5)  # noqa: S311
            except Exception:
                # If the result couldn't be saved, the lease runs out and the work is done again.
                log.exception("worker_error", worker=worker)
                pause = ERROR_PAUSE_SECONDS
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), pause)


async def run_worker(settings: WorkerSettings) -> None:
    start_http_server(settings.metrics_port)
    stop = asyncio.Event()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signal_number, stop.set)
    engine = create_async_engine(
        settings.database_url,
        pool_size=settings.job_workers + settings.write_workers,
        pool_pre_ping=True,  # replaces connections that died in a database restart
    )
    try:
        await record_settings(engine, settings)
    except Exception:
        log.exception("settings_not_recorded")  # worth a log line, not worth refusing to start
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as http:
        runner = Runner(settings, engine, http)
        await asyncio.gather(
            runner.run(stop), runner.maintenance.run(stop), gauges.run(engine, stop)
        )
    await engine.dispose()
