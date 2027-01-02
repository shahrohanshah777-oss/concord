"""Reads every record of every system, and queues a job for each one that isn't as it should be.

It only finds differences. Repairs are ordinary jobs, which read the record again before they change
anything, so an edit made after we looked is safe. docs/decisions/0009 explains why.
"""

import asyncio
import time
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy import ARRAY, ColumnElement, any_, func, insert, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from concord.adapters.base import Adapter, Page, RetryableError, Snapshot
from concord.db.records import lock_deal, parse_deal, queue_job
from concord.db.schema import (
    JobKind,
    JobState,
    OutboxState,
    deals,
    jobs,
    mappings,
    outbox,
    reconcile_runs,
)
from concord.metrics import DRIFT, RECONCILE_RUNS
from concord.models import System
from concord.reconcile.judge import Known, is_believable, judge
from concord.reconcile.report import Finding, Kind, Report
from concord.retry import RetryPolicy, describe

# Any number will do, as long as nothing else in this database uses it.
LOCK = 7_262_001

log = structlog.get_logger()


class AlreadyRunningError(Exception):
    """One reconciliation at a time: two would report and repair the same things twice."""


class Reconciler:
    def __init__(
        self,
        engine: AsyncEngine,
        adapters: Mapping[System, Adapter],
        retry: RetryPolicy,
        patience_seconds: float = 300,
    ) -> None:
        self._engine = engine
        self._adapters = adapters
        self._retry = retry
        # How long to keep asking for one page. Longer than a pause for a rate limit.
        self._patience_seconds = patience_seconds

    async def run(self, *, dry_run: bool = False, accept_missing: bool = False) -> Report:
        async with self._only_one():
            report = await self._start(dry_run=dry_run)
            with structlog.contextvars.bound_contextvars(
                correlation_id=str(report.correlation_id), run_id=report.run_id
            ):
                # Each system is compared with Concord's copy and not with the other two, so one
                # that is down doesn't keep us from checking the rest.
                for system in System:
                    await self._check(system, report, accept_missing=accept_missing)
                await self._finish(report)
        return report

    async def _check(self, system: System, report: Report, *, accept_missing: bool) -> None:
        started = await self._now()
        seen: set[str] = set()
        next_page: str | None = None
        report.records_read[system] = 0
        while True:
            since = await self._now()
            try:
                page = await self._read(system, next_page)
            except Exception as error:  # also an answer that makes no sense, such as an error page
                # What we read counts. What we didn't read isn't missing.
                report.errors[system] = describe(error)
                log.error("reconcile_incomplete", system=system, error=report.errors[system])
                return
            seen.update(snapshot.external_id for snapshot in page.snapshots)
            report.records_read[system] = len(seen)
            await self._compare(system, page.snapshots, since, report)
            if page.next_page is None:
                break
            next_page = page.next_page
        await self._find_missing(system, seen, started, report, accept_missing=accept_missing)

    async def _read(self, system: System, next_page: str | None) -> Page:
        attempts = 0
        give_up_at = time.monotonic() + self._patience_seconds
        while True:
            try:
                return await self._adapters[system].list_page(next_page)
            except RetryableError as error:
                attempts += error.counts
                pause = self._retry.next_try(error, attempts)
                if pause is None or time.monotonic() + pause > give_up_at:
                    raise
                await asyncio.sleep(pause)

    async def _compare(
        self, system: System, snapshots: list[Snapshot], since: datetime, report: Report
    ) -> None:
        async with self._engine.begin() as db:
            # In this order, so that work which finishes while we look shows up in one of the two.
            queued = await _queued(db, system, {found.external_id for found in snapshots})
            known = await _load(db, system, snapshots)
            in_doubt = await _in_doubt(db, system, {k.deal.deal_id for k in known.values()}, since)
            for snapshot in snapshots:
                record = snapshot.external_id
                ours = known.get(record) or known.get(str(snapshot.deal_id))
                doubtful = ours is not None and ours.deal.deal_id in in_doubt
                verdict = judge(system, snapshot, ours, in_doubt=doubtful)
                if not verdict.findings and not verdict.jobs:
                    continue

                if ours is not None and ours.external_id == record:
                    moving = ours.touched_at is not None and ours.touched_at >= since
                else:
                    moving = doubtful  # it may be what our own write has just created
                # A job reads the record again before acting. It must not take an older copy for it.
                seen = snapshot
                if moving or record in queued or not verdict.findings:
                    report.rechecked += 1
                    await self._repair(db, report, JobKind.SYNC_RECORD, system, record, seen)
                    continue

                report.findings += verdict.findings
                if JobKind.SYNC_RECORD in verdict.jobs:
                    if verdict.forget_version and ours is not None and not report.dry_run:
                        await _forget_version(db, system, ours)
                    await self._repair(db, report, JobKind.SYNC_RECORD, system, record, seen)
                if JobKind.PUSH_RECORD in verdict.jobs and ours is not None:
                    deal_id = str(ours.deal.deal_id)
                    await self._repair(db, report, JobKind.PUSH_RECORD, system, deal_id)

    async def _find_missing(
        self,
        system: System,
        seen: set[str],
        started: datetime,
        report: Report,
        *,
        accept_missing: bool,
    ) -> None:
        link = (mappings.c.deal_id == deals.c.deal_id) & (mappings.c.system == system)
        query = (
            select(deals.c.deal_id, *_LINK)
            .select_from(deals.outerjoin(mappings, link))
            .where(mappings.c.deleted_at.is_(None))
            .order_by(deals.c.created_at, deals.c.deal_id)
        )
        async with self._engine.begin() as db:
            rows = (await db.execute(query)).all()
            linked = [row for row in rows if row.external_id is not None]
            lost = [row for row in linked if row.external_id not in seen]
            queued = await _queued(db, system, {row.external_id for row in lost})
            hold_back = not accept_missing and not is_believable(len(lost), known=len(linked))
            if hold_back:
                report.held_back[system] = len(lost)
                log.error("reconcile_held_back", system=system, missing=len(lost))
            for row in lost:
                if row.external_id in queued or row.updated_at >= started:
                    report.rechecked += 1
                else:
                    if hold_back:
                        repair = None
                    elif system is System.CRM:
                        repair = "withdraw the deal"
                    else:
                        repair = "create it again"
                    report.findings.append(_missing(system, row, "was deleted", repair))
                if not hold_back:
                    await self._repair(db, report, JobKind.SYNC_RECORD, system, row.external_id)

            if system is System.CRM:
                return  # where deals come from, so Concord never creates one there
            never = [row for row in rows if row.external_id is None]
            in_doubt = await _in_doubt(db, system, {row.deal_id for row in never}, started)
            for row in never:
                if row.deal_id not in in_doubt:
                    report.findings.append(_missing(system, row, "was never created", "create it"))
                    await self._repair(db, report, JobKind.PUSH_RECORD, system, str(row.deal_id))

    async def _repair(
        self,
        db: AsyncConnection,
        report: Report,
        kind: JobKind,
        system: System,
        record: str,
        seen: Snapshot | None = None,
    ) -> None:
        if report.dry_run:
            return
        await queue_job(
            db,
            kind,
            system,
            record,
            report.correlation_id,
            min_version=seen.version if seen else None,
            seen_hash=seen.content_hash() if seen else None,
        )

    async def _start(self, *, dry_run: bool) -> Report:
        correlation_id = uuid4()
        async with self._engine.begin() as db:
            # We hold the lock, so whoever started these is gone.
            await db.execute(
                update(reconcile_runs)
                .where(reconcile_runs.c.finished_at.is_(None))
                .values(finished_at=func.now(), error="interrupted")
            )
            run = (
                await db.execute(
                    insert(reconcile_runs)
                    .values(dry_run=dry_run, correlation_id=correlation_id)
                    .returning(reconcile_runs.c.id, reconcile_runs.c.started_at)
                )
            ).one()
        return Report(
            run_id=run.id,
            correlation_id=correlation_id,
            dry_run=dry_run,
            started_at=run.started_at,
        )

    async def _finish(self, report: Report) -> None:
        report.finished_at = await self._now()
        error = "; ".join(f"{system}: {problem}" for system, problem in report.errors.items())
        async with self._engine.begin() as db:
            await db.execute(
                update(reconcile_runs)
                .where(reconcile_runs.c.id == report.run_id)
                .values(
                    finished_at=report.finished_at,
                    report=report.model_dump(mode="json"),
                    error=error or None,
                )
            )
        if not report.dry_run:
            RECONCILE_RUNS.labels("incomplete" if error else "complete").inc()
            for finding in report.findings:
                DRIFT.labels(finding.system, finding.kind).inc()
        log.info(
            "reconcile_finished",
            dry_run=report.dry_run,
            records_read=report.records_read,
            findings=len(report.findings),
            rechecked=report.rechecked,
        )

    async def _now(self) -> datetime:
        """The database's clock, because it is what the rows we compare with were written by."""
        async with self._engine.connect() as db:
            now: datetime = (await db.execute(select(func.clock_timestamp()))).scalar_one()
        return now

    @asynccontextmanager
    async def _only_one(self) -> AsyncIterator[None]:
        async with self._engine.connect() as db:
            await db.execution_options(isolation_level="AUTOCOMMIT")
            if not await db.scalar(select(func.pg_try_advisory_lock(LOCK))):
                raise AlreadyRunningError("another reconciliation is still running")
            try:
                yield
            finally:
                try:
                    await db.execute(select(func.pg_advisory_unlock(LOCK)))
                finally:
                    # Closing the connection would free it too, also if we were killed, but only
                    # after Postgres notices. This is for when unlocking didn't work.
                    await db.invalidate()


