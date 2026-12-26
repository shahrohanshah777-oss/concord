"""Concord and the three systems around it, in one process, with a real database.

Everything is the real code except WordPress. Requests go straight into the other apps, so tests run
fast and can't collide with the stack's own containers.
"""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import Table, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.adapters.gateway import Limits
from concord.db.schema import audit_log, dlq, jobs, mappings, metadata, outbox
from concord.ingress.app import create_app
from concord.models import System
from concord.settings import IngressSettings, WorkerSettings
from concord.worker.runner import Runner
from simulators.crm_sim.app import DEALS, CrmSettings
from simulators.crm_sim.app import create_app as create_crm
from simulators.lists_sim.app import ITEMS, LIST, SUBSCRIPTIONS, ListsSettings
from simulators.lists_sim.app import create_app as create_lists
from tests.wordpress_stand_in import Post, WordPress, create_wordpress

SECRET = "a-secret-for-integration-tests"
DATABASE = {"postgres_db": "unused", "postgres_user": "unused", "postgres_password": "unused"}
INGRESS = IngressSettings.model_validate(
    DATABASE
    | {
        "crm_webhook_secret": SECRET,
        "crm_webhook_url": "http://concord/webhooks/crm",
        "lists_client_state": SECRET,
        "wordpress_shared_secret": SECRET,
    }
)
WORKER = WorkerSettings.model_validate(
    DATABASE
    | {
        "crm_api_url": "http://crm",
        "crm_api_token": SECRET,
        "lists_api_url": "http://lists",
        "lists_api_token": SECRET,
        "lists_resource": LIST,
        "lists_webhook_url": "http://concord/webhooks/lists",
        "lists_client_state": SECRET,
        "wordpress_api_url": "http://wordpress",
        "wordpress_shared_secret": SECRET,
        "poll_seconds": 0.05,
        "retry_base_seconds": 0.01,
        # Whatever .env says: a test that wants the model's reading of listing copy asks for it.
        "llm_enabled": False,
    }
)
LIMITS = Limits(rate=2000, burst=2000, default_pause_seconds=0.2, open_seconds=0.2)

DEAL = {
    "dealname": "12 Elm St",
    "dealstage": "lead",
    "street": "12 Elm St",
    "city": "Austin",
    "state": "TX",
    "zip": "78701",
    "amount": "450000",
    "owner_email": "owner@example.com",
}


@dataclass
class World:
    database: AsyncEngine
    http: AsyncClient  # reaches Concord and all three systems
    crm: AsyncClient
    lists: AsyncClient
    wordpress: WordPress

    def runner(self, limits: Limits = LIMITS, **settings: Any) -> Runner:
        chosen = WORKER.model_copy(update=settings)
        return Runner(chosen, self.database, self.http, dict.fromkeys(System, limits))

    @asynccontextmanager
    async def running(self, runner: Runner | None = None) -> AsyncIterator[None]:
        stop = asyncio.Event()
        task = asyncio.create_task((runner or self.runner()).run(stop))
        try:
            yield
        finally:
            stop.set()
            await task

    async def settle(self, runner: Runner | None = None) -> None:
        """Run a worker until there is nothing left to do."""
        async with self.running(runner):
            await self.quiet()

    async def lose_webhooks(self, rate: float = 1, seed: int = 0) -> None:
        """From now on, the systems never send this share of their webhooks."""
        for simulator in (self.crm, self.lists):
            faults = {"drop_webhooks_rate": rate, "seed": seed}
            await simulator.post("/_chaos", json=faults)
        self.wordpress.lose_webhooks(rate, seed)

    async def quiet(self, seconds: float = 30) -> None:
        async with asyncio.timeout(seconds):
            while await self._is_busy():
                await asyncio.sleep(0.02)

    async def _is_busy(self) -> bool:
        # In the order that work travels, so that nothing can slip past the checks.
        for simulator in (self.crm, self.lists):
            if (await simulator.get("/_chaos")).json()["webhooks"]["pending"]:
                return True
        unfinished = (
            select(func.count())
            .select_from(jobs)
            .where(jobs.c.state.in_(["queued", "running"]))
            .scalar_subquery()
            + select(func.count())
            .select_from(outbox)
            .where(outbox.c.state.in_(["pending", "sending"]))
            .scalar_subquery()
        )
        async with self.database.connect() as db:
            if await db.scalar(select(unfinished)):
                return True
        for simulator in (self.crm, self.lists):  # the last write may just have caused a webhook
            if (await simulator.get("/_chaos")).json()["webhooks"]["pending"]:
                return True
        async with self.database.connect() as db:
            return bool(await db.scalar(select(unfinished)))

    async def rows(self, table: Table, **where: Any) -> list[Any]:
        query = select(table).filter_by(**where).order_by(*table.primary_key.columns)
        async with self.database.connect() as db:
            return list(await db.execute(query))

    async def new_deal(self, **properties: str) -> str:
        """A person creates a deal in the CRM. Returns its id there."""
        deal = {"properties": DEAL | properties}
        response = await self.crm.post("/_chaos/human-creates", json=deal)
        assert response.status_code == 201, response.text
        return str(response.json()["id"])

    async def edit_crm(self, crm_id: str, **properties: str) -> None:
        edit = {"edits": [{"id": crm_id, "properties": properties}]}
        response = await self.crm.post("/_chaos/human-edits", json=edit)
        assert response.status_code == 200, response.text

    async def edit_list(self, item_id: str, **fields: Any) -> None:
        edit = {"edits": [{"id": item_id, "fields": fields}]}
        response = await self.lists.post("/_chaos/human-edits", json=edit)
        assert response.status_code == 200, response.text

    async def deal_id(self, crm_id: str) -> Any:
        (mapping,) = await self.rows(mappings, system="crm", external_id=crm_id)
        return mapping.deal_id

    async def crm_deal(self, crm_id: str) -> dict[str, Any]:
        names = ",".join([*DEAL, "dd_status", "concord_deal_id"])
        response = await self.crm.get(f"{DEALS}/{crm_id}", params={"properties": names})
        return dict(response.json()["properties"])

    async def list_items(self) -> list[dict[str, Any]]:
        """Every item in the list, with its id as a field."""
        page = (await self.lists.get(ITEMS, params={"expand": "fields"})).json()
        items = list(page["value"])
        while link := page.get("@odata.nextLink"):
            page = (await self.lists.get(link)).json()
            items += page["value"]
        return [item["fields"] | {"id": item["id"]} for item in items]

    async def list_item(self, crm_id: str) -> dict[str, Any]:
        deal_id = str(await self.deal_id(crm_id))
        (item,) = [i for i in await self.list_items() if i.get("ConcordDealId") == deal_id]
        return item

    async def post(self, crm_id: str) -> Post:
        deal_id = str(await self.deal_id(crm_id))
        (post,) = [p for p in self.wordpress.posts.values() if p.deal_id == deal_id]
        return post

    async def conflicts(self) -> list[Any]:
        return await self.rows(audit_log, action="conflict")

    async def open_dlq(self) -> list[Any]:
        return await self.rows(dlq, state="open")


