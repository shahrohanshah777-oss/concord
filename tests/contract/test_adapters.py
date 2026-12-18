"""What every adapter must do, whatever system is behind it.

These run against the simulators, the WordPress stand-in and the real WordPress of the stack. Real
accounts, if there ever are any, have to pass the same tests.
"""

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from dotenv import dotenv_values
from pydantic import SecretStr

from concord.adapters.base import Adapter, PermanentError, RecordGoneError, RetryableError
from concord.models import Fields, PropertyDeal, System
from concord.ownership import fields_owned_by
from concord.worker.planner import as_json, fields_for
from simulators.crm_sim.app import DEALS
from simulators.lists_sim.app import ITEMS
from tests.world import World
from tests.wp_cli import posts_for, wp

pytestmark = pytest.mark.integration

REAL_WORDPRESS = "real wordpress"
WRONG_CREDENTIALS: dict[str, Any] = dict.fromkeys(
    ("crm_api_token", "lists_api_token", "wordpress_shared_secret"), SecretStr("wrong")
)
DEAL = PropertyDeal.model_validate(
    {
        "deal_id": UUID("7d0f6a52-4f43-4be5-9f0c-0c8c1b0f2c11"),
        "address": {"street": "1 O'Hare Ave", "city": "São Paulo", "state": "TX", "zip": "01234"},
        "asking_price": 45_000_099,
        "stage": "Listed",
        "owner_email": "owner@example.com",
        "dd_status": "InProgress",
        "inspection_date": "2027-03-01",
        "internal_notes": "First line\nsecond line",
        "public_description": "Sunny & <quiet>",
        "photo_urls": ["https://example.com/1.jpg", "https://example.com/2.jpg"],
    }
)


def changed(**more: Any) -> PropertyDeal:
    changes: Fields = {
        "asking_price": None,
        "stage": "Lead",
        "dd_status": "Passed",
        "photo_urls": [],
    }
    return PropertyDeal.model_validate(DEAL.model_dump() | changes | more)


@dataclass
class Target:
    system: System
    adapter: Adapter
    locked_out: Adapter  # the same one with wrong credentials
    deal_id: UUID  # a new one for each test, because the real WordPress keeps its posts
    existing_id: str | None  # the CRM's record exists before Concord hears of the deal
    count: Callable[[], Awaitable[int]]
    delete: Callable[[str], Awaitable[None]]

    async def write(self, deal: PropertyDeal, external_id: str | None, key: str = "") -> str:
        values = as_json(deal)
        owned = {name: values[name] for name in fields_owned_by(self.system)}
        fields = fields_for(deal, self.system)
        return await self.adapter.write(
            self.deal_id, external_id, fields, owned, key or uuid4().hex
        )

    async def read(self, external_id: str) -> Fields:
        snapshot = await self.adapter.fetch(external_id)
        assert snapshot is not None
        assert (snapshot.external_id, snapshot.deal_id) == (external_id, self.deal_id)
        return snapshot.fields


@pytest.fixture(params=[*System, REAL_WORDPRESS])
async def target(request: pytest.FixtureRequest, world: World) -> AsyncIterator[Target]:
    deal_id = uuid4()
    if request.param != REAL_WORDPRESS:
        yield await simulated(world, request.param, deal_id)
        return
    yield real_wordpress(world, deal_id)
    for post_id in posts_for(deal_id):
        wp("post", "delete", post_id, "--force")


def real_wordpress(world: World, deal_id: UUID) -> Target:
    url = f"http://127.0.0.1:{os.environ.get('WORDPRESS_PORT', '8080')}"
    secret = SecretStr(dotenv_values(".env")["WORDPRESS_SHARED_SECRET"] or "")
    right = world.runner(wordpress_api_url=url, wordpress_shared_secret=secret)
    wrong = world.runner(wordpress_api_url=url, **WRONG_CREDENTIALS)

    async def count_posts() -> int:
        return len(posts_for(deal_id))

    async def delete_post(external_id: str) -> None:
        wp("post", "delete", external_id, "--force")

    return Target(
        System.WORDPRESS,
        right.adapters[System.WORDPRESS],
        wrong.adapters[System.WORDPRESS],
        deal_id,
        None,
        count_posts,
        delete_post,
    )


async def simulated(world: World, system: System, deal_id: UUID) -> Target:
    adapter = world.runner().adapters[system]
    locked_out = world.runner(**WRONG_CREDENTIALS).adapters[system]
    if system is System.CRM:
        crm_id = await world.new_deal()

        async def count_deals() -> int:
            return len((await world.crm.get(DEALS)).json()["results"])

        async def delete_deal(external_id: str) -> None:
            await world.crm.delete(f"{DEALS}/{external_id}")

        return Target(system, adapter, locked_out, deal_id, crm_id, count_deals, delete_deal)
    if system is System.LISTS:

        async def count_items() -> int:
            return len(await world.list_items())

        async def delete_item(external_id: str) -> None:
            await world.lists.delete(f"{ITEMS}/{external_id}")

        return Target(system, adapter, locked_out, deal_id, None, count_items, delete_item)

    async def count_posts() -> int:
        return len(world.wordpress.posts)

    async def delete_post(external_id: str) -> None:
        await world.wordpress.delete(int(external_id))

    return Target(system, adapter, locked_out, deal_id, None, count_posts, delete_post)


