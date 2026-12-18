"""The headline test: random histories end with every system holding what the oracle says.

Hypothesis makes up histories of people creating, editing and deleting deals in all three systems,
including edits to fields their system doesn't own. Each history runs against Concord with faults
switched on everywhere at once: webhooks duplicated, reordered, delayed and lost; API calls failing,
losing their responses or meeting stale eTags. Then the test waits until nothing is left to do,
reconciles once, and compares every system with tests/property/oracle.py.

The profile sets how many histories: `HYPOTHESIS_PROFILE=nightly make test-property` runs the long
one. Each run writes its totals to reports/convergence-<profile>.json.
"""

import asyncio
import json
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, note, settings
from hypothesis import given as hypothesis_given
from hypothesis import strategies as st
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import create_async_engine

from simulators.crm_sim.app import DEALS
from tests.property.oracle import CRM, LISTS, WORDPRESS, Oracle, divergences
from tests.world import DEAL, World, create_world, wipe

pytestmark = [pytest.mark.integration, pytest.mark.property]

PROFILE = os.environ.get("HYPOTHESIS_PROFILE", "pr")
settings.register_profile("pr", max_examples=15)
settings.register_profile("nightly", max_examples=300)
settings.load_profile(PROFILE)
EXAMPLES = settings.get_profile(PROFILE).max_examples


# --- Histories


@dataclass(frozen=True)
class Create:
    """A person creates a deal in the CRM."""


@dataclass(frozen=True)
class Edit:
    """A person changes one field of a deal's record in one system."""

    system: str
    deal: int  # which of the deals created so far, wrapping around
    name: str  # in the system's own terms
    value: Any


@dataclass(frozen=True)
class Delete:
    system: str
    deal: int


@dataclass(frozen=True)
class Pause:
    seconds: float


@dataclass(frozen=True)
class CatchUp:
    """People wait until Concord has done everything it can, as they would after lunch."""


type Step = Create | Edit | Delete | Pause | CatchUp


@dataclass(frozen=True)
class Faults:
    seed: int
    duplicates: int
    drop_rate: float
    delay_seconds: float
    reorder_seconds: float
    error_rate: float
    lose_response_rate: float
    conflict_rate: float  # Lists only: somebody saved the item just before our write
    stale_read_rate: float


@dataclass(frozen=True)
class History:
    faults: Faults
    workers: int  # how many run while people edit; 0 means only once they are done
    steps: tuple[Step, ...]


deals = st.integers(0, 9)
texts = st.sampled_from(["", "Sunny corner lot", "New roof", "Seller is motivated", "Café ✓"])
days = st.dates(date(2027, 1, 1), date(2027, 12, 31)).map(date.isoformat)
photos = st.lists(
    st.sampled_from(["https://img.example/1.jpg", "https://img.example/2.jpg"]), max_size=2
)
lists_dd = st.sampled_from(["NotStarted", "InProgress", "Passed", "Failed"])
lists_stage = st.sampled_from(
    ["Lead", "UnderReview", "Listed", "UnderContract", "Sold", "Withdrawn"]
)

# Each system's fields and the values a person might type, owned or not.
FIELDS: dict[str, dict[str, st.SearchStrategy[Any]]] = {
    CRM: {
        "amount": st.integers(1, 2000).map(lambda n: str(n * 1000)),
        "dealstage": st.sampled_from(
            ["lead", "under_review", "listed", "under_contract", "sold", "withdrawn"]
        ),
        "owner_email": st.sampled_from(["owner@example.com", "ana@example.com", "raj@example.com"]),
        "dd_status": st.sampled_from(["not_started", "in_progress", "passed", "failed"]),
    },
    LISTS: {
        "DdStatus": lists_dd,
        "InspectionDate": st.none() | days,
        "InternalNotes": texts,
        "AskingPrice": st.integers(1, 2000).map(lambda n: n * 1000),
        "Stage": lists_stage,
        "PublicDescription": texts,
        "PhotoUrls": photos.map("\n".join),
    },
    WORDPRESS: {
        "public_description": texts,
        "photo_urls": photos,
        "asking_price": st.integers(1, 2000).map(lambda n: n * 100_000),
        "stage": lists_stage,
    },
}


