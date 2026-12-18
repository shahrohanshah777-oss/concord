"""The Lists subscription stays alive, and reconciliation runs once a night."""

import asyncio
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import func

from concord.adapters.base import PermanentError
from concord.db.schema import jobs, reconcile_runs
from concord.subscription import LIFETIME
from simulators.lists_sim.app import LIST, SUBSCRIPTIONS
from tests.world import SECRET, WORKER, World

pytestmark = pytest.mark.integration


async def subscriptions(world: World) -> list[dict[str, Any]]:
    return list((await world.lists.get(SUBSCRIPTIONS)).json()["value"])


async def forget_subscription(world: World) -> None:
    await world.lists.post("/_chaos/expire-subscriptions")


async def subscribe(world: World, expires_in: timedelta) -> str:
    """Replace the subscription by one that expires soon."""
    await forget_subscription(world)
    wanted = {
        "changeType": "updated",
        "notificationUrl": WORKER.lists_webhook_url,
        "resource": LIST,
        "expirationDateTime": (datetime.now(UTC) + expires_in).isoformat(),
        "clientState": SECRET,
    }
    created = await world.lists.post(SUBSCRIPTIONS, json=wanted)
    return str(created.json()["id"])


def is_about(expires: datetime, lifetime: timedelta) -> bool:
    return abs(expires - datetime.now(UTC) - lifetime) < timedelta(minutes=1)


# --- The subscription


async def test_without_a_subscription_one_is_created(world: World) -> None:
    await forget_subscription(world)

    expires = await world.runner().subscription.ensure()

    (created,) = await subscriptions(world)
    assert is_about(expires, LIFETIME)
    assert datetime.fromisoformat(created["expirationDateTime"]) == expires
    crm_id = await world.new_deal()
    await world.settle()
    item = await world.list_item(crm_id)
    await world.edit_list(item["id"], DdStatus="Passed")  # so Concord accepts its notifications
    await world.settle()
    assert (await world.crm_deal(crm_id))["dd_status"] == "passed"


async def test_changes_made_without_a_subscription_are_caught_up_on(world: World) -> None:
    """Chaos scenario 13, the way it normally ends."""
    crm_ids = [await world.new_deal(), await world.new_deal(street="13 Elm St")]
    await world.settle()
    edited, deleted = [await world.list_item(crm_id) for crm_id in crm_ids]
    await forget_subscription(world)
    await world.edit_list(edited["id"], DdStatus="Passed", Stage="Sold")
    await world.lists.delete(f"/v1.0/{LIST}/items/{deleted['id']}")
    await world.settle()
    assert (await world.crm_deal(crm_ids[0]))["dd_status"] == "not_started"  # nobody told us

    await world.runner().subscription.ensure()
    await world.settle()

    assert (await world.crm_deal(crm_ids[0]))["dd_status"] == "passed"
    assert (await world.list_item(crm_ids[0]))["Stage"] == "Lead"
    assert (await world.list_item(crm_ids[1]))["id"] != deleted["id"]


async def test_reconciliation_alone_also_closes_that_gap(world: World) -> None:
    """Chaos scenario 13, if renewing keeps failing."""
    crm_id = await world.new_deal()
    await world.settle()
    item = await world.list_item(crm_id)
    await forget_subscription(world)
    await world.edit_list(item["id"], DdStatus="Passed")

    report = await world.runner().reconciler.run()
    await world.settle()

    assert [(found.system, found.kind) for found in report.findings] == [("lists", "mismatch")]
    assert (await world.crm_deal(crm_id))["dd_status"] == "passed"


async def test_a_subscription_is_renewed_before_it_expires(world: World) -> None:
    subscription_id = await subscribe(world, LIFETIME / 2 - timedelta(hours=1))

    expires = await world.runner().subscription.ensure()

    (renewed,) = await subscriptions(world)
    assert renewed["id"] == subscription_id
    assert is_about(expires, LIFETIME)
    assert is_about(datetime.fromisoformat(renewed["expirationDateTime"]), LIFETIME)
    assert await world.rows(jobs) == []  # there was no gap to catch up on


async def test_a_fresh_subscription_is_left_alone_unless_asked(world: World) -> None:
    await subscribe(world, LIFETIME - timedelta(days=1))
    await world.lists.delete("/_chaos/requests")
    subscription = world.runner().subscription

    assert is_about(await subscription.ensure(), LIFETIME - timedelta(days=1))
    requests = (await world.lists.get("/_chaos/requests")).json()
    assert [request["method"] for request in requests] == ["GET"]
    assert is_about(await subscription.ensure(renew_now=True), LIFETIME)


async def test_one_that_disappears_while_we_renew_it_is_replaced(world: World) -> None:
    await subscribe(world, timedelta(hours=1))
    runner = world.runner()
    lists = runner.subscription._lists
    find = lists.find_subscription

    async def find_then_lose(webhook_url: str) -> Any:
        found = await find(webhook_url)
        await forget_subscription(world)
        return found

    lists.find_subscription = find_then_lose  # type: ignore[method-assign]

    assert is_about(await runner.subscription.ensure(), LIFETIME)
    assert len(await subscriptions(world)) == 1


async def test_workers_that_start_together_create_one_subscription(world: World) -> None:
    await forget_subscription(world)

    expiries = await asyncio.gather(*(world.runner().subscription.ensure() for _ in range(4)))

    assert len(await subscriptions(world)) == 1
    assert all(is_about(expires, LIFETIME) for expires in expiries)


async def test_an_address_that_does_not_answer_is_an_error(world: World) -> None:
    runner = world.runner(lists_webhook_url="http://concord/nothing-here")

    with pytest.raises(PermanentError, match="validation"):
        await runner.subscription.ensure()


# --- The nightly run


async def test_reconciliation_runs_once_however_many_workers_ask(world: World) -> None:
    runners = [world.runner() for _ in range(4)]

    asked = await asyncio.gather(*(runner.maintenance.reconcile_if_due() for runner in runners))
    assert True in asked
    for runner in runners:
        assert await runner.maintenance.reconcile_if_due() is False

    (run,) = await world.rows(reconcile_runs)
    assert (run.dry_run, run.error) == (False, None)


async def test_it_runs_again_the_next_day_but_a_dry_run_does_not_count(world: World) -> None:
    runner = world.runner()
    await runner.reconciler.run()
    async with world.database.begin() as db:
        yesterday = func.now() - timedelta(days=1)
        await db.execute(reconcile_runs.update().values(started_at=yesterday))
    await runner.reconciler.run(dry_run=True)

    assert await runner.maintenance.reconcile_if_due() is True


async def test_maintenance_starts_by_itself_and_survives_errors(world: World) -> None:
    await forget_subscription(world)
    runner = world.runner(reconcile_at=time(0))
    subscription, ensure = runner.subscription, runner.subscription.ensure
    calls = 0

    async def fail_once() -> datetime:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("not ready yet")
        return await ensure()

    subscription.ensure = fail_once  # type: ignore[method-assign,assignment]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("concord.worker.maintenance.CHECK_AGAIN_SECONDS", 0.01)
        stop = asyncio.Event()
        running = asyncio.create_task(runner.maintenance.run(stop))
        async with asyncio.timeout(10):
            while not (await subscriptions(world) and await world.rows(reconcile_runs, error=None)):
                await asyncio.sleep(0.02)
        stop.set()
        await running

    assert calls == 2
