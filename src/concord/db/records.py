"""Reading and writing deals, planned writes and the audit log. Every function joins the caller's
transaction. Whoever changes a deal, its mappings or its writes locks the deal first."""

from collections.abc import Iterable
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection

from concord.ai.guardrail.store import check_for_wordpress
from concord.db.claims import Job, Write, update_claimed
from concord.db.schema import (
    DlqState,
    JobKind,
    JobState,
    OutboxState,
    audit_log,
    deals,
    dlq,
    jobs,
    mappings,
    outbox,
)
from concord.models import LISTING_CHECK, Fields, PropertyDeal, System
from concord.ownership import fields_owned_by
from concord.worker.planner import fields_for


async def lock_deal(db: AsyncConnection, deal_id: UUID) -> PropertyDeal | None:
    query = select(deals.c.fields).where(deals.c.deal_id == deal_id)
    fields = await db.scalar(query.with_for_update(key_share=True))
    return None if fields is None else parse_deal(deal_id, fields)


def parse_deal(deal_id: UUID, fields: Fields) -> PropertyDeal:
    return PropertyDeal.model_validate({"deal_id": deal_id} | fields)


async def save_deal(db: AsyncConnection, deal: PropertyDeal) -> None:
    fields = deal.model_dump(mode="json", exclude={"deal_id"})
    await db.execute(
        upsert(deals)
        .values(deal_id=deal.deal_id, fields=fields)
        .on_conflict_do_update(
            index_elements=["deal_id"], set_={"fields": fields, "updated_at": func.now()}
        )
    )


async def find_mapping(db: AsyncConnection, system: System, external_id: str) -> Any:
    query = select(mappings).where(
        mappings.c.system == system, mappings.c.external_id == external_id
    )
    return (await db.execute(query)).one_or_none()


async def queue_writes(
    db: AsyncConnection, deal: PropertyDeal, targets: Iterable[System], job: Job
) -> None:
    """Plan to bring these systems up to date, replacing any write that is still waiting."""
    deleted = await db.scalars(
        select(mappings.c.system).where(
            mappings.c.deal_id == deal.deal_id, mappings.c.deleted_at.is_not(None)
        )
    )
    for target in sorted(set(targets) - set(deleted)):
        await queue_write(db, deal, target, job_id=job.id, correlation_id=job.correlation_id)


async def queue_write(
    db: AsyncConnection,
    deal: PropertyDeal,
    target: System,
    *,
    correlation_id: UUID,
    job_id: int | None = None,
    approved: Fields | None = None,
) -> int:
    """One write to one system, replacing the one that is still waiting. Returns its id.

    `approved` holds values a person approved for fields the target owns (docs/decisions/0014).
    """
    fields = fields_for(deal, target)
    replaced = await db.scalars(
        update(outbox)
        .where(
            outbox.c.deal_id == deal.deal_id,
            outbox.c.target == target,
            outbox.c.state == OutboxState.PENDING,
        )
        .values(state=OutboxState.SUPERSEDED)
        .returning(outbox.c.fields)
    )
    # A replaced write may carry an approved value. Copies are recomputed; that value must not be
    # lost with it. A newer approval, passed in now, wins over it.
    owned = fields_owned_by(target)
    for earlier in replaced:
        fields |= {name: value for name, value in earlier.items() if name in owned}
    fields |= approved or {}
    if target is System.WORDPRESS and (check := await check_for_wordpress(db, deal.deal_id)):
        # Not a field of the deal: what decides whether WordPress may show the copy it holds.
        fields[LISTING_CHECK] = check
    query = (
        insert(outbox)
        .values(
            deal_id=deal.deal_id,
            target=target,
            fields=fields,
            # Every retry reads this key from the row, so it identifies one decision to write.
            # docs/decisions/0006 explains why it isn't derived from the content.
            idempotency_key=uuid4().hex,
            job_id=job_id,
            correlation_id=correlation_id,
        )
        .returning(outbox.c.id)
    )
    write_id: int = (await db.execute(query)).scalar_one()
    return write_id


async def queue_job(
    db: AsyncConnection,
    kind: JobKind,
    system: System,
    resource_id: str,
    correlation_id: UUID,
    inbox_id: int | None = None,
    min_version: int | None = None,
    seen_hash: str | None = None,
) -> int:
    values = {
        "resource_id": resource_id,
        "correlation_id": correlation_id,
        "inbox_id": inbox_id,
        "min_version": min_version,
        "seen_hash": seen_hash,
    }
    query = insert(jobs).values(kind=kind, source=system, **values).returning(jobs.c.id)
    job_id: int = (await db.execute(query)).scalar_one()
    return job_id


async def finish_job(db: AsyncConnection, job: Job) -> None:
    await update_claimed(db, job, state=JobState.DONE, finished_at=func.now())
    await close_dead_letters(db, job)


def about_same_record(work: Job | Write) -> Any:
    """Condition on the dead-letter queue: earlier failures of the same work on the same record."""
    if isinstance(work, Job):
        same = jobs.c.kind == work.kind, jobs.c.source == work.source
        failed = select(jobs.c.id).where(*same, jobs.c.resource_id == work.resource_id)
        return dlq.c.job_id.in_(failed)
    failed = select(outbox.c.id).where(
        outbox.c.deal_id == work.deal_id, outbox.c.target == work.target
    )
    return dlq.c.outbox_id.in_(failed)


async def refused_write_waits(db: AsyncConnection, deal_id: UUID, target: System) -> bool:
    """Whether a write of this deal to this system was refused and waits for a person. Something
    that isn't news to the deal's fields, such as a listing verdict, then waits with it: sent on its
    own it would carry the refused values again, and be refused or close the entry unseen."""
    failed = select(outbox.c.id).where(outbox.c.deal_id == deal_id, outbox.c.target == target)
    found = await db.scalar(
        select(dlq.c.id).where(dlq.c.state == DlqState.OPEN, dlq.c.outbox_id.in_(failed)).limit(1)
    )
    return found is not None


async def close_dead_letters(db: AsyncConnection, done: Job | Write) -> None:
    """Every job reads the record's current state and every write carries all of it, so a success
    makes earlier failures obsolete. Left open, they would ask a person to decide about nothing."""
    await db.execute(
        update(dlq)
        .where(dlq.c.state == DlqState.OPEN, about_same_record(done))
        .values(
            state=DlqState.SUPERSEDED,
            resolution_reason="a later attempt succeeded",
            resolved_at=func.now(),
        )
    )


async def add_dead_letter(db: AsyncConnection, same_record: Any, **values: Any) -> None:
    """Keep one open entry per record, describing its latest failure. A record that stays broken
    fails again with every event, and a queue full of repeats hides the other problems."""
    updated = await db.execute(
        update(dlq).where(dlq.c.state == DlqState.OPEN, same_record).values(values)
    )
    if updated.rowcount == 0:
        await db.execute(insert(dlq).values(values))


async def audit(
    db: AsyncConnection,
    action: str,
    *,
    actor: str = "concord",
    deal_id: UUID | None = None,
    system: System | None = None,
    correlation_id: UUID | None = None,
    details: Fields | None = None,
) -> None:
    await db.execute(
        insert(audit_log).values(
            action=action,
            actor=actor,
            deal_id=deal_id,
            system=system,
            correlation_id=correlation_id,
            details=details or {},
        )
    )
