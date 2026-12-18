"""Changes made in one system reach the others, whatever goes wrong on the way.

These assert what each system actually stores, not only what Concord believes.
"""

import asyncio
import time
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text

from concord import dlq as dead_letters
from concord.adapters.base import NotSentError, Snapshot
from concord.adapters.gateway import Limits
from concord.db.claims import LostClaimError, claim_job, claim_write, update_claimed
from concord.db.schema import audit_log, dlq, jobs, mappings, outbox, target_health
from concord.models import System
from simulators.crm_sim.app import DEALS
from simulators.lists_sim.app import ITEMS
from tests.world import World, unreachable

pytestmark = pytest.mark.integration


async def delivered(world: World, target: str) -> int:
    return len(await world.rows(outbox, target=target, state="delivered"))


# --- The normal case


async def test_a_deal_from_lead_to_sold(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()

    item, post = await world.list_item(crm_id), await world.post(crm_id)
    assert (item["Stage"], item["AskingPrice"], item["City"]) == ("Lead", 450_000, "Austin")
    assert item["OwnerEmail"] == "owner@example.com"
    assert (post.fields["stage"], post.fields["published"]) == ("Lead", False)
    assert "owner_email" not in post.fields
    deal = await world.crm_deal(crm_id)
    assert (deal["dd_status"], deal["concord_deal_id"]) == ("not_started", post.deal_id)

    await world.edit_list(item["id"], DdStatus="Passed", InternalNotes="Seller is in a hurry")
    await world.wordpress.edit(post.post_id, public_description="Sunny", photo_urls=["https://x/1"])
    await world.settle()

    assert (await world.crm_deal(crm_id))["dd_status"] == "passed"
    item = await world.list_item(crm_id)
    assert (item["PublicDescription"], item["PhotoUrls"]) == ("Sunny", "https://x/1")

    for option, stage, published in [
        ("listed", "Listed", True),
        ("under_contract", "UnderContract", True),
        ("sold", "Sold", False),
    ]:
        await world.edit_crm(crm_id, dealstage=option)
        await world.settle()

        item, post = await world.list_item(crm_id), await world.post(crm_id)
        assert item["Stage"] == stage
        assert (post.fields["stage"], post.fields["published"]) == (stage, published)

    # What the other owners entered survived every one of those writes.
    assert (item["DdStatus"], item["InternalNotes"]) == ("Passed", "Seller is in a hurry")
    assert post.fields["public_description"] == "Sunny"
    assert await world.open_dlq() == []
    assert await world.conflicts() == []


async def test_internal_notes_never_reach_wordpress_or_the_crm(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    item = await world.list_item(crm_id)
    await world.edit_list(item["id"], InternalNotes="TOP-SECRET")
    await world.settle()
    await world.wordpress.delete((await world.post(crm_id)).post_id)  # forces a full re-creation
    await world.edit_crm(crm_id, dealstage="listed")
    await world.settle()

    assert len(world.wordpress.posts) == 1
    assert "TOP-SECRET" not in str(world.wordpress.posts) + str(world.wordpress.requests)
    assert "TOP-SECRET" not in str(await world.crm_deal(crm_id))
    for write in await world.rows(outbox):
        assert "internal_notes" not in write.fields


async def test_our_own_writes_cause_no_further_writes(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    before = len(await world.rows(outbox))

    await world.edit_crm(crm_id, amount="500000")
    await world.settle()

    # One each for the list and WordPress. Both sent webhooks about it, and nothing followed.
    assert len(await world.rows(outbox)) == before + 2
    assert await world.conflicts() == []


# --- Webhooks that misbehave


@pytest.mark.parametrize("copies", [2, 5, 50])
async def test_duplicated_webhooks_cause_one_write_per_system(world: World, copies: int) -> None:
    faults = {"duplicate_webhooks": copies, "delay_webhooks_seconds": 0.2}
    await world.crm.post("/_chaos", json=faults)
    await world.lists.post("/_chaos", json=faults)

    await world.new_deal()
    await world.settle()

    assert [await delivered(world, system) for system in System] == [1, 1, 1]
    assert len(await world.list_items()) == len(world.wordpress.posts) == 1


async def test_events_in_any_order_end_in_the_newest_state(world: World) -> None:
    await world.crm.post("/_chaos", json={"reorder_window_seconds": 0.3, "seed": 3})
    crm_id = await world.new_deal()
    async with world.running():
        for amount in range(100_000, 100_020):
            await world.edit_crm(crm_id, amount=str(amount))
            await asyncio.sleep(0.02)
        await world.edit_crm(crm_id, dealstage="listed")
        await world.quiet()

    post = await world.post(crm_id)
    assert (post.fields["asking_price"], post.fields["stage"]) == (10_001_900, "Listed")
    assert (await world.list_item(crm_id))["AskingPrice"] == 100_019


async def test_a_state_older_than_the_last_one_is_ignored(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    async with world.database.begin() as db:
        newer = mappings.c.last_applied_version + 60_000
        await db.execute(
            mappings.update().where(mappings.c.system == "crm").values(last_applied_version=newer)
        )

    await world.edit_crm(crm_id, amount="1")
    await world.settle()

    assert (await world.post(crm_id)).fields["asking_price"] == 45_000_000


async def test_an_expired_change_feed_is_read_from_the_start(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    item = await world.list_item(crm_id)

    await world.lists.post("/_chaos/expire-tokens")
    await world.edit_list(item["id"], DdStatus="Failed")
    await world.settle()

    assert (await world.crm_deal(crm_id))["dd_status"] == "failed"


# --- Edits where they don't belong


async def test_an_edit_by_a_non_owner_is_reverted_and_recorded(world: World) -> None:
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


async def test_an_edit_made_while_our_write_is_in_flight_is_still_reverted(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    post = await world.post(crm_id)
    await world.edit_crm(crm_id, amount="500000")
    await asyncio.sleep(0.1)
    runner = world.runner()
    assert await runner.processor.run_next("w")

    # Our write arrives, but its response is lost. Then someone edits the same post, and the retry
    # changes nothing, because WordPress has already seen its key.
    world.wordpress.lost_responses = 1
    while await delivered(world, "wordpress") == 1 and world.wordpress.lost_responses:
        assert await runner.dispatcher.run_next("w")
    assert post.fields["asking_price"] == 50_000_000
    await world.wordpress.edit(post.post_id, asking_price=1)
    await world.settle()

    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    assert len(await world.conflicts()) == 1


async def test_an_owners_edit_while_our_write_waits_is_not_a_conflict(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    post = await world.post(crm_id)
    runner = world.runner()
    await world.edit_crm(crm_id, amount="500000")
    while not await world.rows(outbox, target="wordpress", state="pending"):
        await runner.processor.run_next("w")

    # The post still has the old price, because our write hasn't been sent yet.
    await world.wordpress.edit(post.post_id, public_description="Sunny")
    while await runner.processor.run_next("w"):
        pass

    assert await world.conflicts() == []
    await world.settle()
    assert await world.conflicts() == []
    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    assert (await world.list_item(crm_id))["PublicDescription"] == "Sunny"


async def test_a_read_from_just_before_our_write_is_not_a_conflict(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    post = await world.post(crm_id)
    runner = world.runner()
    await world.edit_crm(crm_id, amount="500000")
    while not await world.rows(outbox, target="wordpress", state="pending"):
        await runner.processor.run_next("w")
    await world.wordpress.edit(post.post_id, public_description="Sunny")
    adapter = runner.adapters[System.WORDPRESS]
    read = adapter.fetch

    async def read_then_let_our_write_arrive(external_id: str) -> Snapshot | None:
        snapshot = await read(external_id)
        while await runner.dispatcher.run_next("w"):
            pass
        return snapshot

    monkeypatch.setattr(adapter, "fetch", read_then_let_our_write_arrive)
    while await runner.processor.run_next("w"):
        pass
    monkeypatch.undo()

    assert post.fields["asking_price"] == 50_000_000
    await world.settle()
    assert await world.conflicts() == []
    assert (await world.list_item(crm_id))["PublicDescription"] == "Sunny"


async def test_a_record_deleted_by_a_non_owner_comes_back_complete(world: World) -> None:
    crm_id = await world.new_deal(dealstage="listed")
    await world.settle()
    post, item = await world.post(crm_id), await world.list_item(crm_id)
    await world.wordpress.edit(post.post_id, public_description="Sunny")
    await world.edit_list(item["id"], InternalNotes="Call back", DdStatus="Passed")
    await world.settle()

    await world.wordpress.delete(post.post_id)
    await world.lists.delete(f"{ITEMS}/{item['id']}")
    await world.settle()

    new_post, new_item = await world.post(crm_id), await world.list_item(crm_id)
    assert new_post.post_id != post.post_id
    assert (new_post.fields["public_description"], new_post.fields["published"]) == ("Sunny", True)
    assert new_item["id"] != item["id"]
    assert (new_item["InternalNotes"], new_item["DdStatus"]) == ("Call back", "Passed")
    assert len(await world.conflicts()) == 2


async def test_deleting_the_deal_in_the_crm_withdraws_it(world: World) -> None:
    crm_id = await world.new_deal(dealstage="listed")
    await world.settle()

    await world.crm.delete(f"{DEALS}/{crm_id}")
    await world.settle()

    assert (await world.list_item(crm_id))["Stage"] == "Withdrawn"
    assert (await world.post(crm_id)).fields["published"] is False

    # There is no CRM record to copy this to, and that isn't an error.
    await world.edit_list((await world.list_item(crm_id))["id"], DdStatus="Failed")
    await world.settle()
    assert await world.open_dlq() == []


async def test_an_item_that_concord_did_not_create_is_left_alone(world: World) -> None:
    await world.lists.post(ITEMS, json={"fields": {"Title": "Lunch menu"}})
    await world.settle()

    (item,) = await world.list_items()
    assert item["Title"] == "Lunch menu"
    assert await world.rows(outbox) == []


async def test_a_copy_of_an_item_is_left_alone(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    original = await world.list_item(crm_id)
    copied = {name: value for name, value in original.items() if name != "id"}
    copied |= {"Title": "Copy", "DdStatus": "Failed"}
    copy_id = (await world.lists.post(ITEMS, json={"fields": copied})).json()["id"]
    await world.edit_crm(crm_id, amount="500000")
    await world.settle()

    prices = {item["id"]: item["AskingPrice"] for item in await world.list_items()}
    assert prices == {original["id"]: 500_000, copy_id: 450_000}
    assert (await world.crm_deal(crm_id))["dd_status"] == "not_started"


# --- Systems that misbehave


async def test_random_server_errors_are_retried_until_everything_arrives(world: World) -> None:
    for seed, simulator in enumerate((world.crm, world.lists)):
        await simulator.post("/_chaos", json={"error_rate": 0.3, "seed": seed})
    async with world.running():
        created = [await create_despite_errors(world, f"{number} Elm St") for number in range(10)]
        await world.quiet()
    for simulator in (world.crm, world.lists):
        await simulator.delete("/_chaos")

    assert sorted(item["Street"] for item in await world.list_items()) == sorted(created)
    assert len(world.wordpress.posts) == 10
    assert await world.open_dlq() == []


async def create_despite_errors(world: World, street: str) -> str:
    while True:
        values = {"dealname": street, "dealstage": "lead", "street": street, "amount": "1"}
        address = {"city": "Austin", "state": "TX", "zip": "78701"}
        response = await world.crm.post(DEALS, json={"properties": values | address})
        if response.status_code == 201:
            return street


async def test_a_lost_response_creates_no_duplicate(world: World) -> None:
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


async def test_people_saving_the_item_at_the_same_time_lose_nothing(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lists.post("/_chaos", json={"conflict_rate": 0.5})

    for amount in ("1", "2", "3"):
        await world.edit_crm(crm_id, amount=amount)
        await world.settle()

    assert (await world.list_item(crm_id))["AskingPrice"] == 3
    assert await world.open_dlq() == []
    answers = [r["status"] for r in (await world.lists.get("/_chaos/requests")).json()]
    assert 412 in answers  # so the list did refuse a write that was based on an old version


async def test_a_refused_write_goes_to_the_dlq_at_once_and_can_be_replayed(world: World) -> None:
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

    # The deal moves on before anyone looks at the entry, so replaying must not send old values.
    await world.edit_crm(crm_id, amount="600000")
    await dead_letters.replay(world.database, entry.id, actor="rohan")
    await world.settle()

    assert (await world.post(crm_id)).fields["asking_price"] == 60_000_000
    assert await world.open_dlq() == []
    with pytest.raises(dead_letters.DlqError):
        await dead_letters.replay(world.database, entry.id, actor="rohan")
    (replayed,) = await world.rows(audit_log, action="dlq_replayed")
    assert (replayed.actor, replayed.details["entry"]) == ("rohan", entry.id)


async def test_events_after_a_refused_write_do_not_send_it_again(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    world.wordpress.failures.extend([422])
    await world.edit_crm(crm_id, amount="500000")
    await world.settle()

    await world.wordpress.edit((await world.post(crm_id)).post_id, public_description="Sunny")
    await world.settle()

    assert len(await world.open_dlq()) == 1
    assert await world.conflicts() == []  # the old price is our own, not someone's edit
    assert (await world.list_item(crm_id))["PublicDescription"] == "Sunny"


async def test_an_entry_closes_itself_once_a_later_write_succeeds(world: World) -> None:
    crm_id, other_id = await world.new_deal(), await world.new_deal(street="13 Elm St")
    await world.settle()
    world.wordpress.failures.extend([422, 422])
    await world.edit_crm(crm_id, amount="500000")
    await world.edit_crm(other_id, amount="500000")
    await world.settle()
    assert len(await world.open_dlq()) == 2

    await world.edit_crm(crm_id, amount="600000")
    await world.settle()

    (still_open,) = await world.open_dlq()
    assert still_open.deal_id == await world.deal_id(other_id)
    (closed,) = await world.rows(dlq, state="superseded")
    assert closed.deal_id == await world.deal_id(crm_id)
    assert closed.resolution_reason == "a later attempt succeeded"


async def test_a_deal_id_removed_by_a_person_is_written_back(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    item = await world.list_item(crm_id)

    await world.edit_list(item["id"], ConcordDealId=None)
    await world.settle()

    assert (await world.list_item(crm_id))["id"] == item["id"]


async def test_discarding_an_entry_needs_a_reason(world: World) -> None:
    world.wordpress.failures.extend([422])
    await world.new_deal()
    await world.settle()
    (entry,) = await world.open_dlq()

    with pytest.raises(dead_letters.DlqError):
        await dead_letters.discard(world.database, entry.id, "rohan", " ")
    await dead_letters.discard(world.database, entry.id, "rohan", "test data")

    (closed,) = await world.rows(dlq)
    assert (closed.state, closed.resolution_reason) == ("discarded", "test data")


async def test_a_record_that_stays_broken_has_one_entry(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.edit_crm(crm_id, dealstage="listed", amount="")
    await world.settle()
    (first,) = await world.open_dlq()

    await world.edit_crm(crm_id, city="Dallas")
    await world.settle()

    (entry,) = await world.open_dlq()
    assert entry.id == first.id
    assert entry.job_id > first.job_id
    assert entry.fetched_state["address"]["city"] == "Dallas"


async def test_an_invalid_record_waits_in_the_dlq_until_its_owner_fixes_it(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()

    await world.edit_crm(crm_id, dealstage="listed", amount="")
    await world.settle()

    (entry,) = await world.open_dlq()
    assert "price" in entry.error
    assert entry.fetched_state["stage"] == "Listed"
    assert (await world.post(crm_id)).fields["published"] is False

    await world.edit_crm(crm_id, amount="475000")
    await world.settle()
    assert (await world.post(crm_id)).fields["asking_price"] == 47_500_000
    assert await world.open_dlq() == []


async def test_a_paused_system_is_not_called_even_by_work_already_under_way(world: World) -> None:
    crm_id = await world.new_deal()
    async with world.database.begin() as db:
        pause = func.now() + text("interval '30 seconds'")
        await db.execute(target_health.update().values(blocked_until=pause))
    await world.crm.delete("/_chaos/requests")

    with pytest.raises(NotSentError) as refused:
        await world.runner().adapters[System.CRM].fetch(crm_id)

    assert 25 < refused.value.retry_after <= 30
    assert (await world.crm.get("/_chaos/requests")).json() == []


@pytest.mark.parametrize("status", [429, 503])
async def test_nothing_is_sent_before_retry_after_is_over(world: World, status: int) -> None:
    crm_ids = [await world.new_deal() for _ in range(5)]
    await world.settle()
    world.wordpress.retry_after = 1
    world.wordpress.failures.extend([status])
    sent = len(world.wordpress.requests)
    async with world.running(world.runner(write_workers=1)):
        for crm_id in crm_ids:
            await world.edit_crm(crm_id, amount="500000")
        while len(world.wordpress.requests) == sent:
            await asyncio.sleep(0.005)
        asked_to_wait = time.monotonic()
        while len(world.wordpress.requests) == sent + 1:
            await asyncio.sleep(0.005)
        waited = time.monotonic() - asked_to_wait
        await world.quiet()

    assert waited >= 0.95
    prices = [post.fields["asking_price"] for post in world.wordpress.posts.values()]
    assert prices == [50_000_000] * 5
    assert await world.open_dlq() == []


async def test_an_outage_opens_the_breaker_and_uses_up_no_retries(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    working = world.http._mounts
    key = next(pattern for pattern in working if "wordpress" in pattern.pattern)
    transport = working[key]
    working[key] = unreachable()

    async with world.running():
        await world.edit_crm(crm_id, amount="500000")
        await asyncio.sleep(3)

        (health,) = await world.rows(target_health, system="wordpress")
        (write,) = await world.rows(outbox, target="wordpress", state="pending")
        assert health.breaker in ("open", "half_open")
        assert health.failed_probes >= 2
        assert write.attempts == 5  # what it took to open the breaker
        # The other systems weren't held up.
        assert (await world.list_item(crm_id))["AskingPrice"] == 500_000

        working[key] = transport
        await world.quiet()

    (health,) = await world.rows(target_health, system="wordpress")
    assert (health.breaker, health.failures, health.blocked_until) == ("closed", 0, None)
    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    assert await world.open_dlq() == []


async def test_several_workers_share_one_rate_limit(world: World) -> None:
    limits = Limits(rate=20, burst=5)
    runners = [world.runner(limits) for _ in range(4)]
    http = httpx.Request("GET", "http://crm/crm/v3/objects/deals/1")
    http.headers["Authorization"] = "Bearer wrong"  # answered with 401, which costs a request too
    started = time.monotonic()

    async def hammer(runner: Any) -> None:
        for _ in range(10):
            gateway = runner.adapters[System.CRM]._gateway
            await gateway.send(http, expected=frozenset({401}))

    await asyncio.gather(*(hammer(runner) for runner in runners))

    assert time.monotonic() - started >= (40 - 5) / 20 * 0.95


# --- Workers that die


async def test_a_dead_workers_job_is_taken_over(world: World) -> None:
    crm_id = await world.new_deal()
    await asyncio.sleep(0.1)
    abandoned = await claim_job(world.database, "dies", lease_seconds=0.3)
    assert abandoned is not None
    assert await claim_job(world.database, "other", lease_seconds=60) is None

    await asyncio.sleep(0.3)
    await world.settle()

    assert (await world.list_item(crm_id))["Stage"] == "Lead"
    (job,) = await world.rows(jobs, source="crm", id=abandoned.id)
    assert (job.state, job.attempts) == ("done", 1)
    # If it wasn't dead but only slow, it can't save its outdated result any more.
    async with world.database.begin() as db:
        with pytest.raises(LostClaimError):
            await update_claimed(db, abandoned, state="done")


async def test_a_write_that_got_through_before_the_crash_is_not_repeated(world: World) -> None:
    crm_id = await world.new_deal()
    await asyncio.sleep(0.1)
    runner = world.runner()
    while await runner.processor.run_next("w"):
        pass
    write = None
    while write is None or write.target != System.LISTS:
        write = await claim_write(world.database, "dies", lease_seconds=0.3)
        assert write is not None
    deal_id = await world.deal_id(crm_id)
    adapter = runner.adapters[System.LISTS]
    owned = {"dd_status": "NotStarted", "inspection_date": None, "internal_notes": ""}
    await adapter.write(deal_id, None, write.fields, owned, write.idempotency_key)

    await asyncio.sleep(0.4)  # killed here, before it could save the result
    await world.settle()

    assert len(await world.list_items()) == 1
    assert len(world.wordpress.posts) == 1


async def test_work_that_keeps_killing_workers_ends_in_the_dlq(world: World) -> None:
    await world.new_deal()
    await asyncio.sleep(0.1)
    for _ in range(3):
        assert await claim_job(world.database, "dies", lease_seconds=0.01)
        await asyncio.sleep(0.05)

    await world.settle(world.runner(retry_max_attempts=3))

    (entry,) = await world.open_dlq()
    assert "gave up" in entry.error


async def test_a_worker_told_to_stop_hands_its_work_back(world: World) -> None:
    await world.new_deal()
    await world.crm.post("/_chaos", json={"slow_rate": 1, "slow_seconds": 30})
    async with world.running(world.runner(shutdown_seconds=0.2)):
        while not await world.rows(jobs, state="running"):
            await asyncio.sleep(0.005)

    (job,) = await world.rows(jobs)
    assert (job.state, job.attempts) == ("queued", 0)

    await world.crm.delete("/_chaos")
    await world.settle()
    assert len(await world.list_items()) == len(world.wordpress.posts) == 1


async def test_a_worker_told_to_stop_hands_its_write_back(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lists.post("/_chaos", json={"slow_rate": 1, "slow_seconds": 30})
    await world.edit_crm(crm_id, amount="500000")
    async with world.running(world.runner(shutdown_seconds=0.2)):
        while not await world.rows(outbox, target="lists", state="sending"):
            await asyncio.sleep(0.005)

    (write,) = await world.rows(outbox, target="lists", state="pending")
    assert write.attempts == 0

    await world.lists.delete("/_chaos")
    await world.settle()
    assert (await world.list_item(crm_id))["AskingPrice"] == 500_000


# --- Many things at once


async def test_a_newer_write_replaces_the_one_still_waiting(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    runner = world.runner()

    async def planned_price() -> Any:
        waiting = await world.rows(outbox, target="wordpress", state="pending")
        return waiting[0].fields["asking_price"] if waiting else None

    async with asyncio.timeout(10):
        for amount, cents in (("1", 100), ("2", 200)):
            await world.edit_crm(crm_id, amount=amount)
            while await planned_price() != cents:
                await runner.processor.run_next("w")
    await world.settle()

    writes = await world.rows(outbox, target="wordpress")
    assert [write.state for write in writes] == ["delivered", "superseded", "delivered"]
    assert not any('"asking_price": 100,' in body for _, _, body in world.wordpress.requests)
    assert {job.attempts for job in await world.rows(jobs)} == {0}


async def test_one_record_is_never_worked_on_twice_at_the_same_time(world: World) -> None:
    crm_id = await world.new_deal()
    await asyncio.sleep(0.1)
    first = await claim_job(world.database, "a", lease_seconds=60)
    for amount in ("1", "2", "3"):
        await world.edit_crm(crm_id, amount=amount)
    await asyncio.sleep(0.2)
    assert first is not None
    assert await claim_job(world.database, "b", lease_seconds=60) is None

    async with world.database.begin() as db:
        await update_claimed(db, first, state="queued")
    second = await claim_job(world.database, "b", lease_seconds=60)

    # Reading the record once is enough for all the events that came before.
    assert second is not None
    waiting = await world.rows(jobs, absorbed_by=second.id)
    assert len(waiting) >= 1
    assert {job.state for job in waiting} == {"done"}
    assert await world.rows(jobs, state="queued") == []


async def test_many_deals_and_editors_with_three_worker_processes(world: World) -> None:
    crm_ids = [await world.new_deal(street=f"{number} Elm St") for number in range(10)]
    async with world.running(), world.running(), world.running():
        await world.quiet()
        items = {item["Street"]: item["id"] for item in await world.list_items()}
        for step in range(5):
            for number, crm_id in enumerate(crm_ids):
                await world.edit_crm(crm_id, amount=str(1000 * number + step + 1))
                item_id = items[f"{number} Elm St"]
                await world.edit_list(item_id, InternalNotes=f"note {step}", AskingPrice=step + 1)
                post = await world.post(crm_id)
                await world.wordpress.edit(
                    post.post_id, public_description=f"text {step}", stage="Sold"
                )
        await world.quiet(60)

    assert len(await world.list_items()) == len(world.wordpress.posts) == 10
    for number, crm_id in enumerate(crm_ids):
        item, post = await world.list_item(crm_id), await world.post(crm_id)
        price = 1000 * number + 5
        assert (item["AskingPrice"], item["InternalNotes"]) == (price, "note 4")
        assert item["PublicDescription"] == post.fields["public_description"] == "text 4"
        assert (post.fields["asking_price"], post.fields["stage"]) == (price * 100, "Lead")
    assert await world.open_dlq() == []


async def test_new_deals_are_created_once_by_competing_workers(world: World) -> None:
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
