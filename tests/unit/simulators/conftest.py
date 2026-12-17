import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi import FastAPI, Request, Response
from httpx import ASGITransport, AsyncClient

from simulators.crm_sim.app import CrmSettings
from simulators.crm_sim.app import create_app as create_crm
from simulators.lists_sim.app import ListsSettings
from simulators.lists_sim.app import create_app as create_lists

WEBHOOK_URL = "http://receiver/webhooks"


@dataclass
class Delivery:
    headers: dict[str, str]
    body: bytes

    @property
    def json(self) -> Any:
        return json.loads(self.body)


@dataclass
class Receiver:
    """Stands in for Concord's webhook endpoint."""

    deliveries: list[Delivery] = field(default_factory=list)
    # One status per request, then 200 for the rest.
    statuses: list[int] = field(default_factory=list)
    answer_handshake: Callable[[str], Response] = field(
        default=lambda token: Response(token, media_type="text/plain")
    )

    def app(self) -> FastAPI:
        app = FastAPI()

        @app.post("/webhooks")
        async def receive(request: Request) -> Response:
            if token := request.query_params.get("validationToken"):
                return self.answer_handshake(token)
            self.deliveries.append(Delivery(dict(request.headers), await request.body()))
            return Response(status_code=self.statuses.pop(0) if self.statuses else 200)

        return app


@dataclass
class Simulator:
    api: AsyncClient
    receiver: Receiver

    async def faults(self, **faults: Any) -> None:
        response = await self.api.post("/_chaos", json=faults)
        assert response.status_code == 200, response.text

    async def webhooks(self) -> list[Any]:
        """Wait until every webhook is delivered or given up on, then return the bodies."""
        async with asyncio.timeout(10):
            while (await self.status())["pending"]:  # noqa: ASYNC110  # only visible over HTTP
                await asyncio.sleep(0.01)
        return [delivery.json for delivery in self.receiver.deliveries]

    async def status(self) -> dict[str, int]:
        webhooks: dict[str, int] = (await self.api.get("/_chaos")).json()["webhooks"]
        return webhooks


@pytest.fixture
def receiver() -> Receiver:
    return Receiver()


async def _run(app: FastAPI, receiver: Receiver) -> AsyncIterator[Simulator]:
    headers = {"Authorization": "Bearer token"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://sim", headers=headers
    ) as api:
        yield Simulator(api, receiver)
        await api.post("/_chaos/reset")


def _http(receiver: Receiver) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=receiver.app()))


@pytest.fixture
async def crm(receiver: Receiver) -> AsyncIterator[Simulator]:
    settings = CrmSettings.model_validate(
        {
            "crm_api_token": "token",
            "crm_webhook_secret": "secret",
            "crm_webhook_url": WEBHOOK_URL,
            "crm_rate_limit": 1000,
            "crm_retry_base_seconds": 0.001,
        }
    )
    async for simulator in _run(create_crm(settings, _http(receiver)), receiver):
        yield simulator


@pytest.fixture
async def lists(receiver: Receiver) -> AsyncIterator[Simulator]:
    settings = ListsSettings.model_validate(
        {"lists_api_token": "token", "lists_retry_base_seconds": 0.001}
    )
    async for simulator in _run(create_lists(settings, _http(receiver)), receiver):
        yield simulator
