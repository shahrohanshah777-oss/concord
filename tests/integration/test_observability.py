"""The metrics an operator watches say what is happening: lag, waiting work, the DLQ, breakers."""

import asyncio

import pytest
from prometheus_client import REGISTRY

from concord import gauges
from tests.world import World, unreachable

pytestmark = pytest.mark.integration


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


async def test_a_delivered_write_records_how_long_the_webhook_took_to_reach_it(
    world: World,
) -> None:
    before = sample("concord_sync_lag_seconds_count", target="wordpress")
    total_before = sample("concord_sync_lag_seconds_sum", target="wordpress")

    await world.new_deal()
    await world.settle()

    assert sample("concord_sync_lag_seconds_count", target="wordpress") > before
    assert sample("concord_sync_lag_seconds_sum", target="wordpress") > total_before
    assert sample("concord_write_responses_total", target="wordpress", status="ok") >= 1


async def test_a_refused_write_is_counted_by_its_status_and_shows_in_the_dlq_gauge(
    world: World,
) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    refused = sample("concord_write_responses_total", target="wordpress", status="422")
    world.wordpress.failures.extend([422])

    await world.edit_crm(crm_id, amount="500000")
    await world.settle()
    await gauges.refresh(world.database)

    assert sample("concord_write_responses_total", target="wordpress", status="422") == refused + 1
    assert sample("concord_dlq_open", system="wordpress") == 1


async def test_writes_waiting_for_a_target_that_is_down_show_their_age_and_the_breaker(
    world: World,
) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    working = world.http._mounts
    key = next(pattern for pattern in working if "wordpress" in pattern.pattern)
    transport = working[key]
    working[key] = unreachable()

    async with world.running():
        await world.edit_crm(crm_id, amount="500000")
        await asyncio.sleep(3)
        await gauges.refresh(world.database)

        assert sample("concord_outbox_writes", target="wordpress", state="pending") == 1
        assert sample("concord_outbox_oldest_pending_seconds", target="wordpress") > 1
        assert sample("concord_breaker_state", system="wordpress") in (1, 2)
        assert sample("concord_write_responses_total", target="wordpress", status="none") >= 1

        working[key] = transport
        await world.quiet()

    await gauges.refresh(world.database)
    # Emptied queues read 0, not their last size.
    assert sample("concord_outbox_writes", target="wordpress", state="pending") == 0
    assert sample("concord_outbox_oldest_pending_seconds", target="wordpress") == 0
    assert sample("concord_breaker_state", system="wordpress") == 0
    assert sample("concord_dlq_open", system="wordpress") == 0