_LINK = (
    mappings.c.external_id,
    mappings.c.last_applied_version,
    mappings.c.last_written_hash,
    mappings.c.deleted_at,
    mappings.c.updated_at,
)


async def _load(db: AsyncConnection, system: System, snapshots: list[Snapshot]) -> dict[str, Known]:
    """Everything we know about these records, by the record's id and by the deal's."""
    records = _among(mappings.c.external_id, {found.external_id for found in snapshots})
    claimed = _among(deals.c.deal_id, {found.deal_id for found in snapshots if found.deal_id})
    wanted = (
        select(mappings.c.deal_id)
        .where(mappings.c.system == system, records)
        .union(select(deals.c.deal_id).where(claimed))
    )
    link = (mappings.c.deal_id == deals.c.deal_id) & (mappings.c.system == system)
    query = (
        select(deals.c.deal_id, deals.c.fields, *_LINK)
        .select_from(deals.outerjoin(mappings, link))
        .where(deals.c.deal_id.in_(wanted))
    )
    known: dict[str, Known] = {}
    for row in await db.execute(query):
        ours = Known(
            deal=parse_deal(row.deal_id, row.fields),
            external_id=row.external_id,
            last_applied_version=row.last_applied_version,
            last_written_hash=row.last_written_hash,
            deleted=row.deleted_at is not None,
            touched_at=row.updated_at,
        )
        known[str(row.deal_id)] = ours
        if row.external_id is not None:
            known[row.external_id] = ours
    return known


