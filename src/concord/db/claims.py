"""Claiming rows of work. A claim is a lease: if its worker dies, it runs out and others take over.

Each claim has a unique token. Before saving a result, a worker checks that the row still has its
token, so one that was frozen for longer than its lease can't overwrite its successor's work.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Table, and_, case, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from concord.db.schema import JobKind, JobState, OutboxState, jobs, outbox, target_health
from concord.models import Fields, System


class LostClaimError(Exception):
    """The lease ran out and someone else has taken over."""


@dataclass(frozen=True)
class Job:
    id: int
    kind: JobKind
    source: System
    resource_id: str
    inbox_id: int | None
    correlation_id: UUID
    attempts: int
    attempt_log: list[Fields]
    claimed_by: str
    min_version: int | None
    seen_hash: str | None
    claimed_at: datetime


@dataclass(frozen=True)
class Write:
    id: int
    deal_id: UUID
    target: System
    fields: Fields
    idempotency_key: str
    job_id: int | None
    correlation_id: UUID
    attempts: int
    attempt_log: list[Fields]
    claimed_by: str


NO_CLAIM = {"claimed_by": None, "claimed_until": None}


def in_seconds(seconds: float) -> Any:
    return func.now() + func.make_interval(0, 0, 0, 0, 0, 0, seconds)


def _claim(worker: str, lease_seconds: float, table: Table, busy: str) -> dict[str, Any]:
    return {
        "state": busy,
        "claimed_by": f"{worker}/{uuid4().hex}",
        "claimed_until": in_seconds(lease_seconds),
        # Taking over from a dead worker counts as an attempt, in case the work is what killed it.
        "attempts": table.c.attempts + case((table.c.state == busy, 1), else_=0),
    }


def _may_call(system: Any) -> Any:
    """False while the system is paused, so that its work waits without being touched."""
    health = target_health.c
    return ~exists().where(health.system == system, health.blocked_until > func.now())


async def claim_job(engine: AsyncEngine, worker: str, lease_seconds: float) -> Job | None:
    running = jobs.alias()
    is_running_elsewhere = exists().where(
        running.c.state == JobState.RUNNING,
        running.c.source == jobs.c.source,
        running.c.resource_id == jobs.c.resource_id,
        running.c.id != jobs.c.id,
    )
    candidate = (
        select(jobs.c.id, jobs.c.kind, jobs.c.source, jobs.c.resource_id)
        .where(
            or_(
                and_(jobs.c.state == JobState.QUEUED, jobs.c.run_after <= func.now()),
                and_(jobs.c.state == JobState.RUNNING, jobs.c.claimed_until < func.now()),
            ),
            ~is_running_elsewhere,
            _may_call(jobs.c.source),
        )
        .order_by(jobs.c.run_after, jobs.c.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    while True:
        async with engine.connect() as db:
            found = (await db.execute(candidate)).one_or_none()
            if found is None:
                return None
            # Two workers can hold two jobs for the same record at this point. One of them gets this
            # lock, and the update below sees the other's result because it takes a fresh snapshot.
            lock = func.hashtextextended(f"{found.source}:{found.resource_id}", 0)
            if not await db.scalar(select(func.pg_try_advisory_xact_lock(lock))):
                continue
            claimed = (
                await db.execute(
                    update(jobs)
                    .where(jobs.c.id == found.id, ~is_running_elsewhere)
                    .values(_claim(worker, lease_seconds, jobs, JobState.RUNNING))
                    .returning(*(jobs.c[name] for name in _JOB_COLUMNS), func.now())
                )
            ).one_or_none()
            if claimed is None:
                continue
            job = Job(*claimed)
            expected = await _absorb(db, found)
            if expected is not None and (job.min_version or 0) < expected[0]:
                version, seen_hash = expected
                await db.execute(
                    update(jobs)
                    .where(jobs.c.id == job.id)
                    .values(min_version=version, seen_hash=seen_hash)
                )
                job = replace(job, min_version=version, seen_hash=seen_hash)
            await db.commit()
            return job


async def _absorb(db: AsyncConnection, job: Any) -> tuple[int, str | None] | None:
    """Finish the other waiting jobs for this record. We are about to read its current state, which
    includes whatever those jobs were about. Returns the newest version they expected to read, with
    what the record said at that version if they knew."""
    waiting = (
        select(jobs.c.id)
        .where(
            jobs.c.state == JobState.QUEUED,
            jobs.c.kind == job.kind,
            jobs.c.source == job.source,
            jobs.c.resource_id == job.resource_id,
            jobs.c.id != job.id,
        )
        .with_for_update(skip_locked=True)
    )
    absorbed = await db.execute(
        update(jobs)
        .where(jobs.c.id.in_(waiting))
        .values(state=JobState.DONE, finished_at=func.now(), absorbed_by=job.id)
        .returning(jobs.c.min_version, jobs.c.seen_hash)
    )
    expected = [(version, seen) for version, seen in absorbed if version is not None]
    return max(expected, key=lambda pair: pair[0], default=None)


async def claim_write(engine: AsyncEngine, worker: str, lease_seconds: float) -> Write | None:
    sending = outbox.alias()
    is_sending = exists().where(
        sending.c.state == OutboxState.SENDING,
        sending.c.deal_id == outbox.c.deal_id,
        sending.c.target == outbox.c.target,
        sending.c.id != outbox.c.id,
    )
    candidate = (
        select(outbox.c.id)
        .where(
            or_(
                and_(outbox.c.state == OutboxState.PENDING, outbox.c.next_attempt_at <= func.now()),
                and_(outbox.c.state == OutboxState.SENDING, outbox.c.claimed_until < func.now()),
            ),
            ~is_sending,
            _may_call(outbox.c.target),
        )
        .order_by(outbox.c.next_attempt_at, outbox.c.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    async with engine.begin() as db:
        found = await db.scalar(candidate)
        if found is None:
            return None
        # At most one write per record is pending, so unlike jobs these can't race each other.
        claimed = await db.execute(
            update(outbox)
            .where(outbox.c.id == found)
            .values(_claim(worker, lease_seconds, outbox, OutboxState.SENDING))
            .returning(*(outbox.c[name] for name in _WRITE_COLUMNS))
        )
        return Write(*claimed.one())


_JOB_COLUMNS = (
    "id",
    "kind",
    "source",
    "resource_id",
    "inbox_id",
    "correlation_id",
    "attempts",
    "attempt_log",
    "claimed_by",
    "min_version",
    "seen_hash",
)
_WRITE_COLUMNS = (
    "id",
    "deal_id",
    "target",
    "fields",
    "idempotency_key",
    "job_id",
    "correlation_id",
    "attempts",
    "attempt_log",
    "claimed_by",
)


async def update_claimed(db: AsyncConnection, work: Job | Write, **values: Any) -> None:
    """Save the result of our work and give up the claim, if it is still ours."""
    table = jobs if isinstance(work, Job) else outbox
    saved = await db.execute(
        update(table)
        .where(table.c.id == work.id, table.c.claimed_by == work.claimed_by)
        .values(NO_CLAIM | values)
    )
    if saved.rowcount != 1:
        raise LostClaimError(f"{table.name} {work.id}")
