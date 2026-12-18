"""Keeps our subscription to the list's change notifications alive. docs/decisions/0010."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import structlog
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.adapters.base import RetryableError
from concord.adapters.lists import ListsAdapter
from concord.db.records import queue_job
from concord.db.schema import JobKind
from concord.metrics import LISTS_SUBSCRIPTION_EXPIRES
from concord.models import System

# Graph allows 42,300 minutes. A little less, so that clocks may differ.
LIFETIME = timedelta(days=28)
# Leaves two weeks to notice that renewing doesn't work.
RENEW_BEFORE_EXPIRY = LIFETIME / 2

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
        expires = await self._ensure(renew_now=renew_now)
        LISTS_SUBSCRIPTION_EXPIRES.set(expires.timestamp())
        return expires

    async def _ensure(self, *, renew_now: bool) -> datetime:
        # We ask Graph every time and store nothing, so we can't believe in one that is gone.
        current = await self._lists.find_subscription(self._webhook_url)
        now = datetime.now(UTC)
        if current and not renew_now and current.expires - now > RENEW_BEFORE_EXPIRY:
            return current.expires
        until = now + LIFETIME
        if current and await self._lists.renew_subscription(current, until):
            log.info("lists_subscription_renewed", expires=until.isoformat())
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
        log.warning("lists_subscription_created", expires=created.expires.isoformat())
        return created.expires