def edits(system: str) -> st.SearchStrategy[Edit]:
    return st.sampled_from(sorted(FIELDS[system])).flatmap(
        lambda name: st.builds(Edit, st.just(system), deals, st.just(name), FIELDS[system][name])
    )


steps: st.SearchStrategy[Step] = st.one_of(
    st.just(Create()),
    st.just(Create()),
    edits(CRM),
    edits(CRM),
    edits(LISTS),
    edits(LISTS),
    edits(WORDPRESS),
    edits(WORDPRESS),
    st.builds(Delete, st.sampled_from([CRM, LISTS, WORDPRESS]), deals),
    st.builds(Pause, st.sampled_from([0.01, 0.05, 0.2])),
    st.just(CatchUp()),
)
faults = st.builds(
    Faults,
    seed=st.integers(0, 2**16),
    duplicates=st.integers(1, 3),
    drop_rate=st.sampled_from([0, 0.25, 0.5, 1]),
    delay_seconds=st.sampled_from([0, 0.1, 0.3]),
    reorder_seconds=st.sampled_from([0, 0.1]),
    error_rate=st.sampled_from([0, 0.1, 0.2]),
    lose_response_rate=st.sampled_from([0, 0.1, 0.2]),
    conflict_rate=st.sampled_from([0, 0.2]),
    stale_read_rate=st.sampled_from([0, 0.2]),
)
histories = st.builds(
    History,
    faults,
    st.integers(0, 2),
    st.lists(steps, min_size=5, max_size=40).map(lambda found: (Create(), *found)),
)


# --- Playing a history


@dataclass
class Totals:
    histories: int = 0
    steps: int = 0  # what people did, not counting pauses and edits to records that were gone


async def play(history: History, world: World) -> tuple[Oracle, list[str], int]:
    """Do what people did in the history, under its faults.

    Returns the oracle, the CRM ids of the deals in the order they were created, and how many
    steps were carried out.
    """
    oracle, crm_ids, deleted_in_crm, done = Oracle(), list[str](), set[int](), 0
    await switch_on(history.faults, world)
    async with AsyncExitStack() as running:
        for _ in range(history.workers):
            await running.enter_async_context(world.running())
        for step in history.steps:
            if isinstance(step, Pause):
                await asyncio.sleep(step.seconds)
                continue
            if isinstance(step, CatchUp):
                if history.workers:
                    await world.quiet(120)
                else:
                    async with world.running():
                        await world.quiet(120)
                continue
            if isinstance(step, Create):
                street = f"{len(crm_ids)} Oak St"
                created = await world.crm.post(
                    "/_chaos/human-creates", json={"properties": DEAL | {"street": street}}
                )
                assert created.status_code == 201, created.text
                crm_ids.append(created.json()["id"])
                oracle.created(street)
                done += 1
                continue
            deal = step.deal % len(crm_ids)
            street = oracle.deals[deal].street
            if step.system == CRM:
                if deal in deleted_in_crm:
                    continue
                change: dict[str, Any] = {"id": crm_ids[deal]}
                if isinstance(step, Edit):
                    change["properties"] = {step.name: step.value}
                else:
                    change["delete"] = True
                    deleted_in_crm.add(deal)
                response = await world.crm.post("/_chaos/human-edits", json={"edits": [change]})
                assert response.status_code == 200, response.text
            elif step.system == LISTS:
                found = [item for item in await read_items(world) if item.get("Street") == street]
                if not found:
                    continue  # Concord hasn't created it yet, or somebody deleted it
                change = {"id": found[0]["id"]}
                change |= (
                    {"fields": {step.name: step.value}}
                    if isinstance(step, Edit)
                    else {"delete": True}
                )
                response = await world.lists.post("/_chaos/human-edits", json={"edits": [change]})
                assert response.status_code == 200, response.text
            else:
                posts = [
                    post
                    for post in world.wordpress.posts.values()
                    if post.fields["address"]["street"] == street
                ]
                if not posts:
                    continue
                if isinstance(step, Edit):
                    await world.wordpress.edit(posts[0].post_id, **{step.name: step.value})
                else:
                    await world.wordpress.delete(posts[0].post_id)
            if isinstance(step, Edit):
                oracle.edited(deal, step.system, step.name, step.value)
            else:
                oracle.deleted(deal, step.system)
            done += 1
        if history.workers:
            await world.quiet(120)
    return oracle, crm_ids, done


