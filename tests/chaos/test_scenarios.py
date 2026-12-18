"""The chaos scenarios of docs/chaos-scenarios.md that run in one process, one test each.

Scenarios 6, 7 and 8 kill processes and cut the network, so they need the real containers: they
are in test_outages.py. Durations that the scenarios give in minutes are cut to seconds unless
CHAOS_FULL=1, which the nightly workflow sets.
"""

import asyncio
import json
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Request
from pydantic import SecretStr
from sqlalchemy import select

from concord import dlq as dead_letters
from concord.db.schema import audit_log, inbox, mappings, outbox
from concord.ingress.app import create_app
from concord.ingress.verification import sign_wordpress
from concord.models import System
from concord.reconcile.report import Report, as_markdown
from tests.world import INGRESS, SECRET, World

pytestmark = [pytest.mark.integration, pytest.mark.chaos]

FULL = os.environ.get("CHAOS_FULL") == "1"


async def delivered(world: World, target: str) -> int:
    return len(await world.rows(outbox, target=target, state="delivered"))


async def reconcile(world: World) -> Report:
    return await world.runner().reconciler.run()


def requests_to(answers: list[dict[str, Any]], status: int) -> list[datetime]:
    return [datetime.fromisoformat(r["at"]) for r in answers if r["status"] == status]


@pytest.mark.parametrize("copies", [2, 5, 50])
async def test_01_a_webhook_delivered_many_times_causes_one_write(
    world: World, copies: int
) -> None:
    faults = {"duplicate_webhooks": copies, "delay_webhooks_seconds": 0.2}
    await world.crm.post("/_chaos", json=faults)
    await world.lists.post("/_chaos", json=faults)

    await world.new_deal()
    await world.settle()

    assert [await delivered(world, system) for system in System] == [1, 1, 1]
    assert len(await world.list_items()) == len(world.wordpress.posts) == 1


async def test_02_events_in_reverse_order_end_in_the_newest_state(world: World) -> None:
    sent: list[dict[str, Any]] = []

    async def record(request: Request) -> None:
        if request.url.path == "/webhooks/crm":
            sent.extend(json.loads(request.content))

    world.wordpress.concord.event_hooks["request"].append(record)  # the systems' way to Concord
    await world.crm.post("/_chaos", json={"reorder_window_seconds": 2, "newest_first": True})
    crm_id = await world.new_deal()  # its creation arrives last of all
    async with world.running():
        for amount in range(100_001, 100_021):
            await world.edit_crm(crm_id, amount=str(amount))
        await world.quiet()

    by_people = [event for event in sent if event.get("propertyName") in (None, "amount")]
    assert [event.get("propertyValue") for event in by_people] == [
        *(str(amount) for amount in range(100_020, 100_000, -1)),
        None,
    ]
    item, post = await world.list_item(crm_id), await world.post(crm_id)
    assert (item["AskingPrice"], post.fields["asking_price"]) == (100_020, 10_002_000)
    assert len(await world.list_items()) == len(world.wordpress.posts) == 1


async def test_03_a_target_that_answers_429_gets_no_requests_until_retry_after(
    world: World,
) -> None:
    """The list says Retry-After for 2 minutes, or 5 seconds unless CHAOS_FULL=1."""
    seconds = 120 if FULL else 5
    crm_ids = [await world.new_deal(street=f"{number} Elm St") for number in range(3)]
    await world.settle()
    await world.lists.delete("/_chaos/requests")
    started = datetime.now(UTC)
    await world.lists.post("/_chaos", json={"throttle_seconds": seconds})

    async with world.running():
        for crm_id in crm_ids:
            await world.edit_crm(crm_id, amount="500000")
        async with asyncio.timeout(seconds / 2):  # WordPress isn't held up meanwhile
            while {post.fields["asking_price"] for post in world.wordpress.posts.values()} != {
                50_000_000
            }:
                await asyncio.sleep(0.05)
        await world.quiet(seconds + 60)

    answers = (await world.lists.get("/_chaos/requests")).json()
    refused, accepted = requests_to(answers, 429), requests_to(answers, 200)
    ends = started + timedelta(seconds=seconds)
    assert 1 <= len(refused) <= 3  # only those already on their way, one per write worker
    assert max(refused) - min(refused) < timedelta(seconds=1)
    assert ends <= min(accepted) < ends + timedelta(seconds=3)  # and then promptly again
    assert [item["AskingPrice"] for item in await world.list_items()] == [500_000] * 3
    assert await world.open_dlq() == []


