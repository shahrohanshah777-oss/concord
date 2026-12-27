"""Delivers planned writes, one at a time per record, until they succeed or can't."""

import asyncio
from collections.abc import Mapping
from contextlib import suppress

import structlog
from sqlalchemy import case, exists, func, select
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from concord.adapters.base import Adapter, CallError, NotSentError, PermanentError, RecordGoneError
from concord.db.claims import LostClaimError, Write, claim_write, in_seconds, update_claimed
from concord.db.records import (
    about_same_record,
    add_dead_letter,
    audit,
    close_dead_letters,
    lock_deal,
    queue_job,
)
from concord.db.schema import JobKind, OutboxState, inbox, jobs, mappings, outbox
from concord.metrics import SYNC_LAG, WRITE_RESPONSES, WRITES
from concord.models import System
from concord.ownership import fields_owned_by, fields_written_to
from concord.retry import RetryPolicy, assess
from concord.worker.planner import as_json, fields_hash

log = structlog.get_logger()


class Dispatcher:
    def __init__(
        self,
        engine: AsyncEngine,
        adapters: Mapping[System, Adapter],
        retry: RetryPolicy,
        lease_seconds: float,
    ) -> None:
        self._engine = engine
        self._adapters = adapters
        self._retry = retry
        self._lease_seconds = lease_seconds

    async def run_next(self, worker: str) -> bool:
        """Deliver one write. Returns False if there was none to do."""
        write = await claim_write(self._engine, worker, self._lease_seconds)
        if write is None:
            return False
        with structlog.contextvars.bound_contextvars(
            correlation_id=str(write.correlation_id),
            write_id=write.id,
            deal_id=str(write.deal_id),
            target=write.target,
        ):
            try:
                async with asyncio.timeout(self._lease_seconds * 0.75):
                    lag = await self._deliver(write)
                outcome = "delivered"
                WRITE_RESPONSES.labels(write.target, "ok").inc()
                if lag is not None:
                    SYNC_LAG.labels(write.target).observe(lag)
            except asyncio.CancelledError:
                await asyncio.shield(self._put_back(write))
                raise
            except LostClaimError:
                outcome = "lost_claim"
            except RecordGoneError as error:
                WRITE_RESPONSES.labels(write.target, _answer(error)).inc()
                outcome = await self._record_gone(write, error)
            except Exception as error:
                WRITE_RESPONSES.labels(write.target, _answer(error)).inc()
                outcome = await self._fail(write, error)
            WRITES.labels(write.target, outcome).inc()
            log.info("write_finished", outcome=outcome)
        return True

    async def _deliver(self, write: Write) -> float | None:
        """Write, and return the sync lag in seconds, if the write answers a webhook."""
        if write.attempts >= self._retry.max_attempts:
            raise PermanentError(f"gave up after {write.attempts} attempts without a result")
        async with self._engine.begin() as db:
            deal = await lock_deal(db, write.deal_id)
            external_id = await db.scalar(
                select(mappings.c.external_id).where(
                    mappings.c.deal_id == write.deal_id, mappings.c.system == write.target
                )
            )
        if deal is None:
            raise PermanentError(f"there is no deal {write.deal_id}")
        values = as_json(deal)
        owned = {name: values[name] for name in fields_owned_by(write.target)}

        external_id = await self._adapters[write.target].write(
            write.deal_id, external_id, write.fields, owned, write.idempotency_key
        )

        async with self._engine.begin() as db:
            await lock_deal(db, write.deal_id)
            await update_claimed(
                db, write, state=OutboxState.DELIVERED, delivered_at=func.clock_timestamp()
            )
            lag = await _lag(db, write)
            await close_dead_letters(db, write)
            # Of the copies only, which echo detection compares. An approved proposal also writes
            # a field the target owns (docs/decisions/0014), and a write to WordPress carries the
            # listing guardrail's verdict (0016).
            copied = fields_written_to(write.target)
            copies = {k: v for k, v in write.fields.items() if k in copied}
            written = {"external_id": external_id, "last_written_hash": fields_hash(copies)}
            await db.execute(
                upsert(mappings)
                .values(deal_id=write.deal_id, system=write.target, **written)
                .on_conflict_do_update(
                    index_elements=["deal_id", "system"],
                    set_=written
                    | {
                        "updated_at": func.now(),
                        # A recreated record has nothing to do with the old one's versions.
                        "last_applied_version": case(
                            (mappings.c.external_id == external_id, mappings.c.last_applied_version)
                        ),
                    },
                )
            )
            await audit(
                db,
                "write",
                deal_id=write.deal_id,
                system=write.target,
                correlation_id=write.correlation_id,
                details={"external_id": external_id, "fields": write.fields},
            )
        return lag

    async def _record_gone(self, write: Write, error: RecordGoneError) -> str:
        """Nothing left to write to. Look at the record again, in case its deletion is news."""
        async with self._engine.begin() as db:
            await lock_deal(db, write.deal_id)
            external_id = await db.scalar(
                select(mappings.c.external_id).where(
                    mappings.c.deal_id == write.deal_id, mappings.c.system == write.target
                )
            )
            try:
                await update_claimed(db, write, state=OutboxState.SUPERSEDED)
            except LostClaimError:
                return "lost_claim"
            if external_id is not None:
                await queue_job(
                    db, JobKind.SYNC_RECORD, write.target, external_id, write.correlation_id
                )
        log.info("record_gone", reason=str(error))
        return "record_gone"

    async def _put_back(self, write: Write) -> None:
        async with self._engine.begin() as db:
            await lock_deal(db, write.deal_id)
            replaced = await self._is_replaced(db, write)
            state = OutboxState.SUPERSEDED if replaced else OutboxState.PENDING
            with suppress(LostClaimError):
                await update_claimed(db, write, state=state, next_attempt_at=func.now())

    async def _fail(self, write: Write, error: Exception) -> str:
        failure = assess(error, write.attempts, write.attempt_log, self._retry)
        values = {"attempts": failure.attempts, "attempt_log": failure.attempt_log}
        async with self._engine.begin() as db:
            await lock_deal(db, write.deal_id)
            try:
                if await self._is_replaced(db, write):
                    # A newer write for this record is waiting and covers everything in this one.
                    await update_claimed(db, write, state=OutboxState.SUPERSEDED, **values)
                    return "superseded"
                if failure.retry_in is not None:
                    due = in_seconds(failure.retry_in)
                    await update_claimed(
                        db, write, state=OutboxState.PENDING, next_attempt_at=due, **values
                    )
                    return "retry"
                await update_claimed(db, write, state=OutboxState.DEAD, **values)
            except LostClaimError:
                return "lost_claim"
            log.error("write_dead", error=failure.error)
            event = (
                select(inbox.c.payload)
                .join(jobs, jobs.c.inbox_id == inbox.c.id)
                .where(jobs.c.id == write.job_id)
            )
            await add_dead_letter(
                db,
                about_same_record(write),
                outbox_id=write.id,
                deal_id=write.deal_id,
                error=failure.error,
                event=await db.scalar(event),
                planned_write={"target": write.target, "fields": write.fields},
                attempt_log=failure.attempt_log,
                correlation_id=write.correlation_id,
            )
        return "dead"

    async def _is_replaced(self, db: AsyncConnection, write: Write) -> bool:
        query = exists().where(
            outbox.c.deal_id == write.deal_id,
            outbox.c.target == write.target,
            outbox.c.state == OutboxState.PENDING,
        )
        return bool(await db.scalar(select(query)))


def _answer(error: Exception) -> str:
    """The status label of a failed attempt."""
    if isinstance(error, NotSentError):
        return "not_sent"
    if isinstance(error, CallError) and error.status is not None:
        return str(error.status)
    return "none"


async def _lag(db: AsyncConnection, write: Write) -> float | None:
    """Seconds since the oldest webhook behind this write was received.

    A job that absorbed later jobs for the same record answers their webhooks too. Writes queued
    by reconciliation, a replay or an approved proposal answer none, and have no lag.
    """
    if write.job_id is None:
        return None
    oldest = (
        select(func.min(inbox.c.received_at))
        .select_from(jobs.join(inbox, jobs.c.inbox_id == inbox.c.id))
        .where((jobs.c.id == write.job_id) | (jobs.c.absorbed_by == write.job_id))
        .scalar_subquery()
    )
    seconds = await db.scalar(select(func.extract("epoch", func.clock_timestamp() - oldest)))
    return None if seconds is None else float(seconds)