async def switch_on(faults: Faults, world: World) -> None:
    common = {
        "seed": faults.seed,
        "duplicate_webhooks": faults.duplicates,
        "drop_webhooks_rate": faults.drop_rate,
        "delay_webhooks_seconds": faults.delay_seconds,
        "reorder_window_seconds": faults.reorder_seconds,
        "error_rate": faults.error_rate,
        "error_status": 503,
        "lose_response_rate": faults.lose_response_rate,
        "stale_read_rate": faults.stale_read_rate,
    }
    for simulator, extra in (
        (world.crm, {"reuse_event_id_rate": 0.1}),
        # Not in the list: its versions have whole seconds, as in Graph, so no version check can
        # tell an older copy from the newest within one second. ADR 0011 explains.
        (world.lists, {"conflict_rate": faults.conflict_rate, "stale_read_rate": 0}),
    ):
        response = await simulator.post("/_chaos", json=common | extra)
        assert response.status_code == 200, response.text
    world.wordpress.lose_webhooks(faults.drop_rate, faults.seed)
    world.wordpress.fail_randomly(faults.error_rate, faults.lose_response_rate, faults.seed)


async def read_items(world: World) -> list[dict[str, Any]]:
    """Like a person reloading the page: an injected failure is no reason to give up."""
    for _ in range(50):
        try:
            return await world.list_items()
        except (KeyError, ValueError):
            await asyncio.sleep(0.01)
    raise AssertionError("the list never answered")


async def what_systems_hold(
    world: World, oracle: Oracle, crm_ids: list[str]
) -> tuple[dict[str, dict[str, Any] | None], list[dict[str, Any]], list[dict[str, Any]]]:
    names = "amount,dealstage,owner_email,dd_status,concord_deal_id"
    crm: dict[str, dict[str, Any] | None] = {}
    for truth, crm_id in zip(oracle.deals, crm_ids, strict=True):
        response = await world.crm.get(f"{DEALS}/{crm_id}", params={"properties": names})
        assert response.status_code in (200, 404), response.text
        crm[truth.street] = response.json()["properties"] if response.status_code == 200 else None
    posts = [post.fields | {"deal_id": post.deal_id} for post in world.wordpress.posts.values()]
    return crm, await world.list_items(), posts


async def check(history: History, database_url: Any, totals: Totals) -> None:
    database = create_async_engine(database_url, pool_size=20, max_overflow=20)
    try:
        await wipe(database)
        async with create_world(database) as world:
            oracle, crm_ids, done = await play(history, world)
            async with world.running():
                await world.quiet(120)
            # Once, as every night: it finds what the lost webhooks didn't report.
            await world.runner().reconciler.run()
            async with world.running():
                await world.quiet(120)

            for simulator in (world.crm, world.lists):
                await simulator.delete("/_chaos")
            world.wordpress.fail_randomly(0, 0)
            problems = divergences(oracle, *await what_systems_hold(world, oracle, crm_ids))
            note(f"oracle: {oracle}")
            assert problems == [], "\n".join(problems)
            dead = [(entry.error, entry.target) for entry in await world.open_dlq()]
            assert dead == [], "only permanent errors belong in the DLQ, and none were injected"
            again = await world.runner().reconciler.run()
            assert (again.findings, again.rechecked) == ([], 0), "drift right after repairs"
        totals.histories += 1
        totals.steps += done
    finally:
        await wipe(database)
        await database.dispose()


def test_every_history_converges(engine: Engine) -> None:
    totals = Totals()

    @settings(
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
        print_blob=True,
    )
    @hypothesis_given(histories)
    def converges(history: History) -> None:
        asyncio.run(check(history, engine.url, totals))

    converges()
    report = Path("reports") / f"convergence-{PROFILE}.json"
    report.parent.mkdir(exist_ok=True)
    report.write_text(
        json.dumps(
            {
                "profile": PROFILE,
                "histories": totals.histories,
                "steps": totals.steps,
                "divergences": 0,
            },
            indent=2,
        )
        + "\n"
    )