async def test_04_a_target_failing_30_percent_of_calls_gets_everything_in_the_end(
    world: World,
) -> None:
    for seed, simulator in enumerate((world.crm, world.lists)):
        await simulator.post("/_chaos", json={"error_rate": 0.3, "seed": seed})
    world.wordpress.fail_randomly(error_rate=0.3, lose_response_rate=0, seed=2)
    async with world.running():
        crm_ids = [await world.new_deal(street=f"{number} Elm St") for number in range(10)]
        for crm_id in crm_ids:
            await world.edit_crm(crm_id, dealstage="listed")
        await world.quiet()
    for simulator in (world.crm, world.lists):
        failed = requests_to((await simulator.get("/_chaos/requests")).json(), 500)
        assert failed, "no failures were injected"
        await simulator.delete("/_chaos")

    assert len(await world.list_items()) == len(world.wordpress.posts) == 10
    for crm_id in crm_ids:
        assert (await world.list_item(crm_id))["Stage"] == "Listed"
        assert (await world.post(crm_id)).fields["published"] is True
    assert await world.open_dlq() == []  # every failure was temporary


async def test_05_a_write_refused_with_422_goes_to_the_dlq_at_once_and_replays(
    world: World,
) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    sent = len(world.wordpress.requests)
    world.wordpress.failures.extend([422])
    await world.edit_crm(crm_id, amount="500000")
    await world.settle()

    (entry,) = await world.open_dlq()
    assert len([r for r in world.wordpress.requests[sent:] if r[0] == "PUT"]) == 1  # no retries
    assert "422" in entry.error
    assert entry.planned_write["fields"]["asking_price"] == 50_000_000
    assert entry.event["objectId"] == int(crm_id)
    assert [attempt["status"] for attempt in entry.attempt_log] == [422]

    # WordPress has been fixed, so an operator replays the entry.
    await dead_letters.replay(world.database, entry.id, actor="rohan")
    await world.settle()

    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    assert await world.open_dlq() == []
    with pytest.raises(dead_letters.DlqError):
        await dead_letters.replay(world.database, entry.id, actor="rohan")
    (replayed,) = await world.rows(audit_log, action="dlq_replayed")
    assert (replayed.actor, replayed.details["entry"]) == ("rohan", entry.id)


async def test_09_reconciliation_repairs_what_lost_webhooks_missed(world: World) -> None:
    await world.lose_webhooks(rate=0.2, seed=7)
    crm_ids = [await world.new_deal(street=f"{number} Elm St") for number in range(20)]
    async with world.running():
        for step in range(4):
            for crm_id in crm_ids:
                await world.edit_crm(crm_id, amount=str(1000 + step))
            for item in await world.list_items():
                await world.edit_list(item["id"], InternalNotes=f"note {step}", AskingPrice=step)
            for post_id in list(world.wordpress.posts):
                await world.wordpress.edit(post_id, public_description=f"text {step}", stage="Sold")
            await asyncio.sleep(0.1)
        await world.quiet(60)
    dropped = (await world.crm.get("/_chaos")).json()["webhooks"]["dropped"]
    assert dropped > 0
    # A job that runs late reads the newest state, which can make up for a lost webhook. These
    # last edits are found by reconciliation or not at all.
    await world.lose_webhooks(rate=1)
    for crm_id in crm_ids[:5]:
        await world.edit_crm(crm_id, amount="2000")

    report = await reconcile(world)
    await world.settle()

    assert {found.external_id for found in report.findings} >= set(crm_ids[:5])
    written = as_markdown(report)
    assert all(str(found.external_id) in written for found in report.findings)
    items = {item["Street"]: item for item in await world.list_items()}
    assert len(items) == len(await world.list_items()) == len(world.wordpress.posts) == 20
    for number, crm_id in enumerate(crm_ids):
        item, post = items[f"{number} Elm St"], await world.post(crm_id)
        price = 2000 if number < 5 else 1003
        assert (item["AskingPrice"], item["Stage"]) == (price, "Lead")
        assert (post.fields["asking_price"], post.fields["stage"]) == (price * 100, "Lead")
        assert item.get("PublicDescription", "") == post.fields["public_description"]
    again = await reconcile(world)
    assert (again.findings, again.rechecked) == ([], 0)
    assert await world.open_dlq() == []


