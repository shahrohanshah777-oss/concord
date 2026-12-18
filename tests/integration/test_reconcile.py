"""Reconciliation finds and repairs what the webhooks missed, and nothing else."""

import asyncio
from collections import Counter
from typing import Any

import pytest
from httpx import MockTransport, Response

from concord.adapters.gateway import Limits
from concord.db.claims import claim_job
from concord.db.schema import audit_log, jobs, mappings, outbox, reconcile_runs
from concord.models import System
from concord.reconcile.reconciler import AlreadyRunningError, Reconciler
from concord.reconcile.report import Finding, Report, as_markdown, load_report
from concord.retry import RetryPolicy
from simulators.crm_sim.app import DEALS
from simulators.lists_sim.app import ITEMS
from tests.world import World, unreachable

pytestmark = pytest.mark.integration


async def reconcile(world: World, **options: Any) -> Report:
    return await world.runner().reconciler.run(**options)


async def only_finding(world: World) -> Finding:
    """Reconcile, let the repairs finish, and check that a second look finds nothing."""
    (finding,) = (await reconcile(world)).findings
    await world.settle()
    assert (await reconcile(world)).findings == []
    return finding


def kinds(report: Report) -> Counter[tuple[str, str]]:
    return Counter((found.system.value, found.kind.value) for found in report.findings)


# --- Each kind of drift


async def test_systems_that_agree_need_nothing(world: World) -> None:
    for number in range(3):
        await world.new_deal(street=f"{number} Elm St", dealstage="listed")
    await world.settle()
    before = len(await world.rows(jobs)), len(await world.rows(outbox))

    report = await reconcile(world)

    assert (report.findings, report.errors, report.rechecked) == ([], {}, 0)
    assert report.records_read == {"crm": 3, "lists": 3, "wordpress": 3}
    assert (len(await world.rows(jobs)), len(await world.rows(outbox))) == before


async def test_a_deal_nobody_told_us_about_is_created_everywhere(world: World) -> None:
    await world.lose_webhooks()
    crm_id = await world.new_deal(dealstage="listed")

    finding = await only_finding(world)

    assert (finding.system, finding.kind, finding.external_id) == ("crm", "new_deal", crm_id)
    assert (await world.list_item(crm_id))["Stage"] == "Listed"
    assert (await world.post(crm_id)).fields["published"] is True


async def test_a_lost_change_is_taken_from_its_owner(world: World) -> None:
    crm_id = await world.new_deal(dealstage="listed")
    await world.settle()
    await world.lose_webhooks()
    await world.edit_crm(crm_id, dealstage="sold", amount="475000")

    finding = await only_finding(world)

    assert (finding.system, finding.kind) == ("crm", "mismatch")
    assert finding.repair == "copy to lists and wordpress"
    assert finding.fields["asking_price"] == {"concord": 45_000_000, "found": 47_500_000}
    assert finding.fields["stage"] == {"concord": "Listed", "found": "Sold"}
    assert (await world.list_item(crm_id))["Stage"] == "Sold"
    assert (await world.post(crm_id)).fields["published"] is False


