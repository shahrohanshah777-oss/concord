"""Keeps our subscription to the list's change notifications alive. docs/decisions/0010."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import structlog
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from concord.adapters.base import RetryableError
from concord.adapters.lists import ListsAdapter
from concord.db.records import audit, queue_job
from concord.db.schema import JobKind, audit_log
from concord.metrics import LISTS_SUBSCRIPTION_EXPIRES
from concord.models import System
from concord.retry import describe

# Graph allows 42,300 minutes. A little less, so that clocks may differ.
LIFETIME = timedelta(days=28)
# Leaves two weeks to notice that renewing doesn't work.
RENEW_BEFORE_EXPIRY = LIFETIME / 2

# In the audit log, where the ops agent and people can see them.
CREATED, RENEWED, FAILED = (
    "lists_subscription_created",
    "lists_subscription_renewed",
    "lists_subscription_failed",
)

log = structlog.get_logger()


class ListsSubscription:
    def __init__(
        self,
        engine: AsyncEngine,
        lists: ListsAdapter,
        resource: str,
        webhook_url: str,
        client_state: SecretStr,
    ) -> None:
        self._engine = engine
        self._lists = lists
        self._resource = resource
        self._webhook_url = webhook_url
        self._client_state = client_state

    async def ensure(self, *, renew_now: bool = False) -> datetime:
        """Create or renew the subscription if needed. Returns when it expires."""
        try:
            expires = await self._ensure(renew_now=renew_now)
        except Exception as error:
            await self._record_failure(error)
            raise
        LISTS_SUBSCRIPTION_EXPIRES.set(expires.timestamp())
        return expires

    async def _record_failure(self, error: Exception) -> None:
        """Once per run of failures: the first failure says when it began, repeats add nothing."""
        async with self._engine.begin() as db:
            if await _last_event(db) == FAILED:
                return
            details = {"error": describe(error), "status": getattr(error, "status", None)}
            await audit(db, FAILED, system=System.LISTS, details=details)

    async def _ensure(self, *, renew_now: bool) -> datetime:
        # We ask Graph every time and store nothing, so we can't believe in one that is gone.
        current = await self._lists.find_subscription(self._webhook_url)
        now = datetime.now(UTC)
        if current and not renew_now and current.expires - now > RENEW_BEFORE_EXPIRY:
            return current.expires
        until = now + LIFETIME
        if current and await self._lists.renew_subscription(current, until):
            log.info("lists_subscription_renewed", expires=until.isoformat())
            async with self._engine.begin() as db:
                await audit(
                    db, RENEWED, system=System.LISTS, details={"expires": until.isoformat()}
                )
            return until

        created = await self._lists.subscribe(self._webhook_url, self._client_state, until)
        if created is None:
            # Another worker was faster, and takes care of the rest.
            current = await self._lists.find_subscription(self._webhook_url)
            if current is None:
                raise RetryableError("Graph says we are subscribed, but doesn't list it", 409)
            return current.expires
        # Nobody told us about changes while there was no subscription. The change feed still knows.
        async with self._engine.begin() as db:
            await queue_job(db, JobKind.PULL_CHANGES, System.LISTS, self._resource, uuid4())
            expires = {"expires": created.expires.isoformat()}
            await audit(db, CREATED, system=System.LISTS, details=expires)
        log.warning("lists_subscription_created", expires=created.expires.isoformat())
        return created.expires


async def _last_event(db: AsyncConnection) -> str | None:
    query = (
        select(audit_log.c.action)
        .where(audit_log.c.action.in_([CREATED, RENEWED, FAILED]))
        .order_by(audit_log.c.id.desc())
        .limit(1)
    )
    action: str | None = await db.scalar(query)
    return action