async def _queued(db: AsyncConnection, system: System, records: set[str]) -> set[str]:
    """The records that a job is about to read, or is reading."""
    query = select(jobs.c.resource_id).where(
        jobs.c.source == system,
        _among(jobs.c.resource_id, records),
        or_(jobs.c.state == JobState.QUEUED, jobs.c.state == JobState.RUNNING),
    )
    return set(await db.scalars(query))


async def _in_doubt(
    db: AsyncConnection, system: System, deal_ids: set[UUID], since: datetime
) -> set[UUID]:
    """The deals with a write to this system that is unfinished, or was confirmed since then."""
    query = select(outbox.c.deal_id).where(
        outbox.c.target == system,
        _among(outbox.c.deal_id, deal_ids),
        or_(
            outbox.c.state == OutboxState.PENDING,
            outbox.c.state == OutboxState.SENDING,
            outbox.c.delivered_at >= since,
        ),
    )
    return set(await db.scalars(query))


async def _forget_version(db: AsyncConnection, system: System, known: Known) -> None:
    await lock_deal(db, known.deal.deal_id)
    await db.execute(
        update(mappings)
        .where(
            mappings.c.deal_id == known.deal.deal_id,
            mappings.c.system == system,
            mappings.c.last_applied_version == known.last_applied_version,
        )
        .values(last_applied_version=None)
    )


def _among(column: Any, values: Collection[Any]) -> ColumnElement[bool]:
    """Like in_(), but with one parameter instead of one per value, whose number is limited."""
    return column == any_(literal(list(values), ARRAY(column.type)))  # type: ignore[no-any-return]


def _missing(system: System, row: Any, problem: str, repair: str | None) -> Finding:
    return Finding(
        system=system,
        kind=Kind.MISSING,
        external_id=row.external_id,
        deal_id=row.deal_id,
        problem=problem,
        repair=repair,
    )