async def test_a_lost_edit_by_a_non_owner_is_reverted_and_recorded(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lose_webhooks()
    post = await world.post(crm_id)
    await world.wordpress.edit(post.post_id, asking_price=1)

    finding = await only_finding(world)

    assert (finding.system, finding.kind) == ("wordpress", "conflict")
    assert finding.fields == {"asking_price": {"concord": 45_000_000, "found": 1}}
    assert (await world.post(crm_id)).fields["asking_price"] == 45_000_000
    assert len(await world.conflicts()) == 1


async def test_one_record_can_hold_a_good_and_a_bad_edit(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lose_webhooks()
    item = await world.list_item(crm_id)
    await world.edit_list(item["id"], DdStatus="Passed", Stage="Sold")

    report = await reconcile(world)
    await world.settle()

    assert kinds(report) == {("lists", "mismatch"): 1, ("lists", "conflict"): 1}
    assert (await world.crm_deal(crm_id))["dd_status"] == "passed"
    assert (await world.list_item(crm_id))["Stage"] == "Lead"


async def test_records_deleted_unnoticed_come_back_complete(world: World) -> None:
    crm_id = await world.new_deal(dealstage="listed")
    await world.settle()
    post, item = await world.post(crm_id), await world.list_item(crm_id)
    await world.edit_list(item["id"], InternalNotes="Call back")
    await world.settle()
    await world.lose_webhooks()
    await world.wordpress.delete(post.post_id)
    await world.lists.delete(f"{ITEMS}/{item['id']}")

    report = await reconcile(world)
    await world.settle()

    assert kinds(report) == {("lists", "missing"): 1, ("wordpress", "missing"): 1}
    assert (await world.list_item(crm_id))["InternalNotes"] == "Call back"
    assert (await world.post(crm_id)).fields["published"] is True
    assert (await reconcile(world)).findings == []


async def test_a_deal_deleted_unnoticed_in_the_crm_is_withdrawn(world: World) -> None:
    crm_id = await world.new_deal(dealstage="listed")
    await world.settle()
    await world.lose_webhooks()
    await world.crm.delete(f"{DEALS}/{crm_id}")

    finding = await only_finding(world)

    assert (finding.system, finding.kind, finding.repair) == ("crm", "missing", "withdraw the deal")
    assert (await world.post(crm_id)).fields["published"] is False


async def test_a_write_that_was_given_up_is_sent_again(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    world.wordpress.failures.extend([422])
    await world.edit_crm(crm_id, amount="500000")
    await world.settle()
    assert len(await world.open_dlq()) == 1

    finding = await only_finding(world)

    assert (finding.system, finding.problem) == ("wordpress", "our last write never arrived")
    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    assert await world.open_dlq() == []  # nothing is left to decide about
    assert await world.conflicts() == []


async def test_a_record_that_could_not_be_created_is_created(world: World) -> None:
    world.wordpress.failures.extend([422])
    crm_id = await world.new_deal()
    await world.settle()
    assert world.wordpress.posts == {}

    finding = await only_finding(world)

    assert (finding.system, finding.kind, finding.external_id) == ("wordpress", "missing", None)
    assert (await world.post(crm_id)).fields["stage"] == "Lead"
    assert await world.open_dlq() == []


async def test_records_without_a_deal_are_reported_and_left_alone(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    original = await world.list_item(crm_id)
    copied = {name: value for name, value in original.items() if name != "id"}
    await world.lists.post(ITEMS, json={"fields": copied | {"Title": "Copy"}})
    await world.lists.post(ITEMS, json={"fields": {"Title": "Lunch menu"}})
    await world.settle()
    before = await world.list_items(), len(await world.rows(jobs))

    for _ in range(2):  # they stay in the report for as long as they exist
        report = await reconcile(world)
        assert kinds(report) == {("lists", "orphan"): 2}
        assert {found.repair for found in report.findings} == {None}

    assert (await world.list_items(), len(await world.rows(jobs))) == before


async def test_a_removed_deal_id_is_written_back(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lose_webhooks()
    item = await world.list_item(crm_id)
    await world.edit_list(item["id"], ConcordDealId=None)

    finding = await only_finding(world)

    assert (finding.system, list(finding.fields)) == ("lists", ["deal_id"])
    assert (await world.list_item(crm_id))["id"] == item["id"]


async def test_an_invalid_value_goes_to_the_dlq_until_its_owner_fixes_it(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lose_webhooks()
    await world.edit_crm(crm_id, dealstage="listed", amount="")

    for _ in range(2):
        (finding,) = (await reconcile(world)).findings
        await world.settle()
        assert "asking_price is required" in finding.problem
        assert finding.fields["stage"] == {"concord": "Lead", "found": "Listed"}
        assert len(await world.open_dlq()) == 1  # one entry, however many nights it takes

    await world.edit_crm(crm_id, amount="475000")
    await only_finding(world)
    assert (await world.post(crm_id)).fields["published"] is True
    assert await world.open_dlq() == []


async def test_a_record_restored_from_a_backup_is_not_ignored_as_outdated(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    post = await world.post(crm_id)
    backup = dict(post.fields), post.version
    await world.edit_crm(crm_id, amount="500000")
    await world.wordpress.edit(post.post_id, public_description="Written after the backup")
    await world.settle()
    post.fields, post.version = backup
    before = await world.rows(mappings)
    await reconcile(world, dry_run=True)
    assert await world.rows(mappings) == before

    report = await reconcile(world)
    await world.settle()

    assert "backup" in report.findings[0].problem
    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    # WordPress owns the description, so what it holds now is what counts.
    assert (await world.list_item(crm_id))["PublicDescription"] == ""
    assert (await reconcile(world)).findings == []


async def test_a_deal_restored_in_the_crm_is_synced_again(world: World) -> None:
    await world.new_deal()
    await world.settle()
    async with world.database.begin() as db:  # as it is after a deletion and a restoration
        is_crm = mappings.c.system == "crm"
        await db.execute(mappings.update().where(is_crm).values(deleted_at=mappings.c.updated_at))

    finding = await only_finding(world)

    assert finding.problem == "exists again after its deletion"


# --- A dry run


async def test_a_dry_run_reports_the_same_and_changes_nothing(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lose_webhooks()
    await world.edit_crm(crm_id, amount="500000")
    await world.new_deal(street="13 Elm St")
    await world.wordpress.delete((await world.post(crm_id)).post_id)
    tables = jobs, outbox, mappings, audit_log
    before = [await world.rows(table) for table in tables]

    dry = await reconcile(world, dry_run=True)
    assert [await world.rows(table) for table in tables] == before
    real = await reconcile(world)

    assert dry.findings == real.findings
    assert kinds(dry) == {
        ("crm", "mismatch"): 1,
        ("crm", "new_deal"): 1,
        ("wordpress", "missing"): 1,
    }
    assert [run.dry_run for run in await world.rows(reconcile_runs)] == [True, False]


# --- Many records, and systems that misbehave


async def test_a_fifth_of_all_webhooks_lost(world: World) -> None:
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


async def test_every_page_is_read(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("concord.adapters.crm.PAGE_SIZE", "2")
    monkeypatch.setattr("simulators.lists_sim.app.PAGE_SIZE", 2)
    world.wordpress.largest_page = 2
    for number in range(5):
        await world.new_deal(street=f"{number} Elm St")
    await world.settle()

    report = await reconcile(world)

    assert report.findings == []
    assert report.records_read == {"crm": 5, "lists": 5, "wordpress": 5}


async def test_a_system_that_fails_now_and_then_is_read_completely(world: World) -> None:
    for number in range(3):
        await world.new_deal(street=f"{number} Elm St")
    await world.settle()
    world.wordpress.failures.extend([500, 429, 500])
    world.wordpress.retry_after = None

    report = await reconcile(world)

    assert (report.errors, report.findings) == ({}, [])
    assert report.records_read[System.WORDPRESS] == 3


async def test_a_system_that_is_down_is_not_taken_for_an_empty_one(world: World) -> None:
    crm_id = await world.new_deal(dealstage="listed")
    await world.settle()
    await world.lose_webhooks()
    item = await world.list_item(crm_id)
    await world.edit_list(item["id"], DdStatus="Passed")
    routes = world.http._mounts
    crm = next(pattern for pattern in routes if pattern.pattern == "http://crm")
    working, routes[crm] = routes[crm], unreachable()
    runner = world.runner()
    reconciler = Reconciler(world.database, runner.adapters, RetryPolicy(0.01), 1)

    report = await reconciler.run()
    routes[crm] = working
    await world.settle()

    # The CRM couldn't be read, and that is all we know. The others were checked all the same.
    assert list(report.errors) == ["crm"]
    assert kinds(report) == {("lists", "mismatch"): 1}
    assert (await world.post(crm_id)).fields["published"] is True
    assert (await world.crm_deal(crm_id))["dd_status"] == "passed"
    (run,) = await world.rows(reconcile_runs)
    assert "crm" in run.error


async def test_a_scan_that_stops_halfway_reports_nothing_as_missing(world: World) -> None:
    world.wordpress.largest_page = 1
    for number in range(3):
        await world.new_deal(street=f"{number} Elm St")
    await world.settle()
    runner = world.runner()
    adapter = runner.adapters[System.WORDPRESS]
    read = adapter.list_page

    async def fail_on_the_second_page(page: str | None) -> Any:
        if page is not None:
            world.wordpress.failures.append(403)
        return await read(page)

    adapter.list_page = fail_on_the_second_page  # type: ignore[method-assign]
    report = await runner.reconciler.run()

    assert list(report.errors) == ["wordpress"]
    assert (report.findings, report.records_read[System.WORDPRESS]) == ([], 1)


async def test_an_answer_that_makes_no_sense_only_affects_its_own_system(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lose_webhooks()
    await world.wordpress.edit((await world.post(crm_id)).post_id, public_description="Sunny")
    routes = world.http._mounts
    crm = next(pattern for pattern in routes if pattern.pattern == "http://crm")
    working = routes[crm]
    routes[crm] = MockTransport(lambda _: Response(200, text="<html>Maintenance</html>"))

    report = await reconcile(world)
    routes[crm] = working
    await world.settle()

    assert "JSONDecodeError" in report.errors[System.CRM]
    assert (await world.list_item(crm_id))["PublicDescription"] == "Sunny"


async def test_an_account_that_looks_empty_withdraws_nothing(world: World) -> None:
    crm_ids = [
        await world.new_deal(street=f"{number} Elm St", dealstage="listed") for number in range(6)
    ]
    await world.settle()
    for crm_id in crm_ids:
        await world.crm.delete(f"{DEALS}/{crm_id}")
    await world.crm.post("/_chaos/reset")  # without their webhooks
    async with world.database.begin() as db:
        await db.execute(jobs.update().values(state="done"))

    report = await reconcile(world)
    await world.settle()

    assert report.held_back == {"crm": 6}
    assert {found.repair for found in report.findings} == {None}
    assert all(post.fields["published"] for post in world.wordpress.posts.values())
    assert "too many to believe" in as_markdown(report)

    report = await reconcile(world, accept_missing=True)
    await world.settle()
    assert report.held_back == {}
    assert not any(post.fields["published"] for post in world.wordpress.posts.values())


# --- While other things happen


async def test_no_fresh_edit_is_reverted_while_reconciling(world: World) -> None:
    """Chaos scenario 18: people keep editing, and half of their webhooks get lost."""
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


async def test_work_in_progress_is_not_called_drift(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    runner = world.runner()
    await world.edit_crm(crm_id, amount="500000")
    new_id = await world.new_deal(street="13 Elm St")
    while len(await world.rows(jobs, source="crm", state="queued")) < 2:
        await asyncio.sleep(0.01)

    assert (await reconcile(world, dry_run=True)).findings == []  # the webhook is in the queue
    while await runner.processor.run_next("w"):
        pass
    assert len(await world.rows(outbox, state="pending")) == 5
    assert (await reconcile(world, dry_run=True)).findings == []  # the writes are on their way

    await world.settle()
    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    assert (await world.list_item(new_id))["Street"] == "13 Elm St"


async def test_an_owners_lost_edit_is_found_although_our_write_is_on_its_way(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.edit_crm(crm_id, amount="500000")
    runner = world.runner()
    while not await world.rows(outbox, target="wordpress", state="pending"):
        await runner.processor.run_next("w")
    await world.lose_webhooks()
    await world.wordpress.edit((await world.post(crm_id)).post_id, public_description="Sunny")

    report = await reconcile(world)
    await world.settle()

    (finding,) = report.findings
    assert list(finding.fields) == ["public_description"]
    assert (await world.list_item(crm_id))["PublicDescription"] == "Sunny"
    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    assert await world.conflicts() == []


async def test_a_record_being_worked_on_is_looked_at_again(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.edit_crm(crm_id, amount="500000")
    while await claim_job(world.database, "busy", lease_seconds=0.3) is None:
        await asyncio.sleep(0.01)
    # The job has read the old price, say, and the webhook for this edit is lost.
    await world.lose_webhooks()
    await world.edit_crm(crm_id, amount="600000")

    report = await reconcile(world)
    await asyncio.sleep(0.3)
    await world.settle()

    assert (report.findings, report.rechecked) == ([], 1)
    assert (await world.post(crm_id)).fields["asking_price"] == 60_000_000


async def test_a_webhook_handled_between_our_read_and_our_verdict_is_not_drift(
    world: World,
) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    runner = world.runner()
    adapter = runner.adapters[System.CRM]
    read = adapter.list_page

    async def read_then_sync_an_edit(page: str | None) -> Any:
        before_the_edit = await read(page)
        await world.edit_crm(crm_id, amount="500000")
        await world.settle()
        # Another edit, after the job read the deal. Only a second look can find it.
        await world.lose_webhooks()
        await world.edit_crm(crm_id, amount="600000")
        return before_the_edit

    adapter.list_page = read_then_sync_an_edit  # type: ignore[method-assign]
    report = await runner.reconciler.run()
    await world.settle()

    assert (report.findings, report.rechecked) == ([], 1)
    assert (await world.post(crm_id)).fields["asking_price"] == 60_000_000


async def test_a_record_our_write_recreates_during_the_scan_is_not_missing(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lose_webhooks()
    await world.lists.delete(f"{ITEMS}/{(await world.list_item(crm_id))['id']}")
    runner = world.runner()
    adapter = runner.adapters[System.LISTS]
    read = adapter.list_page

    async def read_then_recreate(page: str | None) -> Any:
        without_it = await read(page)
        await world.lose_webhooks(rate=0)
        await world.edit_crm(crm_id, amount="500000")  # its write creates the item again
        await world.settle()
        return without_it

    adapter.list_page = read_then_recreate  # type: ignore[method-assign]
    report = await runner.reconciler.run()

    assert [found for found in report.findings if found.system == "lists"] == []
    assert report.rechecked == 1


async def test_an_edit_right_after_our_write_is_looked_at_again(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.edit_crm(crm_id, amount="500000")
    runner = world.runner()
    while not await world.rows(outbox, target="wordpress", state="pending"):
        await runner.processor.run_next("w")
    adapter = runner.adapters[System.WORDPRESS]
    read = adapter.list_page

    async def deliver_edit_then_read(page: str | None) -> Any:
        while await runner.dispatcher.run_next("w"):
            pass
        await world.lose_webhooks()
        await world.wordpress.edit((await world.post(crm_id)).post_id, asking_price=1)
        return await read(page)

    adapter.list_page = deliver_edit_then_read  # type: ignore[method-assign]
    await runner.reconciler.run()
    await world.settle()

    assert (await world.post(crm_id)).fields["asking_price"] == 50_000_000
    assert len(await world.conflicts()) == 1


async def test_only_one_runs_at_a_time(world: World) -> None:
    await world.crm.post("/_chaos", json={"slow_rate": 1, "slow_seconds": 0.5})
    first = asyncio.create_task(reconcile(world))
    await asyncio.sleep(0.2)

    with pytest.raises(AlreadyRunningError):
        await reconcile(world)

    await first
    await world.crm.delete("/_chaos")
    for _ in range(50):
        await reconcile(world)  # a finished one never blocks the next, not even for a moment


async def test_a_run_that_was_killed_does_not_block_the_next(world: World) -> None:
    await world.crm.post("/_chaos", json={"slow_rate": 1, "slow_seconds": 30})
    killed = asyncio.create_task(reconcile(world))
    while not await world.rows(reconcile_runs):
        await asyncio.sleep(0.01)
    killed.cancel()
    await asyncio.gather(killed, return_exceptions=True)
    await world.crm.delete("/_chaos")

    await reconcile(world)

    first, second = await world.rows(reconcile_runs)
    assert (first.error, second.error) == ("interrupted", None)
    assert first.finished_at is not None


async def test_the_report_leads_to_the_repairs(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.lose_webhooks()
    await world.edit_crm(crm_id, amount="500000")

    report = await reconcile(world)
    await world.settle()

    stored = await load_report(world.database)
    assert stored == report
    assert await load_report(world.database, report.run_id + 1) is None
    repairs = await world.rows(audit_log, correlation_id=report.correlation_id)
    assert [(row.action, row.system) for row in repairs[:1]] == [("deal_changed", "crm")]
    assert {row.system for row in repairs if row.action == "write"} == {"lists", "wordpress"}
    assert "asking_price: 50000000, but 45000000 in Concord" in as_markdown(report)


async def test_the_rate_limit_also_applies_to_reconciliation(world: World) -> None:
    for number in range(3):
        await world.new_deal(street=f"{number} Elm St")
    await world.settle()
    world.wordpress.largest_page = 1
    limits = Limits(rate=5, burst=2)
    started = asyncio.get_running_loop().time()

    report = await world.runner(limits).reconciler.run()

    assert report.errors == {}
    assert asyncio.get_running_loop().time() - started >= 0.35  # four pages: two, then 5 per second
    assert report.findings == []


# --- Copies that lag behind


async def stale_job(world: World, runner: Any, source: str) -> Any:
    """Work until a job for `source` has failed once, and return it."""
    async with asyncio.timeout(10):
        while True:
            await runner.processor.run_next("w")
            failed = [job for job in await world.rows(jobs, source=source) if job.attempts]
            if failed:
                return failed[0]


async def test_a_repair_that_reads_an_older_copy_waits_for_the_newer_one(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await world.crm.post("/_chaos", json={"drop_webhooks_rate": 1, "stale_read_rate": 1})
    await world.edit_crm(crm_id, amount="500000")

    report = await reconcile(world)  # the list of deals is up to date, the copy we read isn't
    job = await stale_job(world, world.runner(), "crm")

    assert [found.external_id for found in report.findings] == [crm_id]
    assert "but version" in job.attempt_log[-1]["error"]
    await world.crm.delete("/_chaos")
    await world.settle()
    assert (await world.list_item(crm_id))["AskingPrice"] == 500_000


async def test_a_change_feed_entry_that_reads_an_older_copy_waits_for_the_newer_one(
    world: World,
) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    await asyncio.sleep(1)  # versions in the list have whole seconds
    item = await world.list_item(crm_id)
    await world.lists.post("/_chaos", json={"stale_read_rate": 1})
    await world.edit_list(item["id"], DdStatus="Passed")

    job = await stale_job(world, world.runner(), "lists")

    assert "but version" in job.attempt_log[-1]["error"]
    await world.lists.delete("/_chaos")
    await world.settle()
    assert (await world.crm_deal(crm_id))["dd_status"] == "passed"
