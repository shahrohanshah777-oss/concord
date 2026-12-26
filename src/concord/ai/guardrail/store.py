"""Verdicts in Postgres. The sync core calls refresh_check; the AI worker claims and finishes the
checks that wait for a language model. No language model is imported here."""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from concord.ai.guardrail.rules import Facts
from concord.ai.guardrail.verdict import Verdict, rules_verdict
from concord.db.schema import ListingCheckState, listing_checks
from concord.metrics import LISTING_CHECKS
from concord.models import PropertyDeal


async def refresh_check(
    db: AsyncConnection,
    deal: PropertyDeal,
    *,
    model_reviews: bool,
    correlation_id: UUID,
    force: bool = False,
) -> bool:
    """Check the deal's copy again if it, or a private fact it is compared with, has changed.

    Returns whether the verdict changed, which WordPress then has to be told. The rules decide at
    once. If they let the copy through and a model reads copy too, the check waits for the model:
    WordPress keeps showing the copy it last let through until then.
    """
    facts = Facts.of(deal)
    hashes = {
        "description_sha256": facts.description_sha256(),
        "private_sha256": facts.private_sha256(),
    }
    query = select(listing_checks.c.description_sha256, listing_checks.c.private_sha256).where(
        listing_checks.c.deal_id == deal.deal_id
    )
    known = (await db.execute(query)).one_or_none()
    if known is not None and not force and known._asdict() == hashes:
        return False
    verdict = rules_verdict(facts, datetime.now(UTC))
    waits = model_reviews and not verdict.verified
    values = hashes | {
        "state": ListingCheckState.CHECKING if waits else ListingCheckState.DONE,
        "verdict": verdict.for_wordpress(),
        "claimed_by": None,
        "claimed_until": None,
        "attempts": 0,
        "correlation_id": correlation_id,
    }
    await db.execute(
        upsert(listing_checks)
        .values(deal_id=deal.deal_id, **values)
        .on_conflict_do_update(index_elements=["deal_id"], set_=values | {"updated_at": func.now()})
    )
    if not waits:
        LISTING_CHECKS.labels(verdict.outcome, "rules").inc()
    return True


async def check_for_wordpress(db: AsyncConnection, deal_id: UUID) -> dict[str, Any] | None:
    """What a write to WordPress carries: the state of the check, and the verdict so far."""
    query = select(listing_checks.c.state, listing_checks.c.verdict).where(
        listing_checks.c.deal_id == deal_id
    )
    row = (await db.execute(query)).one_or_none()
    return None if row is None else {"state": row.state.value, **row.verdict}


@dataclass(frozen=True)
class Claimed:
    deal_id: UUID
    description_sha256: str
    private_sha256: str
    attempts: int
    correlation_id: UUID


async def claim_check(engine: AsyncEngine, worker: str, lease_seconds: float) -> Claimed | None:
    """The check that has waited longest for a model, unless another worker holds it."""
    waiting = (
        select(listing_checks.c.deal_id)
        .where(
            listing_checks.c.state == ListingCheckState.CHECKING,
            or_(
                listing_checks.c.claimed_until.is_(None),
                listing_checks.c.claimed_until < func.now(),
            ),
        )
        .order_by(listing_checks.c.updated_at)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    claim = (
        update(listing_checks)
        .where(listing_checks.c.deal_id == waiting)
        .values(
            claimed_by=worker,
            claimed_until=func.now() + text(f"interval '{float(lease_seconds)} seconds'"),
            attempts=listing_checks.c.attempts + 1,
        )
        .returning(
            listing_checks.c.deal_id,
            listing_checks.c.description_sha256,
            listing_checks.c.private_sha256,
            listing_checks.c.attempts,
            listing_checks.c.correlation_id,
        )
    )
    async with engine.begin() as db:
        row = (await db.execute(claim)).one_or_none()
    return None if row is None else Claimed(**row._asdict())


async def finish_check(db: AsyncConnection, claimed: Claimed, verdict: Verdict) -> bool:
    """Store the model's verdict, unless the copy changed meanwhile and a newer check replaced it.

    The caller holds the deal's lock, and queues the write to WordPress if this returns True.
    """
    done = await db.execute(
        update(listing_checks)
        .where(
            listing_checks.c.deal_id == claimed.deal_id,
            listing_checks.c.state == ListingCheckState.CHECKING,
            listing_checks.c.description_sha256 == claimed.description_sha256,
            listing_checks.c.private_sha256 == claimed.private_sha256,
        )
        .values(
            state=ListingCheckState.DONE,
            verdict=verdict.for_wordpress(),
            claimed_by=None,
            claimed_until=None,
            updated_at=func.now(),
        )
    )
    return bool(done.rowcount)