@asynccontextmanager
async def create_world(database: AsyncEngine) -> AsyncIterator[World]:
    bearer = {"Authorization": f"Bearer {SECRET}"}
    concord = AsyncClient(
        transport=ASGITransport(app=create_app(INGRESS, database, time.time)),
        base_url="http://concord",
    )
    crm = create_crm(
        CrmSettings.model_validate(
            {
                "crm_api_token": SECRET,
                "crm_webhook_secret": SECRET,
                "crm_webhook_url": INGRESS.crm_webhook_url,
                "crm_rate_limit": 100_000,
                "crm_retry_base_seconds": 0.01,
            }
        ),
        concord,
    )
    lists = create_lists(
        ListsSettings.model_validate(
            {
                "lists_api_token": SECRET,
                "lists_rate_limit": 1_000_000,
                "lists_retry_base_seconds": 0.01,
            }
        ),
        concord,
    )
    site = WordPress(SecretStr(SECRET), concord)
    apps = {"http://crm": crm, "http://lists": lists, "http://wordpress": create_wordpress(site)}
    http = AsyncClient(mounts={url: ASGITransport(app=app) for url, app in apps.items()})
    async with (
        concord,
        http,
        AsyncClient(
            transport=ASGITransport(app=crm), base_url="http://crm", headers=bearer
        ) as crm_client,
        AsyncClient(
            transport=ASGITransport(app=lists), base_url="http://lists", headers=bearer
        ) as lists_client,
    ):
        subscription = {
            "changeType": "updated",
            "notificationUrl": WORKER.lists_webhook_url,
            "resource": LIST,
            "expirationDateTime": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            "clientState": SECRET,
        }
        created = await lists_client.post(SUBSCRIPTIONS, json=subscription)
        assert created.status_code == 201, created.text
        try:
            yield World(database, http, crm_client, lists_client, site)
        finally:
            for simulator in (crm_client, lists_client):
                await simulator.post("/_chaos/reset")  # stops webhooks that are still on their way


async def wipe(database: AsyncEngine) -> None:
    """Empty every table, and forget what we learned about the systems' health."""
    tables = ", ".join(t.name for t in metadata.sorted_tables if t.name != "target_health")
    async with database.begin() as db:
        await db.execute(text(f"TRUNCATE {tables}"))
        await db.execute(
            text(
                "UPDATE target_health SET tokens = 0, refilled_at = now(), breaker = 'closed', "
                "failures = 0, failed_probes = 0, blocked_until = NULL"
            )
        )


def unreachable() -> httpx.MockTransport:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    return httpx.MockTransport(refuse)
