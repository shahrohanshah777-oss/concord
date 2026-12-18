"""The services started by `make up`, used from outside like a person would."""

import os
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx
import pytest
from dotenv import dotenv_values
from sqlalchemy import create_engine, select

from concord.db.schema import audit_log
from concord.settings import DatabaseSettings
from simulators.crm_sim.app import DEALS
from simulators.lists_sim.app import ITEMS
from tests.world import DEAL
from tests.wp_cli import COMPOSE, posts_for, wp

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


@dataclass
class Stack:
    """The running containers, as their users see them."""

    crm: httpx.Client
    lists: httpx.Client
    website: httpx.Client

    def new_listing(self) -> tuple[str, str]:
        """Create a listed deal in the CRM. Returns its id there and its street, which is unique."""
        street = f"{uuid4().hex} Elm St"
        listed = DEAL | {"street": street, "dealstage": "listed"}
        created = self.crm.post(DEALS, json={"properties": listed})
        assert created.status_code == 201, created.text
        return created.json()["id"], street

    def edit_deal(self, crm_id: str, **properties: str) -> None:
        edited = self.crm.patch(f"{DEALS}/{crm_id}", json={"properties": properties})
        assert edited.status_code == 200, edited.text

    def _item(self, street: str) -> dict[str, Any] | None:
        query = {"$filter": f"fields/Street eq '{street}'", "expand": "fields"}
        items = self.lists.get(ITEMS, params=query).json()["value"]
        assert len(items) <= 1
        return items[0] if items else None

    def list_item(self, street: str) -> dict[str, Any] | None:
        item = self._item(street)
        return item["fields"] if item else None

    def item_id(self, street: str) -> str:
        item = self._item(street)
        assert item is not None
        return str(item["id"])

    def page(self, street: str) -> httpx.Response:
        """What a visitor gets. WordPress makes the address from the title: street and city."""
        return self.website.get(f"/properties/{street.lower().replace(' ', '-')}-austin/")

    def is_public(self, street: str) -> bool:
        return self.page(street).status_code == 200

    def post_id(self, street: str) -> str:
        item = self.list_item(street)
        assert item is not None
        (post_id,) = posts_for(item["ConcordDealId"])
        return post_id


@pytest.fixture
def stack() -> Iterator[Stack]:
    def client(port_variable: str, default: str, token: str = "") -> httpx.Client:
        return httpx.Client(
            # WordPress redirects every host name except the one it was installed with.
            base_url=f"http://localhost:{os.environ.get(port_variable, default)}",
            headers={"Authorization": f"Bearer {dotenv_values('.env')[token]}"} if token else {},
        )

    with (
        client("CRM_SIM_PORT", "8081", "CRM_API_TOKEN") as crm,
        client("LISTS_SIM_PORT", "8082", "LISTS_API_TOKEN") as lists,
        client("WORDPRESS_PORT", "8080") as website,
    ):
        yield Stack(crm, lists, website)


def wait_until(condition: Callable[[], object], seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it took too long"
        time.sleep(0.2)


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


def test_reconciling_repairs_a_change_that_nobody_reported(stack: Stack) -> None:
    crm_id, street = stack.new_listing()
    wait_until(lambda: stack.is_public(street) and stack.list_item(street))
    stack.crm.post("/_chaos", json={"drop_webhooks_rate": 1}).raise_for_status()
    stack.edit_deal(crm_id, amount="425000")
    stack.crm.delete("/_chaos").raise_for_status()

    command = [*COMPOSE, "exec", "-T", "worker", "concord", "reconcile"]
    done = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)  # noqa: S603

    assert done.returncode == 0, done.stderr
    (found,) = [line for line in done.stdout.splitlines() if f"| crm | {crm_id} |" in line]
    assert "42500000, but 45000000 in Concord" in found
    wait_until(lambda: "$425,000" in stack.page(street).text)
    wait_until(lambda: (stack.list_item(street) or {}).get("AskingPrice") == 425_000)


def test_wordpress_reaches_its_database() -> None:
    port = os.environ.get("WORDPRESS_PORT", "8080")

    response = httpx.get(f"http://127.0.0.1:{port}/wp-admin/install.php")

    # WordPress answers 500 here when MySQL is unreachable.
    assert response.status_code == 200
    assert "WordPress" in response.text
