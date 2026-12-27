"""Gauges read from Postgres: how much work is waiting, and the state of each breaker.

Counters count events in the process that saw them. What is waiting is a fact about the database,
shared by every process, so one loop in the worker reads it every few seconds and sets these gauges.
With several worker processes each reports the same value: graph them with max(), not sum().
"""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime

import structlog
from prometheus_client import Gauge
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.db.schema import (
    BreakerState,
    DlqState,
    DocumentState,
    JobState,
    ListingCheckState,
    OutboxState,
    ProposalState,
    dlq,
    documents,
    jobs,
    listing_checks,
    outbox,
    proposals,
    target_health,
)

REFRESH_SECONDS = 10.0

JOBS_WAITING = Gauge("concord_jobs_waiting", "Jobs that aren't done, by state.", ["state"])
WRITES_WAITING = Gauge(
    "concord_outbox_writes", "Writes not yet delivered, by target and state.", ["target", "state"]
)
OLDEST_WRITE = Gauge(
    "concord_outbox_oldest_pending_seconds",
    "Age of the oldest write still waiting to be delivered, by target; 0 if none.",
    ["target"],
)
DLQ_OPEN = Gauge(
    "concord_dlq_open", "Open dead-letter entries, by the system they are about.", ["system"]
)
BREAKER = Gauge(
    "concord_breaker_state",
    "Circuit breaker of each system: 0 closed, 1 half open, 2 open.",
    ["system"],
)
AI_WAITING = Gauge(
    "concord_ai_waiting",
    "AI work waiting: documents to read, proposals to decide, listing copy to check.",
    ["kind"],
)

_BREAKER_VALUE = {BreakerState.CLOSED: 0, BreakerState.HALF_OPEN: 1, BreakerState.OPEN: 2}
_NOT_DONE = (JobState.QUEUED, JobState.RUNNING, JobState.DEAD)
_WAITING = (OutboxState.PENDING, OutboxState.SENDING, OutboxState.DEAD)

log = structlog.get_logger()


async def refresh(engine: AsyncEngine, now: datetime | None = None) -> None:
    """Read the counts once and set the gauges, zeroing labels that have nothing waiting."""
    now = now or datetime.now(UTC)
    async with engine.connect() as db:
        job_counts = dict(
            (
                await db.execute(
                    select(jobs.c.state, func.count())
                    .where(jobs.c.state.in_(_NOT_DONE))
                    .group_by(jobs.c.state)
                )
            ).all()
        )
        write_rows = (
            await db.execute(
                select(outbox.c.target, outbox.c.state, func.count(), func.min(outbox.c.created_at))
                .where(outbox.c.state.in_(_WAITING))
                .group_by(outbox.c.target, outbox.c.state)
            )
        ).all()
        # An entry is about the target of its write, or else the source of its job.
        about = func.coalesce(outbox.c.target, jobs.c.source)
        dlq_counts = dict(
            (
                await db.execute(
                    select(about, func.count())
                    .select_from(
                        dlq.outerjoin(outbox, dlq.c.outbox_id == outbox.c.id).outerjoin(
                            jobs, dlq.c.job_id == jobs.c.id
                        )
                    )
                    .where(dlq.c.state == DlqState.OPEN)
                    .group_by(about)
                )
            ).all()
        )
        breakers = (await db.execute(select(target_health.c.system, target_health.c.breaker))).all()
        ai: dict[str, int | None] = {
            "documents": await db.scalar(
                select(func.count())
                .select_from(documents)
                .where(documents.c.state.in_((DocumentState.QUEUED, DocumentState.RUNNING)))
            ),
            "proposals": await db.scalar(
                select(func.count())
                .select_from(proposals)
                .where(proposals.c.state == ProposalState.PENDING)
            ),
            "listing_checks": await db.scalar(
                select(func.count())
                .select_from(listing_checks)
                .where(listing_checks.c.state == ListingCheckState.CHECKING)
            ),
        }

    for state in _NOT_DONE:
        JOBS_WAITING.labels(state.value).set(job_counts.get(state, 0))
    _reset(WRITES_WAITING)
    _reset(OLDEST_WRITE)
    for target, state, count, oldest in write_rows:
        WRITES_WAITING.labels(target, state).set(count)
        if state == OutboxState.PENDING:
            OLDEST_WRITE.labels(target).set(max((now - oldest).total_seconds(), 0.0))
    _reset(DLQ_OPEN)
    for system, count in dlq_counts.items():
        DLQ_OPEN.labels(system or "unknown").set(count)
    for system, breaker in breakers:
        BREAKER.labels(system).set(_BREAKER_VALUE[BreakerState(breaker)])
    for kind, waiting in ai.items():
        AI_WAITING.labels(kind).set(waiting or 0)


def _reset(gauge: Gauge) -> None:
    """Set every label seen before to 0, so an emptied queue reads 0 and not its last size."""
    for labels in list(gauge._metrics):  # prometheus_client has no public way to list them
        gauge.labels(*labels).set(0)


async def run(engine: AsyncEngine, stop: asyncio.Event, every: float = REFRESH_SECONDS) -> None:
    while not stop.is_set():
        try:
            await refresh(engine)
        except Exception:
            log.exception("gauges_not_refreshed")  # a database restart; the next round reads again
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), every)