async def test_10_our_own_writes_cause_no_further_writes(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    before = len(await world.rows(outbox))

    await world.edit_crm(crm_id, amount="500000")
    await world.settle()

    # One each for the list and WordPress. Both sent webhooks about it, and nothing followed.
    assert len(await world.rows(outbox)) == before + 2
    assert await world.conflicts() == []


async def test_11_a_price_changed_in_wordpress_is_reverted_and_recorded(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    post, item = await world.post(crm_id), await world.list_item(crm_id)

    await world.wordpress.edit(post.post_id, asking_price=1, public_description="Cheap!")
    await world.settle()
    await world.edit_list(item["id"], Stage="Sold")
    await world.settle()

    post, item = await world.post(crm_id), await world.list_item(crm_id)
    assert post.fields["asking_price"] == 45_000_000
    assert (item["Stage"], item["PublicDescription"]) == ("Lead", "Cheap!")  # the owner's edit
    by_system = {row.system: row.details["fields"] for row in await world.conflicts()}
    assert by_system == {
        "wordpress": {"asking_price": {"kept": 45_000_000, "rejected": 1}},
        "lists": {"stage": {"kept": "Lead", "rejected": "Sold"}},
    }


async def test_12_a_valid_webhook_sent_again_ten_minutes_later_is_refused(world: World) -> None:
    now = time.time()
    app = create_app(INGRESS, world.database, lambda: now)
    body = json.dumps({"event_id": str(uuid4()), "event": "property.updated", "post_id": 1})
    timestamp = str(int(now))
    signature = sign_wordpress(SecretStr(SECRET), timestamp, body.encode())
    headers = {"X-Concord-Timestamp": timestamp, "X-Concord-Signature": signature}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://concord") as concord:
        first = await concord.post("/webhooks/wordpress", content=body, headers=headers)
        now += 10 * 60
        again = await concord.post("/webhooks/wordpress", content=body, headers=headers)

    assert first.status_code == 202
    assert again.status_code == 401  # refused, not merely recognised as a duplicate
    assert len(await world.rows(inbox)) == 1


async def test_13_an_expired_subscription_leaves_a_gap_that_reconciliation_closes(
    world: World,
) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    item = await world.list_item(crm_id)
    await world.lists.post("/_chaos/expire-subscriptions")  # and nothing renews it
    await world.edit_list(item["id"], DdStatus="Passed")
    await world.settle()
    assert (await world.crm_deal(crm_id))["dd_status"] == "not_started"  # nobody told us

    report = await reconcile(world)
    await world.settle()

    assert [(found.system, found.kind) for found in report.findings] == [("lists", "mismatch")]
    assert item["id"] in as_markdown(report)
    assert (await world.crm_deal(crm_id))["dd_status"] == "passed"


async def test_14_internal_notes_never_reach_wordpress(world: World) -> None:
    crm_ids = [await world.new_deal(street=f"{number} Elm St") for number in range(3)]
    await world.settle()
    secrets = []
    async with world.running(), world.running():
        for step in range(5):
            for crm_id in crm_ids:
                secret = f"SECRET-{uuid4().hex}"
                secrets.append(secret)
                item, post = await world.list_item(crm_id), await world.post(crm_id)
                await world.edit_list(item["id"], InternalNotes=secret, DdStatus="Failed")
                await world.wordpress.edit(post.post_id, public_description=f"text {step}")
                await world.edit_crm(crm_id, amount=str(1000 + step), dealstage="listed")
            # Deleting a post makes Concord create it again, from everything it knows.
            await world.wordpress.delete((await world.post(crm_ids[step % 3])).post_id)
            await world.quiet()
        await world.quiet()

    assert len(world.wordpress.posts) == 3
    seen_by_wordpress = str(world.wordpress.posts) + str(world.wordpress.requests)
    assert seen_by_wordpress.count("SECRET-") == 0
    for write in await world.rows(outbox, target="wordpress"):
        assert not {"internal_notes", "dd_status", "inspection_date"} & set(write.fields)
    assert secrets[-1] in str(await world.list_items())  # the notes did arrive where they belong


async def test_15_a_write_whose_response_got_lost_is_not_made_twice(world: World) -> None:
    await world.lists.post("/_chaos", json={"lose_response_rate": 1})
    world.wordpress.lost_responses = 1
    crm_id = await world.new_deal()
    async with world.running():
        await asyncio.sleep(0.5)
        await world.lists.delete("/_chaos")
        await world.quiet()

    assert len(await world.list_items()) == len(world.wordpress.posts) == 1
    assert (await world.list_item(crm_id))["Stage"] == "Lead"
    assert await world.open_dlq() == []


async def test_16_replaying_an_old_dlq_entry_keeps_the_newer_value(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    world.wordpress.failures.extend([422])
    await world.edit_crm(crm_id, amount="500000")
    await world.settle()
    (entry,) = await world.open_dlq()

    # The deal moves on before anyone looks at the entry.
    await world.edit_crm(crm_id, amount="600000")
    replayed_at = len(world.wordpress.requests)
    await dead_letters.replay(world.database, entry.id, actor="rohan")
    await world.settle()

    assert (await world.post(crm_id)).fields["asking_price"] == 60_000_000
    # The replay writes Concord's copy, which may not have heard of the newer price yet. Then
    # WordPress gets the older price first, but it never goes back to it after the newer one.
    sent = [
        json.loads(body)["fields"]["asking_price"]
        for method, _, body in world.wordpress.requests[replayed_at:]
        if method == "PUT"
    ]
    assert sent[-1] == 60_000_000
    assert sent == sorted(sent)


async def test_17_a_person_saving_the_item_between_our_read_and_write_loses_nothing(
    world: World,
) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    item = await world.list_item(crm_id)
    runner = world.runner()
    lists = runner.adapters[System.LISTS]
    update = lists._update  # type: ignore[attr-defined]

    saved: list[str] = []

    async def someone_saves_first(read: Any, columns: Any) -> bool:
        if columns.get("AskingPrice") == 500_000.0 and not saved:
            saved.append("once")
            await world.edit_list(item["id"], InternalNotes="Roof needs work")
        return bool(await update(read, columns))

    lists._update = someone_saves_first  # type: ignore[attr-defined]
    await world.edit_crm(crm_id, amount="500000")
    await world.settle(runner)

    answers = [r["status"] for r in (await world.lists.get("/_chaos/requests")).json()]
    assert 412 in answers  # the list refused our write, which was based on the older version
    item = await world.list_item(crm_id)
    assert (item["AskingPrice"], item["InternalNotes"]) == (500_000, "Roof needs work")
    assert await world.open_dlq() == []
    assert (await reconcile(world)).findings == []  # Concord knows their notes as well


async def test_18_no_fresh_edit_is_reverted_while_reconciliation_runs(world: World) -> None:
    """People keep editing, and half of their webhooks get lost."""
    crm_ids = [await world.new_deal(street=f"{number} Elm St") for number in range(5)]
    await world.settle()
    posts = [await world.post(crm_id) for crm_id in crm_ids]
    items = [(await world.list_item(crm_id))["id"] for crm_id in crm_ids]
    await world.lose_webhooks(rate=0.5, seed=5)

    async with world.running(), world.running():
        runs = asyncio.create_task(keep_reconciling(world))
        for step in range(1, 31):
            for number, crm_id in enumerate(crm_ids):
                await world.edit_crm(crm_id, amount=str(step))
                await world.edit_list(items[number], InternalNotes=f"note {step}")
                await world.wordpress.edit(posts[number].post_id, public_description=f"text {step}")
        reports = await stop(runs)
        await world.quiet(60)
    await reconcile(world)
    await world.settle()

    assert len(reports) >= 2
    assert await world.conflicts() == []  # nobody broke a rule
    for crm_id in crm_ids:
        item, post = await world.list_item(crm_id), await world.post(crm_id)
        assert (await world.crm_deal(crm_id))["amount"] == "30"
        assert (item["AskingPrice"], post.fields["asking_price"]) == (30, 3000)
        assert item["InternalNotes"] == "note 30"
        assert item["PublicDescription"] == post.fields["public_description"] == "text 30"
    assert (await reconcile(world)).findings == []


async def keep_reconciling(world: World) -> list[Report]:
    reports: list[Report] = []
    while not any(task.get_name() == "stop" for task in asyncio.all_tasks()):
        reports.append(await reconcile(world))
    return reports


async def stop(runs: asyncio.Task[list[Report]]) -> list[Report]:
    marker = asyncio.create_task(asyncio.sleep(60), name="stop")
    try:
        return await runs
    finally:
        marker.cancel()


async def test_19_events_for_a_new_deal_handled_at_once_create_one_record(world: World) -> None:
    await world.crm.post("/_chaos", json={"duplicate_webhooks": 3, "reuse_event_id_rate": 0})
    for number in range(20):
        crm_id = await world.new_deal(street=f"{number} Elm St")
        await world.edit_crm(crm_id, city="Dallas")
    async with world.running(), world.running(), world.running():
        await world.quiet()

    async with world.database.connect() as db:
        owners = (
            await db.scalars(select(mappings.c.deal_id).where(mappings.c.system == "crm"))
        ).all()
    assert len(set(owners)) == 20
    assert len(await world.list_items()) == len(world.wordpress.posts) == 20
