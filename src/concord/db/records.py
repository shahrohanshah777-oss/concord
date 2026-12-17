"""Reading and writing deals, planned writes and the audit log. Every function joins the caller's
transaction. Whoever changes a deal, its mappings or its writes locks the deal first."""

from collections.abc import Iterable
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection

from concord.db.claims import Job
from concord.db.schema import DlqState, OutboxState, audit_log, deals, dlq, mappings, outbox
from concord.models import Fields, PropertyDeal, System
from concord.worker.planner import fields_for


async def lock_deal(db: AsyncConnection, deal_id: UUID) -> PropertyDeal | None:
    query = select(deals.c.fields).where(deals.c.deal_id == deal_id)
    fields = await db.scalar(query.with_for_update(key_share=True))
    return None if fields is None else PropertyDeal.model_validate({"deal_id": deal_id} | fields)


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
        fields = fields_for(deal, target)
        await db.execute(
            update(outbox)
            .where(
                outbox.c.deal_id == deal.deal_id,
                outbox.c.target == target,
                outbox.c.state == OutboxState.PENDING,
            )
            .values(state=OutboxState.SUPERSEDED)
        )
        await db.execute(
            insert(outbox).values(
                deal_id=deal.deal_id,
                target=target,
                fields=fields,
                # Every retry reads this key from the row, so it identifies one decision to write.
                # docs/decisions/0006 explains why it isn't derived from the content.
                idempotency_key=uuid4().hex,
                job_id=job.id,
                correlation_id=job.correlation_id,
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
