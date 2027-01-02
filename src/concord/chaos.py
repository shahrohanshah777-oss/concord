"""`concord chaos <scenario>`: switch on one fault in the running stack, edit a few deals, report.

For demos and for looking at the dashboard while something goes wrong. The tests that prove each
scenario are in tests/chaos/; this drives the same faults through the simulators' /_chaos API and
Toxiproxy, then reads what happened from Postgres. Every scenario turns its fault off at the end,
also when it is interrupted.
"""

import asyncio
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.db.schema import (
    DlqState,
    JobState,
    OutboxState,
    dlq,
    jobs,
    outbox,
    target_health,
)
from concord.models import System

Say = Callable[[str], None]

# HubSpot's path for deals, which the CRM simulator copies.
DEALS = "/crm/v3/objects/deals"


@dataclass(frozen=True)
class Stack:
    engine: AsyncEngine
    crm: httpx.AsyncClient
    lists: httpx.AsyncClient
    toxiproxy: httpx.AsyncClient
    ingress: httpx.AsyncClient
    say: Say


@dataclass(frozen=True)
class Scenario:
    help: str
    run: Callable[[Stack, float], Awaitable[None]]


async def crm_ids(stack: Stack, count: int) -> list[str]:
    """Some deals in the CRM, listed ones first, by their id there."""
    response = await stack.crm.get(DEALS, params={"limit": 100, "properties": "dealstage"})
    response.raise_for_status()
    found = response.json()["results"]
    if not found:
        raise ChaosError("The CRM has no deals: run `make seed` first.")
    found.sort(key=lambda deal: (deal["properties"].get("dealstage") != "listed", deal["id"]))
    return [deal["id"] for deal in found[:count]]


async def edit_prices(stack: Stack, ids: list[str]) -> None:
    """A person changes each deal's asking price in the CRM."""
    edits = [
        {"id": crm_id, "properties": {"amount": str(random.randrange(300, 900) * 1000)}}  # noqa: S311
        for crm_id in ids
    ]
    response = await stack.crm.post("/_chaos/human-edits", json={"edits": edits})
    response.raise_for_status()
    deals = "1 deal" if len(ids) == 1 else f"{len(ids)} deals"
    stack.say(f"  edited the asking price of {deals} in the CRM")


async def quiet(stack: Stack, within: float = 120) -> bool:
    """Wait until no job or write is waiting, three checks in a row."""
    deadline, calm = time.monotonic() + within, 0
    while time.monotonic() < deadline:
        waiting = await _waiting(stack.engine)
        calm = calm + 1 if waiting == 0 else 0
        if calm >= 3:
            return True
        await asyncio.sleep(1)
    stack.say(f"  still {await _waiting(stack.engine)} jobs and writes waiting after {within:.0f}s")
    return False


async def counts(stack: Stack, since: datetime) -> dict[str, Any]:
    async with stack.engine.connect() as db:
        delivered = dict(
            (
                await db.execute(
                    select(outbox.c.target, func.count())
                    .where(outbox.c.state == OutboxState.DELIVERED, outbox.c.delivered_at >= since)
                    .group_by(outbox.c.target)
                )
            ).all()
        )
        opened = await db.scalar(
            select(func.count()).select_from(dlq).where(dlq.c.created_at >= since)
        )
        still_open = await db.scalar(
            select(func.count()).select_from(dlq).where(dlq.c.state == DlqState.OPEN)
        )
        jobs_done = await db.scalar(
            select(func.count()).select_from(jobs).where(jobs.c.created_at >= since)
        )
    return {
        "jobs": jobs_done,
        "delivered": delivered,
        "dlq_opened": opened,
        "dlq_open": still_open,
    }


def report(stack: Stack, numbers: dict[str, Any]) -> None:
    delivered = ", ".join(f"{t} {n}" for t, n in sorted(numbers["delivered"].items())) or "none"
    stack.say(f"  jobs: {numbers['jobs']}   writes delivered: {delivered}")
    stack.say(
        f"  DLQ entries opened: {numbers['dlq_opened']}   open now: {numbers['dlq_open']}"
        "   (`concord dlq list`)"
    )


# --- The scenarios


async def duplicates(stack: Stack, _: float) -> None:
    since = datetime.now(UTC)
    ids = await crm_ids(stack, 3)
    dropped = await _duplicates_dropped(stack)
    async with _faults(stack.crm, {"duplicate_webhooks": 5}):
        stack.say("The CRM now sends every webhook 5 times.")
        await edit_prices(stack, ids)
        await quiet(stack)
    stack.say(f"  copies the inbox dropped: {await _duplicates_dropped(stack) - dropped:.0f}")
    report(stack, await counts(stack, since))
    stack.say("  Expected: one write per deal to Lists and to WordPress, whatever the copies.")


async def lost_webhooks(stack: Stack, _: float) -> None:
    ids = await crm_ids(stack, 3)
    async with _faults(stack.crm, {"drop_webhooks_rate": 1}):
        stack.say("The CRM now sends no webhooks at all.")
        await edit_prices(stack, ids)
        await asyncio.sleep(3)
    stack.say("  Nothing reached Concord, so Lists and WordPress still show the old prices.")
    stack.say("  `make reconcile dry=1` lists the drift; `make reconcile` repairs it.")


async def lists_throttle(stack: Stack, seconds: float) -> None:
    since = datetime.now(UTC)
    ids = await crm_ids(stack, 3)
    async with _faults(stack.lists, {"throttle_seconds": seconds}):
        stack.say(f"Microsoft Lists now answers 429 to everything for {seconds:.0f}s.")
        await edit_prices(stack, ids)
        await _watch(stack, seconds, System.LISTS)
    await quiet(stack)
    report(stack, await counts(stack, since))
    stack.say("  Expected: the writes wait out Retry-After and arrive; nothing in the DLQ.")


