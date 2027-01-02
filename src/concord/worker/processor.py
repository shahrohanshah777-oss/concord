"""Works on jobs: fetch the current record, decide what it means, plan the writes.

Network calls happen before the transaction, never inside it. The transaction then saves the new
state of the deal, the planned writes and the end of the job together, or none of them.
"""

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from typing import Any, assert_never
from uuid import UUID, uuid4

import structlog
from pydantic import ValidationError
from sqlalchemy import delete, exists, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from concord.adapters.base import Adapter, PermanentError, RetryableError, Snapshot
from concord.adapters.lists import ListsAdapter
from concord.ai.guardrail.store import refresh_check
from concord.db.claims import Job, LostClaimError, claim_job, in_seconds, update_claimed
from concord.db.records import (
    about_same_record,
    add_dead_letter,
    audit,
    find_mapping,
    finish_job,
    lock_deal,
    queue_writes,
    refused_write_waits,
    save_deal,
)
from concord.db.schema import (
    JobKind,
    JobState,
    OutboxState,
    inbox,
    jobs,
    mappings,
    outbox,
    source_cursors,
)
from concord.metrics import JOBS
from concord.models import PropertyDeal, Stage, System
from concord.retry import RetryPolicy, assess
from concord.worker.planner import Link, changed_targets, changes_between, plan_sync

# How long to wait before judging a difference again that one of our own writes may explain.
LOOK_AGAIN_SECONDS = 1.0

log = structlog.get_logger()


class InvalidRecordError(PermanentError):
    """The owner of a field holds a value we can't accept. Someone has to correct it there."""

    def __init__(self, error: ValidationError, snapshot: Snapshot) -> None:
        problems = (
            f"{'.'.join(map(str, problem['loc'])) or 'record'}: {problem['msg']}"
            for problem in error.errors()
        )
        super().__init__("; ".join(problems))
        self.snapshot = snapshot


class StaleReadError(RetryableError):
    """The record we read is older than one that was already seen: a copy that lags behind answered.
    Applying it would do nothing, and the change we were told about would be lost."""

    def __init__(self, read: int, expected: int | None) -> None:
        super().__init__(f"read version {read}, but version {expected} exists")


class SameVersionOtherValuesError(RetryableError):
    """The record we read has the version a scan saw, but not what it said then.

    Versions with milliseconds can be shared by two edits, so this may be the older copy. It is
    tried again like any lagging read; a last attempt takes it, since it may be a later edit.
    """

    def __init__(self, version: int) -> None:
        super().__init__(f"read version {version} with other values than a scan saw in it")


