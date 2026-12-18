"""What has to happen regularly, whether or not a webhook arrives."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, time, timedelta

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.db.schema import reconcile_runs
from concord.reconcile.reconciler import AlreadyRunningError, Reconciler
from concord.subscription import ListsSubscription

CHECK_EVERY_SECONDS = 60.0
# After a failure, which at startup often means that the other side isn't ready yet.
CHECK_AGAIN_SECONDS = 10.0
# How long to wait after a reconciliation that couldn't read everything.
RECONCILE_AGAIN_AFTER = timedelta(hours=1)

log = structlog.get_logger()


class Maintenance:
    """Every worker process runs this. Asking twice does no harm, and no process is special."""

    def __init__(
        self,
        engine: AsyncEngine,
        reconciler: Reconciler,
        subscription: ListsSubscription,
        reconcile_at: time,
    ) -> None:
        self._engine = engine
        self._reconciler = reconciler
        self._subscription = subscription
        self._reconcile_at = reconcile_at

    async def run(self, stop: asyncio.Event) -> None:
        """Work until `stop` is set. What is interrupted then is simply done again later."""
        loops = [
            asyncio.create_task(self._repeat("lists_subscription", self._subscription.ensure)),
            asyncio.create_task(self._repeat("reconcile", self.reconcile_if_due)),
        ]
        await stop.wait()
        for task in loops:
            task.cancel()
        await asyncio.gather(*loops, return_exceptions=True)

    async def reconcile_if_due(self) -> bool:
        runs = reconcile_runs.c
        is_complete = runs.finished_at.is_not(None) & runs.error.is_(None)
        query = select(func.max(runs.started_at), func.max(runs.started_at).filter(is_complete))
        async with self._engine.connect() as db:
            last_run, last_complete = (await db.execute(query.where(~runs.dry_run))).one()
        if not is_due(datetime.now(UTC), self._reconcile_at, last_run, last_complete):
            return False
        with suppress(AlreadyRunningError):  # another worker was faster
            await self._reconciler.run()
        return True

    async def _repeat(self, name: str, step: Callable[[], Awaitable[object]]) -> None:
        while True:
            try:
                await step()
                pause = CHECK_EVERY_SECONDS
            except Exception:
                log.exception("maintenance_error", task=name)
                pause = CHECK_AGAIN_SECONDS
            await asyncio.sleep(pause)


def is_due(
    now: datetime, at: time, last_run: datetime | None, last_complete: datetime | None
) -> bool:
    """Whether the run of the last `at` (UTC) is still to be done, also if we were down then."""
    planned = datetime.combine(now.date(), at, UTC)
    if planned > now:
        planned -= timedelta(days=1)
    if last_complete is not None and last_complete >= planned:
        return False
    return last_run is None or now - last_run >= RECONCILE_AGAIN_AFTER
