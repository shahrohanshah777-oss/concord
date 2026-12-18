"""Chaos scenarios 6, 7 and 8, against the running containers.

Here processes really die and the network really breaks: `docker compose kill`, a Postgres restart,
and a Toxiproxy between the worker and WordPress. The partition lasts 5 minutes with CHAOS_FULL=1,
as in the nightly workflow, and 30 seconds otherwise.
"""

import os
import re
import subprocess
import time
from collections.abc import Iterator
from functools import partial
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, create_engine, func, select

from concord.db.schema import dlq, outbox
from concord.settings import DatabaseSettings
from tests.stack import Stack, wait_until
from tests.wp_cli import COMPOSE, posts_for

pytestmark = [pytest.mark.integration, pytest.mark.chaos]

FULL = os.environ.get("CHAOS_FULL") == "1"
LEASE_SECONDS = 60  # the stack's default: how long a claim on dead work lasts


def compose(*arguments: str) -> str:
    command = [*COMPOSE, *arguments]
    done = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False)  # noqa: S603
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.fixture
def database() -> Iterator[Engine]:
    """The stack's own database, as an operator would look at it."""
    engine = create_engine(DatabaseSettings().database_url, pool_pre_ping=True)
    yield engine
    engine.dispose()


def listed(stack: Stack, count: int) -> list[tuple[str, str]]:
    """New listed deals, once they are public and in the list."""
    deals = [stack.new_listing() for _ in range(count)]
    for _, street in deals:
        wait_until(partial(arrived, stack, street))
    return deals


def arrived(stack: Stack, street: str) -> bool:
    return stack.is_public(street) and stack.list_item(street) is not None


def everywhere(stack: Stack, street: str, price: int, stage: str = "Listed") -> bool:
    item = stack.list_item(street) or {}
    shown = f"${price:,}" in stack.page(street).text
    return (item.get("AskingPrice"), item.get("Stage")) == (price, stage) and shown


def priced_in_list(stack: Stack, street: str, price: int) -> bool:
    return (stack.list_item(street) or {}).get("AskingPrice") == price


def restarts(service: str) -> int:
    container = compose("ps", "-q", service).strip()
    found = subprocess.run(  # noqa: S603
        ["docker", "inspect", "--format", "{{.RestartCount}}", container],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    )
    return int(found.stdout)


def deal_ids(stack: Stack, deals: list[tuple[str, str]]) -> list[str]:
    return [(stack.list_item(street) or {})["ConcordDealId"] for _, street in deals]


def open_dead_letters(database: Engine, *deal_ids: str) -> int:
    """For these deals only, so that one test's leftovers can't fail the next."""
    query = select(func.count()).select_from(dlq).where(dlq.c.state == "open")
    with database.connect() as db:
        return db.scalar(query.where(dlq.c.deal_id.in_(deal_ids))) or 0


@pytest.mark.parametrize("target", ["lists", "wordpress"])
def test_06_a_worker_killed_while_writing_loses_and_duplicates_nothing(
    stack: Stack, database: Engine, toxiproxy: httpx.Client, target: str
) -> None:
    ((crm_id, street),) = listed(stack, 1)
    deal_id = (stack.list_item(street) or {})["ConcordDealId"]
    if target == "lists":  # slow the list down, so the worker is waiting for it when it dies
        stack.lists.post("/_chaos", json={"slow_rate": 1, "slow_seconds": 3}).raise_for_status()
    else:  # WordPress saves the write, but its answer is held back: the case for idempotency keys
        slow = {
            "name": "slow",
            "type": "latency",
            "stream": "downstream",
            "attributes": {"latency": 5000},
        }
        toxiproxy.post("/proxies/wordpress/toxics", json=slow).raise_for_status()
    stack.edit_deal(crm_id, amount="425000")
    writing = select(outbox).where(
        outbox.c.deal_id == deal_id, outbox.c.target == target, outbox.c.state == "sending"
    )
    killed: list[Any] = []

    def being_written() -> bool:
        with database.connect() as db:
            killed[:] = db.execute(writing).all()
        return bool(killed)

    try:
        wait_until(being_written)
        if target == "wordpress":
            wait_until(lambda: "$425,000" in stack.page(street).text)
        compose("kill", "--signal", "SIGKILL", "worker")
    finally:
        if target == "lists":
            stack.lists.delete("/_chaos").raise_for_status()
        else:
            toxiproxy.delete("/proxies/wordpress/toxics/slow").raise_for_status()
    # As an orchestrator would. It is a new process, with its own seed for hashing strings.
    compose("up", "--detach", "--wait", "worker")

    (write,) = killed
    again = select(outbox).where(outbox.c.id == write.id)

    def delivered() -> bool:
        with database.connect() as db:
            return bool(db.execute(again).one().state == "delivered")

    wait_until(delivered, seconds=LEASE_SECONDS + 60)
    with database.connect() as db:
        finished = db.execute(again).one()
    assert finished.delivered_at >= write.claimed_until  # nobody took it while the claim lasted
    wait_until(lambda: everywhere(stack, street, 425_000))
    assert stack.list_item(street)  # one item: list_item asserts there aren't two
    assert len(posts_for(deal_id)) == 1
    assert open_dead_letters(database, deal_id) == 0


