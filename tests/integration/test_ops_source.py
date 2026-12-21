"""What the ops agent reads, from a real database: read-only, and the same live as in a snapshot."""

from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError

from concord.ai.ops.source import METRICS, LiveSource, Snapshot, capture
from concord.config_audit import record_settings
from concord.db.schema import audit_log
from evals.datasets.ops.generate import build
from tests.world import WORKER, World

pytestmark = pytest.mark.integration


async def test_the_live_source_cannot_write(world: World) -> None:
    live = LiveSource(world.database)
    with pytest.raises(DBAPIError, match="read-only transaction"):
        await live._read(insert(audit_log).values(action="x", actor="agent"))
    with pytest.raises(DBAPIError, match="read-only transaction"):
        await live._read(text("UPDATE dlq SET state = 'discarded'"))


async def test_a_snapshot_answers_as_the_live_source_did(world: World) -> None:
    built = await build(world, ["wordpress_auth"], 0, None)
    (cause,) = built["truth"]["causes"]
    assert cause["entries"], "the fault put nothing in the DLQ"
    live = LiveSource(world.database)
    recorded = Snapshot(await capture(live))
    deal = UUID(cause["deals"][0])

    async def both(name: str, *args: Any, **kwargs: Any) -> tuple[Any, Any]:
        return (
            await getattr(live, name)(*args, **kwargs),
            await getattr(recorded, name)(*args, **kwargs),
        )

    for asked in [
        ("dlq_entries", 30),
        ("dlq_entry", cause["entries"][0]),
        ("deal", deal),
        ("changes", 10),
        *(("metric", name) for name in METRICS if name not in ("backlog", "breakers")),
    ]:
        now, then = await both(*asked)
        assert now == then, asked
    searches: list[dict[str, Any]] = [
        {"action": "config_changed", "deal_id": None, "text": None},
        {"action": None, "deal_id": deal, "text": None},
        {"action": None, "deal_id": None, "text": "wordpress_shared_secret"},
    ]
    for filters in searches:
        now, then = await both("audit", limit=50, **filters)
        assert now == then and now, filters


async def test_the_fingerprints_of_settings_are_hidden_from_the_agent(world: World) -> None:
    await record_settings(world.database, WORKER)
    live = LiveSource(world.database)
    assert await world.rows(audit_log, action="settings_recorded")
    assert await live.audit(action=None, deal_id=None, text=None, limit=50) == []
    assert await live.audit(action="settings_recorded", deal_id=None, text=None, limit=5) == []
