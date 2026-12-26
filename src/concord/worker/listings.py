"""Checking every deal's listing copy again: after the guardrail's rules have changed, or for posts
created before the guardrail existed, which have no verdict yet."""

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.ai.guardrail.store import refresh_check
from concord.db.records import lock_deal, queue_write, refused_write_waits
from concord.db.schema import deals
from concord.models import System


async def recheck_listings(engine: AsyncEngine, *, model_reviews: bool) -> int:
    """Gives every deal a fresh verdict and sends it to WordPress. Returns how many deals."""
    async with engine.connect() as db:
        deal_ids = list(await db.scalars(select(deals.c.deal_id).order_by(deals.c.deal_id)))
    correlation_id = uuid4()
    for deal_id in deal_ids:
        async with engine.begin() as db:
            deal = await lock_deal(db, deal_id)
            if deal is None:
                continue
            await refresh_check(
                db, deal, model_reviews=model_reviews, correlation_id=correlation_id, force=True
            )
            if not await refused_write_waits(db, deal_id, System.WORDPRESS):
                await queue_write(db, deal, System.WORDPRESS, correlation_id=correlation_id)
    return len(deal_ids)
