"""Reads listing copy that the rules let through, with a language model, in the AI worker.

A check waits here only while the model is expected to answer. If none does in time, or every
provider is down, the rules' verdict is published as unverified: the copy is never held back just
because a model is unavailable, and never let through without the rules.
"""

from datetime import UTC, datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.ai.guardrail.review import Reviewer, review
from concord.ai.guardrail.rules import Facts
from concord.ai.guardrail.store import Claimed, claim_check, finish_check
from concord.ai.guardrail.verdict import Verdict, rules_verdict
from concord.db.records import lock_deal, parse_deal, queue_write, refused_write_waits
from concord.db.schema import deals
from concord.metrics import LISTING_CHECK_SECONDS, LISTING_CHECKS
from concord.models import System

log = structlog.get_logger()


class GuardrailWorker:
    def __init__(
        self, engine: AsyncEngine, reviewer: Reviewer, *, lease_seconds: float, max_attempts: int
    ) -> None:
        self._engine = engine
        self._reviewer = reviewer
        self._lease_seconds = lease_seconds
        self._max_attempts = max_attempts

    async def run_next(self, worker: str) -> bool:
        """Finish one waiting check. Returns False if none was waiting."""
        claimed = await claim_check(self._engine, worker, self._lease_seconds)
        if claimed is None:
            return False
        bound = log.bind(deal_id=str(claimed.deal_id), correlation_id=str(claimed.correlation_id))
        async with self._engine.connect() as db:
            fields = await db.scalar(
                select(deals.c.fields).where(deals.c.deal_id == claimed.deal_id)
            )
        facts = Facts.of(parse_deal(claimed.deal_id, fields))
        if claimed.attempts > self._max_attempts:
            verdict, by = _rules_alone(facts), "unverified"
            bound.warning("listing_check_gave_up", attempts=claimed.attempts)
        else:
            checked = await review(facts, self._reviewer)
            verdict = checked.verdict
            by = "model" if checked.reviewed else "unverified"
            LISTING_CHECK_SECONDS.observe(checked.seconds)
            if checked.unavailable:
                bound.info("listing_check_unverified", reason=checked.unavailable)
        if await self._finish(claimed, verdict):
            LISTING_CHECKS.labels(verdict.outcome, by).inc()
            bound.info("listing_checked", outcome=verdict.outcome, verified=verdict.verified)
        return True

    async def _finish(self, claimed: Claimed, verdict: Verdict) -> bool:
        async with self._engine.begin() as db:
            deal = await lock_deal(db, claimed.deal_id)
            if deal is None or not await finish_check(db, claimed, verdict):
                return False  # the copy changed meanwhile, and a newer check is waiting
            if await refused_write_waits(db, deal.deal_id, System.WORDPRESS):
                return True  # the verdict goes with the write a person replays
            await queue_write(db, deal, System.WORDPRESS, correlation_id=claimed.correlation_id)
        return True


def _rules_alone(facts: Facts) -> Verdict:
    return rules_verdict(facts, datetime.now(UTC))
