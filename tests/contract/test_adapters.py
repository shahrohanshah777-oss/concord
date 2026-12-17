"""What every adapter must do, whatever system is behind it.

These run against the simulators and the WordPress stand-in. The real plugin, and real accounts if
there ever are any, have to pass the same tests.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from concord.adapters.base import Adapter, PermanentError, RecordGoneError
from concord.models import Fields, PropertyDeal, System
from concord.ownership import fields_owned_by
from concord.worker.planner import as_json, fields_for
from simulators.crm_sim.app import DEALS
from simulators.lists_sim.app import ITEMS
from tests.world import World

pytestmark = pytest.mark.integration

DEAL_ID = UUID("7d0f6a52-4f43-4be5-9f0c-0c8c1b0f2c11")
DEAL = PropertyDeal.model_validate(
    {
        "deal_id": DEAL_ID,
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
    existing_id: str | None  # the CRM's record exists before Concord hears of the deal
    count: Callable[[], Awaitable[int]]
    delete: Callable[[str], Awaitable[Any]]

    async def write(self, deal: PropertyDeal, external_id: str | None, key: str = "") -> str:
        values = as_json(deal)
        owned = {name: values[name] for name in fields_owned_by(self.system)}
        fields = fields_for(deal, self.system)
        return await self.adapter.write(
            deal.deal_id, external_id, fields, owned, key or uuid4().hex
        )

    async def read(self, external_id: str) -> Fields:
        snapshot = await self.adapter.fetch(external_id)
        assert snapshot is not None
        assert (snapshot.external_id, snapshot.deal_id) == (external_id, DEAL_ID)
        return snapshot.fields


@pytest.fixture(params=list(System))
async def target(request: pytest.FixtureRequest, world: World) -> Target:
    system: System = request.param
    adapter = world.runner().adapters[system]
    if system is System.CRM:
        crm_id = await world.new_deal()

        async def count_deals() -> int:
            return len((await world.crm.get(DEALS)).json()["results"])

        return Target(
            system, adapter, crm_id, count_deals, lambda id_: world.crm.delete(f"{DEALS}/{id_}")
        )
    if system is System.LISTS:

        async def count_items() -> int:
            return len(await world.list_items())

        return Target(
            system, adapter, None, count_items, lambda id_: world.lists.delete(f"{ITEMS}/{id_}")
        )

    async def count_posts() -> int:
        return len(world.wordpress.posts)

    return Target(system, adapter, None, count_posts, lambda id_: world.wordpress.delete(int(id_)))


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
    first = await target.write(DEAL, target.existing_id, key="the-same-key")

    # The response was lost, so we still don't know the id of what we created.
    second = await target.write(DEAL, target.existing_id, key="the-same-key")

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


async def test_wrong_credentials_are_a_permanent_error(world: World, target: Target) -> None:
    names = ("crm_api_token", "lists_api_token", "wordpress_shared_secret")
    wrong: dict[str, Any] = dict.fromkeys(names, SecretStr("wrong"))
    runner = world.runner(**wrong)

    with pytest.raises(PermanentError):
        await runner.adapters[target.system].fetch("1")