class Processor:
    def __init__(
        self,
        engine: AsyncEngine,
        adapters: Mapping[System, Adapter],
        lists: ListsAdapter,
        retry: RetryPolicy,
        lease_seconds: float,
        *,
        model_reads_listings: bool = False,
    ) -> None:
        self._engine = engine
        self._adapters = adapters
        self._lists = lists
        self._retry = retry
        self._lease_seconds = lease_seconds
        # Whether the AI worker reads listing copy after the rules, so the rules' verdict waits.
        self._model_reads_listings = model_reads_listings

    async def run_next(self, worker: str) -> bool:
        """Work on one job. Returns False if there was none to do."""
        job = await claim_job(self._engine, worker, self._lease_seconds)
        if job is None:
            return False
        with structlog.contextvars.bound_contextvars(
            correlation_id=str(job.correlation_id), job_id=job.id, source=job.source
        ):
            try:
                # Stop well before the lease runs out, while the job is still ours to fail.
                async with asyncio.timeout(self._lease_seconds * 0.75):
                    outcome = await self._process(job)
            except asyncio.CancelledError:
                await asyncio.shield(self._requeue(job))
                raise
            except LostClaimError:
                outcome = "lost_claim"
            except Exception as error:
                outcome = await self._fail(job, error)
            JOBS.labels(job.source, outcome).inc()
            log.info("job_finished", kind=job.kind, resource_id=job.resource_id, outcome=outcome)
        return True

    async def _process(self, job: Job) -> str:
        if job.attempts >= self._retry.max_attempts:
            raise PermanentError(f"gave up after {job.attempts} attempts without a result")
        match job.kind:
            case JobKind.SYNC_RECORD:
                return await self._sync_record(job)
            case JobKind.PULL_CHANGES:
                return await self._pull_changes(job)
            case JobKind.PUSH_RECORD:
                return await self._push_record(job)
            case _:
                assert_never(job.kind)

    async def _sync_record(self, job: Job) -> str:
        snapshot = await self._adapters[job.source].fetch(job.resource_id)
        if snapshot is not None and snapshot.version < (job.min_version or 0):
            raise StaleReadError(snapshot.version, job.min_version)
        ambiguous = (
            snapshot is not None
            and job.seen_hash is not None
            and snapshot.version == job.min_version
            and snapshot.content_hash() != job.seen_hash
        )
        if ambiguous and job.attempts + 1 < self._retry.max_attempts:
            raise SameVersionOtherValuesError(job.min_version or 0)
        async with self._engine.begin() as db:
            if snapshot is None:
                outcome = await self._record_deleted(db, job)
            else:
                outcome = await self._record_found(db, job, snapshot)
                if ambiguous and (mapping := await find_mapping(db, job.source, job.resource_id)):
                    await self._audit(
                        db,
                        job,
                        "ambiguous_read_accepted",
                        mapping.deal_id,
                        version=snapshot.version,
                    )
            if outcome == "look_again":
                await update_claimed(
                    db, job, state=JobState.QUEUED, run_after=in_seconds(LOOK_AGAIN_SECONDS)
                )
            else:
                await finish_job(db, job)
        return outcome

    async def _record_found(self, db: AsyncConnection, job: Job, snapshot: Snapshot) -> str:
        source = job.source
        mapping = await find_mapping(db, source, snapshot.external_id)
        deal_id = mapping.deal_id if mapping else snapshot.deal_id
        deal = await lock_deal(db, deal_id) if deal_id else None
        mapping = await find_mapping(db, source, snapshot.external_id)  # now that nobody changes it
        is_new = deal is None and source is System.CRM

        is_other_record = deal is not None and await self._has_record(db, deal.deal_id, source)
        if mapping is None and not is_new and (deal is None or is_other_record):
            # Not created by Concord, or a copy of an item that was. Not ours to touch.
            return "orphan"
        if mapping is not None and snapshot.version < (mapping.last_applied_version or 0):
            return "stale"

        if deal is None:
            # Never published or written as it is: the CRM's own values replace these below.
            deal = _blank_deal(deal_id or uuid4(), snapshot)
        link = Link(
            last_written_hash=mapping.last_written_hash if mapping else None,
            write_in_doubt=await self._is_write_in_doubt(db, deal.deal_id, job),
        )
        try:
            plan = plan_sync(source, snapshot.fields, deal, link, new=is_new)
        except ValidationError as error:
            raise InvalidRecordError(error, snapshot) from error
        write_to = plan.write_to
        if snapshot.deal_id != deal.deal_id and not plan.look_again:
            write_to |= {source}  # the record doesn't carry our id yet, or someone changed it

        await save_deal(db, plan.deal)
        if await refresh_check(
            db,
            plan.deal,
            model_reviews=self._model_reads_listings,
            correlation_id=job.correlation_id,
        ) and not await refused_write_waits(db, plan.deal.deal_id, System.WORDPRESS):
            write_to |= {System.WORDPRESS}  # the copy there has a new verdict
        values = {"last_applied_version": snapshot.version, "deleted_at": None}
        await db.execute(
            upsert(mappings)
            .values(deal_id=deal.deal_id, system=source, external_id=snapshot.external_id, **values)
            .on_conflict_do_update(
                index_elements=["deal_id", "system"], set_=values | {"updated_at": func.now()}
            )
        )
        await queue_writes(db, plan.deal, write_to, job)
        changes = changes_between(deal, plan.deal)
        if is_new:
            await self._audit(db, job, "deal_created", deal.deal_id)
        elif changes:
            await self._audit(db, job, "deal_changed", deal.deal_id, fields=changes)
        if plan.conflicts:
            await self._audit(db, job, "conflict", deal.deal_id, fields=plan.conflicts)
        if plan.look_again:
            return "look_again"
        return "applied" if write_to or is_new or changes else "echo"

    async def _record_deleted(self, db: AsyncConnection, job: Job) -> str:
        mapping = await find_mapping(db, job.source, job.resource_id)
        if mapping is None:
            return "unknown"
        deal = await lock_deal(db, mapping.deal_id)
        mapping = await find_mapping(db, job.source, job.resource_id)
        if deal is None or mapping is None or mapping.deleted_at is not None:
            return "unknown"

        is_ours = mappings.c.deal_id == deal.deal_id, mappings.c.system == job.source
        if job.source is System.CRM:
            # The CRM decides whether a deal exists. Without it there, the deal is off.
            withdrawn = deal.model_copy(update={"stage": Stage.WITHDRAWN})
            await save_deal(db, withdrawn)
            await db.execute(update(mappings).where(*is_ours).values(deleted_at=func.now()))
            await queue_writes(db, withdrawn, changed_targets(deal, withdrawn, job.source), job)
            await self._audit(db, job, "deal_deleted", deal.deal_id)
        else:
            await db.execute(delete(mappings).where(*is_ours))
            await queue_writes(db, deal, [job.source], job)
            await self._audit(db, job, "conflict", deal.deal_id, deleted_record=job.resource_id)
        return "applied"

    async def _pull_changes(self, job: Job) -> str:
        """Read one page of a list's changes and queue a job for each changed item."""
        key = source_cursors.c.source == job.source, source_cursors.c.resource_id == job.resource_id
        async with self._engine.connect() as db:
            cursor = await db.scalar(select(source_cursors.c.cursor).where(*key))
        page = await self._lists.changes(cursor)
        async with self._engine.begin() as db:
            if page is None:
                # The cursor has expired, so we no longer know what changed. Look at every item.
                await db.execute(delete(source_cursors).where(*key))
                await update_claimed(db, job, state=JobState.QUEUED, run_after=func.now())
                return "cursor_expired"
            if page.item_ids:
                await db.execute(
                    insert(jobs),
                    [
                        {
                            "kind": JobKind.SYNC_RECORD,
                            "source": job.source,
                            "resource_id": item_id,
                            "inbox_id": job.inbox_id,
                            "correlation_id": job.correlation_id,
                            "min_version": page.versions.get(item_id),
                        }
                        for item_id in page.item_ids
                    ],
                )
            await db.execute(
                upsert(source_cursors)
                .values(source=job.source, resource_id=job.resource_id, cursor=page.cursor)
                .on_conflict_do_update(
                    index_elements=["source", "resource_id"],
                    set_={"cursor": page.cursor, "updated_at": func.now()},
                )
            )
            if page.more:
                await update_claimed(db, job, state=JobState.QUEUED, run_after=func.now())
            else:
                await finish_job(db, job)
        return "pulled"

    async def _push_record(self, job: Job) -> str:
        async with self._engine.begin() as db:
            deal = await lock_deal(db, UUID(job.resource_id))
            if deal is None:
                raise PermanentError(f"there is no deal {job.resource_id}")
            await queue_writes(db, deal, [job.source], job)
            await finish_job(db, job)
        return "applied"

    async def _requeue(self, job: Job) -> None:
        async with self._engine.begin() as db:
            with suppress(LostClaimError):
                await update_claimed(db, job, state=JobState.QUEUED, run_after=func.now())

    async def _fail(self, job: Job, error: Exception) -> str:
        failure = assess(error, job.attempts, job.attempt_log, self._retry)
        values = {"attempts": failure.attempts, "attempt_log": failure.attempt_log}
        async with self._engine.begin() as db:
            try:
                if failure.retry_in is not None:
                    run_after = in_seconds(failure.retry_in)
                    await update_claimed(
                        db, job, state=JobState.QUEUED, run_after=run_after, **values
                    )
                    return "retry"
                await update_claimed(db, job, state=JobState.DEAD, finished_at=func.now(), **values)
            except LostClaimError:
                return "lost_claim"
            log.error("job_dead", error=failure.error)
            mapping = await find_mapping(db, job.source, job.resource_id)
            event = select(inbox.c.payload).where(inbox.c.id == job.inbox_id)
            found = error.snapshot.fields if isinstance(error, InvalidRecordError) else None
            await add_dead_letter(
                db,
                about_same_record(job),
                job_id=job.id,
                deal_id=mapping.deal_id if mapping else None,
                error=failure.error,
                event=await db.scalar(event),
                fetched_state=found,
                attempt_log=failure.attempt_log,
                correlation_id=job.correlation_id,
            )
        return "dead"

    async def _has_record(self, db: AsyncConnection, deal_id: UUID, system: System) -> bool:
        query = exists().where(mappings.c.deal_id == deal_id, mappings.c.system == system)
        return bool(await db.scalar(select(query)))

    async def _is_write_in_doubt(self, db: AsyncConnection, deal_id: UUID, job: Job) -> bool:
        """Whether a write to the source is unfinished, or was confirmed since the job began."""
        query = exists().where(
            outbox.c.deal_id == deal_id,
            outbox.c.target == job.source,
            or_(
                outbox.c.state.in_([OutboxState.PENDING, OutboxState.SENDING]),
                outbox.c.delivered_at >= job.claimed_at,
            ),
        )
        return bool(await db.scalar(select(query)))

    async def _audit(
        self, db: AsyncConnection, job: Job, action: str, deal_id: UUID, **details: Any
    ) -> None:
        await audit(
            db,
            action,
            deal_id=deal_id,
            system=job.source,
            correlation_id=job.correlation_id,
            details=details,
        )


def _blank_deal(deal_id: UUID, snapshot: Snapshot) -> PropertyDeal:
    try:
        return PropertyDeal(deal_id=deal_id, address=snapshot.fields["address"], stage=Stage.LEAD)
    except ValidationError as error:
        raise InvalidRecordError(error, snapshot) from error
