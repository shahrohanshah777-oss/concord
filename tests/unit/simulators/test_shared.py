"""Faults, limits and auth work the same in both simulators, so one is enough to test them."""

import asyncio
import time

import pytest

from simulators.shared.rate_limit import RollingLimit
from tests.unit.simulators.conftest import Simulator
from tests.unit.simulators.test_crm import DEALS, create


def event_order(batches: list[list[dict[str, int]]]) -> list[int]:
    return [event["objectId"] for batch in batches for event in batch]


async def test_requests_without_the_token_are_refused(crm: Simulator) -> None:
    response = await crm.api.get(DEALS, headers={"Authorization": "Bearer wrong"})

    assert response.status_code == 401


async def test_duplicates_are_exact_copies(crm: Simulator) -> None:
    await crm.faults(duplicate_webhooks=5)
    await create(crm)

    events = [event for batch in await crm.webhooks() for event in batch]

    assert len(events) == 5
    assert all(event == events[0] for event in events)


async def test_dropped_webhooks_are_counted_and_never_sent(crm: Simulator) -> None:
    await crm.faults(drop_webhooks_rate=0.5, seed=1)
    for _ in range(40):
        await create(crm)

    sent = event_order(await crm.webhooks())

    dropped = (await crm.status())["dropped"]
    assert 0 < dropped < 40
    assert len(sent) + dropped == 40


async def test_reordering_changes_the_order_and_loses_nothing(crm: Simulator) -> None:
    await crm.faults(reorder_window_seconds=0.1)
    created = [int(await create(crm)) for _ in range(20)]

    received = event_order(await crm.webhooks())

    assert received != created
    assert sorted(received) == created


async def test_newest_first_reverses_each_window(crm: Simulator) -> None:
    await crm.faults(reorder_window_seconds=0.1, newest_first=True)
    created = [int(await create(crm)) for _ in range(5)]

    received = event_order(await crm.webhooks())

    assert received == created[::-1]


async def test_delayed_webhooks_arrive_later(crm: Simulator) -> None:
    await crm.faults(delay_webhooks_seconds=0.3, seed=1)
    started = time.monotonic()
    for _ in range(10):
        await create(crm)

    assert len(event_order(await crm.webhooks())) == 10
    assert time.monotonic() - started > 0.1


async def test_the_same_seed_gives_the_same_failures(crm: Simulator) -> None:
    async def statuses() -> list[int]:
        await crm.faults(error_rate=0.5, error_status=503, seed=7)
        return [(await crm.api.get(DEALS)).status_code for _ in range(20)]

    first = await statuses()

    assert set(first) == {200, 503}
    assert await statuses() == first


async def test_an_injected_error_happens_before_the_write(crm: Simulator) -> None:
    await crm.faults(error_rate=1)
    values = {"dealname": "x", "dealstage": "lead"}
    assert (await crm.api.post(DEALS, json={"properties": values})).status_code == 500

    await crm.api.delete("/_chaos")
    assert (await crm.api.get(DEALS)).json()["results"] == []


async def test_a_lost_response_happens_after_the_write(crm: Simulator) -> None:
    await crm.faults(lose_response_rate=1)
    values = {"dealname": "x", "dealstage": "lead"}
    assert (await crm.api.post(DEALS, json={"properties": values})).status_code == 504

    assert len((await crm.api.get(DEALS)).json()["results"]) == 1


async def test_slow_responses_take_their_time(crm: Simulator) -> None:
    await crm.faults(slow_rate=1, slow_seconds=0.1)
    started = time.monotonic()

    assert (await crm.api.get(DEALS)).status_code == 200
    assert time.monotonic() - started >= 0.1


async def test_throttling_ends_by_itself(crm: Simulator) -> None:
    await crm.faults(throttle_seconds=0.1)
    assert (await crm.api.get(DEALS)).status_code == 429

    await asyncio.sleep(0.12)
    assert (await crm.api.get(DEALS)).status_code == 200


async def test_the_request_log_shows_what_reached_the_api(crm: Simulator) -> None:
    await create(crm)
    await crm.faults(throttle_seconds=60)
    await crm.api.get(DEALS)

    log = (await crm.api.get("/_chaos/requests")).json()

    assert [(entry["method"], entry["status"]) for entry in log] == [("POST", 201), ("GET", 429)]


async def test_unknown_faults_are_refused(crm: Simulator) -> None:
    assert (await crm.api.post("/_chaos", json={"drop_rate": 1})).status_code == 400


def test_the_rolling_limit_says_exactly_how_long_to_wait() -> None:
    limit = RollingLimit(units=3, seconds=0.2)
    assert limit.take(2) == 0

    wait = limit.take(2)

    assert 0 < wait <= 0.2
    time.sleep(wait)
    assert limit.take(2) == 0


def test_a_refused_request_does_not_use_up_the_limit() -> None:
    limit = RollingLimit(units=1, seconds=60)
    limit.take()
    assert limit.take() > 0
    assert limit.remaining() == 0


def test_a_request_that_can_never_fit_is_an_error() -> None:
    with pytest.raises(ValueError, match="never fit"):
        RollingLimit(units=1, seconds=1).take(2)