async def test_what_is_written_reads_back_the_same(target: Target) -> None:
    external_id = await target.write(DEAL, target.existing_id)

    found = await target.read(external_id)

    for name, value in fields_for(DEAL, target.system).items():
        assert found[name] == value, name


async def test_clearing_a_value_reads_back_as_cleared(target: Target) -> None:
    external_id = await target.write(DEAL, target.existing_id)
    await target.write(changed(), external_id)

    found = await target.read(external_id)

    for name, value in fields_for(changed(), target.system).items():
        assert found[name] == value, name


async def test_a_new_record_gets_the_fields_its_system_owns(target: Target) -> None:
    if target.system is System.CRM:
        pytest.skip("Concord never creates a deal in the CRM")
    external_id = await target.write(DEAL, None)

    found = await target.read(external_id)

    values = as_json(DEAL)
    assert {name: found[name] for name in fields_owned_by(target.system)} == {
        name: values[name] for name in fields_owned_by(target.system)
    }


async def test_an_update_leaves_the_fields_its_system_owns_alone(target: Target) -> None:
    external_id = await target.write(DEAL, target.existing_id)
    before = await target.read(external_id)

    everything_else = {"internal_notes": "?", "public_description": "?", "inspection_date": None}
    await target.write(changed(**everything_else), external_id)

    after = await target.read(external_id)
    for name in fields_owned_by(target.system):
        assert after[name] == before[name], name


async def test_repeating_a_write_changes_nothing(target: Target) -> None:
    key = uuid4().hex
    first = await target.write(DEAL, target.existing_id, key)

    # The response was lost, so we still don't know the id of what we created.
    second = await target.write(DEAL, target.existing_id, key)

    assert second == first
    assert await target.count() == 1


async def test_versions_never_go_back(target: Target) -> None:
    external_id = await target.write(DEAL, target.existing_id)
    before = await target.adapter.fetch(external_id)
    await target.write(changed(), external_id)
    after = await target.adapter.fetch(external_id)

    assert before is not None
    assert after is not None
    assert after.version >= before.version


async def test_a_deleted_record_reads_as_missing(target: Target) -> None:
    external_id = await target.write(DEAL, target.existing_id)
    await target.delete(external_id)

    assert await target.adapter.fetch(external_id) is None
    if target.system is System.CRM:
        with pytest.raises(RecordGoneError):
            await target.write(DEAL, external_id)
    else:
        assert await target.write(DEAL, external_id) != external_id


async def test_listing_finds_the_same_record_as_reading_it(target: Target) -> None:
    external_id = await target.write(DEAL, target.existing_id)

    found, next_page = [], None
    while True:
        page = await target.adapter.list_page(next_page)
        found += [one for one in page.snapshots if one.external_id == external_id]
        if (next_page := page.next_page) is None:
            break

    assert found == [await target.adapter.fetch(external_id)]


async def test_a_deleted_record_is_not_listed(target: Target) -> None:
    external_id = await target.write(DEAL, target.existing_id)
    await target.delete(external_id)

    next_page = None
    while True:
        page = await target.adapter.list_page(next_page)
        assert external_id not in {one.external_id for one in page.snapshots}
        if (next_page := page.next_page) is None:
            break


async def test_wrong_credentials_are_a_permanent_error(target: Target) -> None:
    with pytest.raises(PermanentError):
        await target.locked_out.fetch("1")
    with pytest.raises(PermanentError):
        await target.locked_out.list_page(None)


@pytest.mark.parametrize("target", [REAL_WORDPRESS], indirect=True)
async def test_wordpress_creates_one_post_however_many_requests_arrive_at_once(
    target: Target,
) -> None:
    external_ids = await asyncio.gather(*(target.write(DEAL, None) for _ in range(5)))

    assert len(set(external_ids)) == 1
    assert await target.count() == 1


async def test_a_switched_off_plugin_is_an_outage_and_not_a_deleted_post(world: World) -> None:
    adapter = world.runner().adapters[System.WORDPRESS]

    for call in (adapter.fetch("1"), adapter.write(uuid4(), None, {}, {}, "key")):
        world.wordpress.failures.append(404)  # without the error code that only the plugin uses
        with pytest.raises(RetryableError) as caught:
            await call
        assert not caught.value.counts
