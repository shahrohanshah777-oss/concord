import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from simulators.crm_sim.app import app as crm_app
from simulators.lists_sim.app import app as lists_app


@pytest.mark.parametrize(("app", "service"), [(crm_app, "crm-sim"), (lists_app, "lists-sim")])
async def test_healthz_names_the_service(app: FastAPI, service: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://sim") as client:
        response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": service}
