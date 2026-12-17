"""Smoke test: the services started by `make up` answer on their published ports."""

import os
import time
from uuid import uuid4

import httpx
import pytest
from dotenv import dotenv_values

from simulators.lists_sim.app import ITEMS
from tests.world import DEAL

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


def test_a_deal_in_the_crm_container_reaches_the_lists_container() -> None:
    crm = f"http://127.0.0.1:{os.environ.get('CRM_SIM_PORT', '8081')}/crm/v3/objects/deals"
    lists = f"http://127.0.0.1:{os.environ.get('LISTS_SIM_PORT', '8082')}{ITEMS}"
    tokens = dotenv_values(".env")
    street = f"{uuid4().hex} Elm St"
    created = httpx.post(
        crm,
        json={"properties": DEAL | {"street": street}},
        headers={"Authorization": f"Bearer {tokens['CRM_API_TOKEN']}"},
    )
    assert created.status_code == 201

    query = {"$filter": f"fields/Street eq '{street}'"}
    headers = {"Authorization": f"Bearer {tokens['LISTS_API_TOKEN']}"}
    deadline = time.monotonic() + 20
    found: list[object] = []
    while not found and time.monotonic() < deadline:
        found = httpx.get(lists, params=query, headers=headers).json()["value"]
        time.sleep(0.2)

    assert len(found) == 1


def test_wordpress_reaches_its_database() -> None:
    port = os.environ.get("WORDPRESS_PORT", "8080")

    response = httpx.get(f"http://127.0.0.1:{port}/wp-admin/install.php")

    # WordPress answers 500 here when MySQL is unreachable.
    assert response.status_code == 200
    assert "WordPress" in response.text
