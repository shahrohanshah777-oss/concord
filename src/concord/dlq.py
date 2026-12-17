"""The dead-letter queue: work that failed for good and waits for a person to decide."""

from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from concord.db.records import audit
from concord.db.schema import DlqState, JobKind, dlq, jobs, outbox


class DlqError(Exception):
    """The entry doesn't exist, or someone has already dealt with it."""


async def list_entries(engine: AsyncEngine, limit: int = 50) -> list[Any]:
    """Open entries, oldest first."""
    query = select(dlq).where(dlq.c.state == DlqState.OPEN).order_by(dlq.c.id).limit(limit)
    async with engine.connect() as db:
        return list(await db.execute(query))


async def get_entry(engine: AsyncEngine, entry_id: int) -> Any:
    async with engine.connect() as db:
        entry = (await db.execute(select(dlq).where(dlq.c.id == entry_id))).one_or_none()
    if entry is None:
        raise DlqError(f"there is no entry {entry_id}")
    return entry


async def replay(engine: AsyncEngine, entry_id: int, actor: str) -> int:
    """Queue the work again and return the new job's id.

    A failed write is never sent again as it was, because the deal may have changed since. Its job
    writes what is true now, through the same pipeline as every other change.
    """
    async with engine.begin() as db:
        entry = await _resolve(db, entry_id, DlqState.REPLAYED, "replayed")
        if entry.job_id is not None:
            failed = jobs.c
            query = select(failed.kind, failed.source, failed.resource_id, failed.inbox_id)
            work = (await db.execute(query.where(failed.id == entry.job_id))).one()._asdict()
        else:
            target = await db.scalar(select(outbox.c.target).where(outbox.c.id == entry.outbox_id))
            work = {
                "kind": JobKind.PUSH_RECORD,
                "source": target,
                "resource_id": str(entry.deal_id),
            }
        job_id: int = (
            await db.execute(
                insert(jobs)
                .values(correlation_id=entry.correlation_id, **work)
                .returning(jobs.c.id)
            )
        ).scalar_one()
        await _audit(db, entry, "dlq_replayed", actor, job_id=job_id)
    return job_id


async def discard(engine: AsyncEngine, entry_id: int, actor: str, reason: str) -> None:
    if not reason.strip():
        raise DlqError("a reason is required")
    async with engine.begin() as db:
        entry = await _resolve(db, entry_id, DlqState.DISCARDED, reason)
        await _audit(db, entry, "dlq_discarded", actor, reason=reason)


async def _resolve(db: AsyncConnection, entry_id: int, state: DlqState, reason: str) -> Any:
    """Close an open entry. Doing this first makes a second replay of the same entry impossible."""
    entry = (
        await db.execute(
            update(dlq)
            .where(dlq.c.id == entry_id, dlq.c.state == DlqState.OPEN)
            .values(state=state, resolution_reason=reason, resolved_at=func.now())
            .returning(*dlq.c)
        )
    ).one_or_none()
    if entry is None:
        raise DlqError(f"there is no open entry {entry_id}")
    return entry


async def _audit(db: AsyncConnection, entry: Any, action: str, actor: str, **details: Any) -> None:
    await audit(
        db,
        action,
        actor=actor,
        deal_id=entry.deal_id,
        correlation_id=entry.correlation_id,
        details={"entry": entry.id} | details,
    )