async def lists_flaky(stack: Stack, seconds: float) -> None:
    since = datetime.now(UTC)
    ids = await crm_ids(stack, 6)
    async with _faults(stack.lists, {"error_rate": 0.6, "error_status": 503}):
        stack.say(f"Microsoft Lists now fails 60% of requests with 503, for {seconds:.0f}s.")
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            await edit_prices(stack, random.sample(ids, 2))
            await _watch(stack, min(10, max(end - time.monotonic(), 0)), System.LISTS)
    stack.say("Microsoft Lists works again.")
    await edit_prices(stack, ids[:1])  # one write that goes through, now that it works
    await quiet(stack)
    report(stack, await counts(stack, since))
    stack.say("  Writes that failed on every attempt are in the DLQ. Ask why: `concord ask`.")


async def wordpress_outage(stack: Stack, seconds: float) -> None:
    since = datetime.now(UTC)
    ids = await crm_ids(stack, 3)
    async with _proxy_off(stack.toxiproxy, "wordpress"):
        stack.say(f"WordPress is now cut off from Concord, for {seconds:.0f}s.")
        await edit_prices(stack, ids)
        await _watch(stack, seconds, System.WORDPRESS)
    stack.say("WordPress is reachable again.")
    await quiet(stack)
    report(stack, await counts(stack, since))
    stack.say("  Expected: the breaker opened, the writes waited, and the backlog drained.")


async def clear(stack: Stack, _: float) -> None:
    for client in (stack.crm, stack.lists):
        (await client.delete("/_chaos")).raise_for_status()
    response = await stack.toxiproxy.post("/proxies/wordpress", json={"enabled": True})
    response.raise_for_status()
    stack.say("Every fault is off.")


SCENARIOS = {
    "duplicates": Scenario("the CRM sends each webhook 5 times", duplicates),
    "lost-webhooks": Scenario(
        "the CRM sends no webhooks; reconciliation repairs it", lost_webhooks
    ),
    "lists-throttle": Scenario("Microsoft Lists answers 429 with Retry-After", lists_throttle),
    "lists-flaky": Scenario("Microsoft Lists fails 60% of requests for a while", lists_flaky),
    "wordpress-outage": Scenario("the network to WordPress is cut", wordpress_outage),
    "clear": Scenario("turn every fault off", clear),
}


class ChaosError(Exception):
    pass


async def run(
    name: str,
    seconds: float,
    engine: AsyncEngine,
    urls: dict[str, str],
    crm_token: str,
    say: Say,
) -> None:
    scenario = SCENARIOS[name]
    async with (
        httpx.AsyncClient(
            base_url=urls["crm"], timeout=10, headers={"Authorization": f"Bearer {crm_token}"}
        ) as crm,
        httpx.AsyncClient(base_url=urls["lists"], timeout=10) as lists,
        httpx.AsyncClient(base_url=urls["toxiproxy"], timeout=10) as toxiproxy,
        httpx.AsyncClient(base_url=urls["ingress"], timeout=10) as ingress,
    ):
        await scenario.run(Stack(engine, crm, lists, toxiproxy, ingress, say), seconds)


# --- Helpers


@asynccontextmanager
async def _faults(client: httpx.AsyncClient, faults: dict[str, Any]) -> AsyncIterator[None]:
    (await client.post("/_chaos", json=faults)).raise_for_status()
    try:
        yield
    finally:
        await asyncio.shield(client.delete("/_chaos"))


@asynccontextmanager
async def _proxy_off(client: httpx.AsyncClient, proxy: str) -> AsyncIterator[None]:
    (await client.post(f"/proxies/{proxy}", json={"enabled": False})).raise_for_status()
    try:
        yield
    finally:
        await asyncio.shield(client.post(f"/proxies/{proxy}", json={"enabled": True}))


async def _watch(stack: Stack, seconds: float, system: System) -> None:
    """Every 10 seconds, say what is waiting and how the target's breaker stands."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        await asyncio.sleep(min(10, left))
        breaker = await _read(
            stack.engine,
            select(target_health.c.breaker).where(target_health.c.system == system),
        )
        state = breaker.scalar() or "closed"
        stack.say(f"  {await _waiting(stack.engine)} waiting, {system} breaker {state}")


async def _duplicates_dropped(stack: Stack) -> float:
    """The ingress's count of webhooks it recognised as copies, from the CRM."""
    response = await stack.ingress.get("/metrics")
    response.raise_for_status()
    for family in text_string_to_metric_families(response.text):
        if family.name == "concord_webhook_events":
            return sum(
                sample.value
                for sample in family.samples
                if sample.name.endswith("_total")
                and sample.labels == {"source": "crm", "outcome": "duplicate"}
            )
    return 0.0


async def _waiting(engine: AsyncEngine) -> int:
    async with engine.connect() as db:
        waiting_jobs = await db.scalar(
            select(func.count())
            .select_from(jobs)
            .where(jobs.c.state.in_((JobState.QUEUED, JobState.RUNNING)))
        )
        waiting_writes = await db.scalar(
            select(func.count())
            .select_from(outbox)
            .where(outbox.c.state.in_((OutboxState.PENDING, OutboxState.SENDING)))
        )
    return (waiting_jobs or 0) + (waiting_writes or 0)


async def _read(engine: AsyncEngine, query: Any) -> Any:
    async with engine.connect() as db:
        return await db.execute(query)
