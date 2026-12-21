"""Facts Concord records for people and the ops agent: its settings changing, and the Lists
subscription failing."""

import pytest
from pydantic import SecretStr

from concord.config_audit import record_settings
from concord.db.schema import audit_log
from tests.world import WORKER, World

pytestmark = pytest.mark.integration


async def test_a_changed_secret_is_recorded_without_its_value(world: World) -> None:
    assert (
        await record_settings(world.database, WORKER) == []
    )  # the first start: nothing to compare
    assert await record_settings(world.database, WORKER) == []
    changed = WORKER.model_copy(
        update={"wordpress_shared_secret": SecretStr("rotated"), "poll_seconds": 1.0}
    )
    assert await record_settings(world.database, changed) == [
        {"setting": "poll_seconds", "before": "0.05", "after": "1.0"},
        {"setting": "wordpress_shared_secret", "secret": True},
    ]
    (changed_row,) = await world.rows(audit_log, action="config_changed")
    assert changed_row.details["changes"][1] == {
        "setting": "wordpress_shared_secret",
        "secret": True,
    }
    assert "rotated" not in str([row.details for row in await world.rows(audit_log)])


async def test_a_failing_subscription_is_recorded_once_until_it_works_again(world: World) -> None:
    broken = world.runner(lists_webhook_url="http://concord/webhook/lists")
    for _ in range(3):
        with pytest.raises(Exception, match="400"):
            await broken.subscription.ensure(renew_now=True)
    await world.runner().subscription.ensure(renew_now=True)

    rows = await world.rows(audit_log)
    actions = [row.action for row in rows if row.action.startswith("lists_subscription")]
    assert actions == ["lists_subscription_failed", "lists_subscription_renewed"]
    failed = next(row for row in rows if row.action == "lists_subscription_failed")
    assert "Subscription validation" in failed.details["error"]
