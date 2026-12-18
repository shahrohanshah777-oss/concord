"""The services started by `make up`, used from outside like a person would."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx

from simulators.crm_sim.app import DEALS
from simulators.lists_sim.app import ITEMS
from tests.world import DEAL
from tests.wp_cli import posts_for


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


def wait_until(condition: Callable[[], object], seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it took too long"
        time.sleep(0.2)
