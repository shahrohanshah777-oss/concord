"""Stores events together with the jobs that will process them."""

from collections.abc import Sequence
from uuid import UUID, uuid4

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.db.schema import inbox, jobs
from concord.ingress.events import WebhookEvent
from concord.models import System


async def store_events(
    engine: AsyncEngine, source: System, events: Sequence[WebhookEvent]
) -> list[UUID]:
    """Store the new events and queue one job for each, or nothing at all if anything fails.

    Returns the correlation ids of the new events. Events seen before are skipped.
    """
    if not events:
        return []
    by_key = {event.dedup_key: event for event in events}
    rows = [
        {
            "source": source,
            "dedup_key": key,
            "payload": by_key[key].payload,
            "correlation_id": uuid4(),
        }
        # Two requests may carry the same events in a different order. Inserting in one fixed order
        # keeps them from waiting for each other's rows, which Postgres would end as a deadlock.
        for key in sorted(by_key)
    ]
    add_events = (
        insert(inbox)
        .on_conflict_do_nothing(index_elements=["source", "dedup_key"])
        .returning(inbox.c.id, inbox.c.dedup_key, inbox.c.correlation_id)
    )
    async with engine.begin() as connection:
        added = (await connection.execute(add_events.values(rows))).all()
        if added:
            await connection.execute(
                insert(jobs),
                [
                    {
                        "kind": by_key[row.dedup_key].kind,
                        "source": source,
                        "resource_id": by_key[row.dedup_key].resource_id,
                        "inbox_id": row.id,
                        "correlation_id": row.correlation_id,
                    }
                    for row in added
                ],
            )
    return [row.correlation_id for row in added]
