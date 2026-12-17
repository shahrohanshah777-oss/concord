"""Smoke test: the services started by `make up` answer on their published ports."""

import os

import httpx
import pytest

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


def test_wordpress_reaches_its_database() -> None:
    port = os.environ.get("WORDPRESS_PORT", "8080")

    response = httpx.get(f"http://127.0.0.1:{port}/wp-admin/install.php")

    # WordPress answers 500 here when MySQL is unreachable.
    assert response.status_code == 200
    assert "WordPress" in response.text
