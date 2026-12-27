"""The services started by `make up`, used from outside like a person would."""

import os
import subprocess

import httpx
import pytest
from dotenv import dotenv_values
from sqlalchemy import create_engine, func, select

from concord.db.schema import JobState, audit_log, jobs
from concord.settings import DatabaseSettings
from simulators.crm_sim.app import DEALS
from simulators.lists_sim.app import ITEMS
from tests.stack import Stack, wait_until
from tests.wp_cli import COMPOSE, wp

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("port_variable", "default_port", "service"),
    [("CRM_SIM_PORT", "8081", "crm-sim"), ("LISTS_SIM_PORT", "8082", "lists-sim")],
)
def test_simulator_answers(port_variable: str, default_port: str, service: str) -> None:
    port = os.environ.get(port_variable, default_port)

    response = httpx.get(f"http://127.0.0.1:{port}/healthz")

    assert response.status_code == 200
    assert response.json()["service"] == service


@pytest.mark.parametrize(
    ("port_variable", "default_port", "token_variable", "path"),
    [
        ("CRM_SIM_PORT", "8081", "CRM_API_TOKEN", "/crm/v3/objects/deals"),
        ("LISTS_SIM_PORT", "8082", "LISTS_API_TOKEN", ITEMS),
    ],
)
def test_simulator_accepts_only_the_configured_token(
    port_variable: str, default_port: str, token_variable: str, path: str
) -> None:
    url = f"http://127.0.0.1:{os.environ.get(port_variable, default_port)}{path}"
    token = dotenv_values(".env")[token_variable]

    assert httpx.get(url).status_code == 401
    assert httpx.get(url, headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_a_deal_is_public_while_it_is_for_sale(stack: Stack) -> None:
    crm_id, street = stack.new_listing()
    wait_until(lambda: stack.is_public(street) and stack.list_item(street))
    assert "$450,000" in stack.page(street).text

    stack.edit_deal(crm_id, amount="425000")
    wait_until(lambda: "$425,000" in stack.page(street).text)

    stack.edit_deal(crm_id, dealstage="sold")
    wait_until(lambda: stack.page(street).status_code == 404)


def test_a_description_written_in_wordpress_reaches_the_list(stack: Stack) -> None:
    _, street = stack.new_listing()
    wait_until(lambda: stack.is_public(street) and stack.list_item(street))

    wp("post", "update", stack.post_id(street), "--post_content=Sunny &amp; quiet")

    wait_until(lambda: (stack.list_item(street) or {}).get("PublicDescription") == "Sunny & quiet")


def test_a_price_changed_in_wordpress_is_corrected(stack: Stack) -> None:
    _, street = stack.new_listing()
    wait_until(lambda: stack.is_public(street) and stack.list_item(street))

    wp("post", "meta", "update", stack.post_id(street), "_concord_asking_price", "100")
    assert "$450,000" not in stack.page(street).text

    wait_until(lambda: "$450,000" in stack.page(street).text)
    deal_id = (stack.list_item(street) or {})["ConcordDealId"]
    conflicts = select(audit_log.c.details).filter_by(deal_id=deal_id, action="conflict")
    engine = create_engine(DatabaseSettings().database_url)
    with engine.connect() as database:
        (details,) = database.scalars(conflicts).all()
    engine.dispose()
    assert list(details["fields"]) == ["asking_price"]


def test_a_status_set_in_the_list_reaches_the_crm(stack: Stack) -> None:
    """The worker subscribed to the list by itself."""
    crm_id, street = stack.new_listing()
    wait_until(lambda: stack.is_public(street) and stack.list_item(street))

    edit = {"edits": [{"id": stack.item_id(street), "fields": {"DdStatus": "Passed"}}]}
    stack.lists.post("/_chaos/human-edits", json=edit).raise_for_status()

    def dd_status() -> str:
        deal = stack.crm.get(f"{DEALS}/{crm_id}", params={"properties": "dd_status"}).json()
        return str(deal["properties"]["dd_status"])

    wait_until(lambda: dd_status() == "passed")


def nothing_in_flight(stack: Stack) -> bool:
    """No webhook waits in the CRM, and no job waits in Concord.

    Creating a deal sends several webhooks, and the listing is public after the first. A job still
    queued then would fetch the deal after a later edit and sync it, as fetch-then-apply should.
    """
    if stack.crm.get("/_chaos").json()["webhooks"]["pending"]:
        return False
    waiting = select(func.count()).select_from(jobs)
    waiting = waiting.where(jobs.c.state.in_([JobState.QUEUED, JobState.RUNNING]))
    engine = create_engine(DatabaseSettings().database_url)
    with engine.connect() as database:
        count = database.scalar(waiting)
    engine.dispose()
    return count == 0


def test_reconciling_repairs_a_change_that_nobody_reported(stack: Stack) -> None:
    crm_id, street = stack.new_listing()
    wait_until(lambda: stack.is_public(street) and stack.list_item(street))
    wait_until(lambda: nothing_in_flight(stack))  # so only reconciliation can repair the edit
    stack.crm.post("/_chaos", json={"drop_webhooks_rate": 1}).raise_for_status()
    stack.edit_deal(crm_id, amount="425000")
    stack.crm.delete("/_chaos").raise_for_status()

    command = [*COMPOSE, "exec", "-T", "worker", "concord", "reconcile"]
    done = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)  # noqa: S603

    assert done.returncode == 0, done.stderr
    found = [line for line in done.stdout.splitlines() if f"| crm | {crm_id} |" in line]
    assert len(found) == 1, done.stdout
    assert "42500000, but 45000000 in Concord" in found[0]
    wait_until(lambda: "$425,000" in stack.page(street).text)
    wait_until(lambda: (stack.list_item(street) or {}).get("AskingPrice") == 425_000)


def test_the_duplicates_chaos_scenario_writes_once_per_deal(stack: Stack) -> None:
    for _ in range(3):
        stack.new_listing()
    result = subprocess.run(  # noqa: S603 - a fixed command
        [*COMPOSE, "exec", "-T", "worker", "concord", "chaos", "duplicates"],
        capture_output=True,
        text=True,
        check=True,
        timeout=180,
    )
    lines = {line.split(":")[0].strip(): line for line in result.stdout.splitlines()}

    dropped = int(lines["copies the inbox dropped"].split(":")[1])
    assert dropped >= 4 * 3  # 3 deals' edits, 4 extra copies of each webhook
    assert "DLQ entries opened: 0" in result.stdout
    # The fault is off afterwards.
    crm = httpx.get(f"http://127.0.0.1:{os.environ.get('CRM_SIM_PORT', '8081')}/_chaos")
    assert crm.json()["faults"]["duplicate_webhooks"] == 1


def test_wordpress_reaches_its_database() -> None:
    port = os.environ.get("WORDPRESS_PORT", "8080")

    response = httpx.get(f"http://127.0.0.1:{port}/wp-admin/install.php")

    # WordPress answers 500 here when MySQL is unreachable.
    assert response.status_code == 200
    assert "WordPress" in response.text