def test_07_postgres_restarting_mid_run_loses_nothing(stack: Stack, database: Engine) -> None:
    deals = listed(stack, 3)
    before = {service: restarts(service) for service in ("ingress", "worker")}

    for crm_id, _ in deals:
        stack.edit_deal(crm_id, amount="425000")
    compose("restart", "postgres")  # while those changes are being worked on
    for crm_id, _ in deals:  # and these while it starts again
        stack.edit_deal(crm_id, dealstage="under_contract")

    for _, street in deals:
        wait_until(partial(everywhere, stack, street, 425_000, "UnderContract"), seconds=120)
    # They lived through it rather than being restarted by Docker.
    assert {service: restarts(service) for service in before} == before
    assert open_dead_letters(database, *deal_ids(stack, deals)) == 0


@pytest.fixture
def toxiproxy() -> Iterator[httpx.Client]:
    port = os.environ.get("TOXIPROXY_PORT", "8474")
    with httpx.Client(base_url=f"http://127.0.0.1:{port}") as client:
        yield client
        client.post("/reset")  # whatever happens, WordPress is reachable for the next test


def breaker_changes() -> dict[str, float]:
    """The worker's count of breaker changes for WordPress, by the state changed to."""
    read = "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9000/metrics').read().decode())"
    metrics = compose("exec", "-T", "worker", "python", "-c", read)
    pattern = r'concord_breaker_changes_total\{state="(\w+)",target="wordpress"\} ([\d.e+]+)'
    return {state: float(count) for state, count in re.findall(pattern, metrics)}


def test_08_wordpress_unreachable_for_minutes_opens_and_closes_the_breaker(
    stack: Stack, database: Engine, toxiproxy: httpx.Client
) -> None:
    seconds = 300 if FULL else 30
    deals = listed(stack, 3)
    before = breaker_changes()

    # Nothing gets through either way, and nothing is refused: requests hang until they time out.
    for stream in ("upstream", "downstream"):
        partition = {
            "name": stream,
            "type": "timeout",
            "stream": stream,
            "attributes": {"timeout": 0},
        }
        toxiproxy.post("/proxies/wordpress/toxics", json=partition).raise_for_status()
    cut_at = time.monotonic()
    for crm_id, _ in deals:
        stack.edit_deal(crm_id, amount="425000")
    for _, street in deals:  # the list isn't held up meanwhile
        wait_until(partial(priced_in_list, stack, street, 425_000))
    time.sleep(max(0.0, seconds - (time.monotonic() - cut_at)))
    during = breaker_changes()
    assert not any("$425,000" in stack.page(street).text for _, street in deals)
    for stream in ("upstream", "downstream"):
        toxiproxy.delete(f"/proxies/wordpress/toxics/{stream}").raise_for_status()

    # The breaker waits longer after each failed probe, up to 5 minutes.
    for _, street in deals:
        wait_until(partial(everywhere, stack, street, 425_000), seconds=360)
    after = breaker_changes()
    assert during.get("open", 0) > before.get("open", 0)
    assert after.get("closed", 0) > during.get("closed", 0)
    assert open_dead_letters(database, *deal_ids(stack, deals)) == 0
