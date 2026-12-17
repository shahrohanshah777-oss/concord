"""Webhooks from the real simulator code, through the real app, into a real database."""

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import URL, Engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from concord.db.schema import JobKind, inbox, jobs
from concord.ingress.app import create_app
from concord.ingress.events import WebhookEvent
from concord.ingress.store import store_events
from concord.ingress.verification import sign_wordpress
from concord.models import System
from concord.settings import IngressSettings
from simulators.crm_sim.app import DEALS, CrmSettings
from simulators.crm_sim.app import create_app as create_crm
from simulators.crm_sim.webhooks import sign
from simulators.lists_sim.app import ITEMS, LIST, SUBSCRIPTIONS, ListsSettings
from simulators.lists_sim.app import create_app as create_lists

pytestmark = pytest.mark.integration

BASE = "http://concord"
SECRET = "a-secret-for-integration-tests"
SETTINGS = IngressSettings.model_validate(
    {
        "postgres_db": "unused",
        "postgres_user": "unused",
        "postgres_password": "unused",
        "crm_webhook_secret": SECRET,
        "crm_webhook_url": f"{BASE}/webhooks/crm",
        "lists_client_state": SECRET,
        "wordpress_shared_secret": SECRET,
    }
)


@dataclass
class Clock:
    offset: float = 0

    def __call__(self) -> float:
        return time.time() + self.offset


@dataclass
class Concord:
    app: FastAPI
    http: AsyncClient
    database: AsyncEngine
    clock: Clock = field(default_factory=Clock)

    async def rows(self, table: Any) -> list[Any]:
        async with self.database.connect() as connection:
            return list((await connection.execute(select(table).order_by(table.c.id))).all())

    async def send_crm(self, events: list[dict[str, Any]]) -> Response:
        body, sent_at = json.dumps(events).encode(), str(int(time.time() * 1000))
        url = SETTINGS.crm_webhook_url
        headers = {
            "X-HubSpot-Request-Timestamp": sent_at,
            "X-HubSpot-Signature-v3": sign(SECRET, "POST", url, body, sent_at),
        }
        return await self.http.post("/webhooks/crm", content=body, headers=headers)

    async def send_wordpress(self, body: dict[str, Any]) -> Response:
        raw, sent_at = json.dumps(body).encode(), str(int(time.time()))
        signature = sign_wordpress(SecretStr(SECRET), sent_at, raw)
        headers = {"X-Concord-Timestamp": sent_at, "X-Concord-Signature": signature}
        return await self.http.post("/webhooks/wordpress", content=raw, headers=headers)


@pytest.fixture
async def concord(engine: Engine, database_url: URL) -> AsyncIterator[Concord]:
    database = create_async_engine(database_url)
    clock = Clock()
    app = create_app(SETTINGS, database, clock)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE) as http:
        yield Concord(app, http, database, clock)
    await database.dispose()
    with engine.begin() as connection:
        connection.execute(text("TRUNCATE inbox, jobs CASCADE"))


async def drain(simulator: AsyncClient) -> dict[str, int]:
    async with asyncio.timeout(10):
        while True:
            webhooks: dict[str, int] = (await simulator.get("/_chaos")).json()["webhooks"]
            if not webhooks["pending"]:
                return webhooks
            await asyncio.sleep(0.01)


@pytest.fixture
async def crm(concord: Concord) -> AsyncIterator[AsyncClient]:
    settings = CrmSettings.model_validate(
        {
            "crm_api_token": "token",
            "crm_webhook_secret": SECRET,
            "crm_webhook_url": SETTINGS.crm_webhook_url,
            "crm_rate_limit": 1000,
            "crm_retry_base_seconds": 0.01,
        }
    )
    app = create_crm(settings, AsyncClient(transport=ASGITransport(app=concord.app)))
    headers = {"Authorization": "Bearer token"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://crm", headers=headers
    ) as client:
        yield client


@pytest.fixture
async def lists(concord: Concord) -> AsyncIterator[AsyncClient]:
    settings = ListsSettings.model_validate(
        {"lists_api_token": "token", "lists_retry_base_seconds": 0.01}
    )
    app = create_lists(settings, AsyncClient(transport=ASGITransport(app=concord.app)))
    headers = {"Authorization": "Bearer token"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://lists", headers=headers
    ) as client:
        yield client


async def create_deal(crm: AsyncClient) -> str:
    values = {"dealname": "12 Elm St", "dealstage": "lead"}
    deal_id: str = (await crm.post(DEALS, json={"properties": values})).json()["id"]
    return deal_id


async def test_a_crm_change_becomes_one_event_and_one_job(
    concord: Concord, crm: AsyncClient
) -> None:
    deal_id = await create_deal(crm)
    assert (await drain(crm))["given_up"] == 0

    (event,), (job,) = await concord.rows(inbox), await concord.rows(jobs)
    assert (event.source, event.payload["objectId"]) == ("crm", int(deal_id))
    assert (job.kind, job.source, job.resource_id, job.state) == (
        "sync_record",
        "crm",
        deal_id,
        "queued",
    )
    assert (job.inbox_id, job.correlation_id) == (event.id, event.correlation_id)


@pytest.mark.parametrize("copies", [2, 5, 50])
async def test_duplicates_are_accepted_but_stored_once(
    concord: Concord, crm: AsyncClient, copies: int
) -> None:
    await crm.post("/_chaos", json={"duplicate_webhooks": copies, "delay_webhooks_seconds": 0.2})
    await create_deal(crm)

    # Nothing given up on means every copy was answered with 2xx.
    assert (await drain(crm))["given_up"] == 0
    assert len(await concord.rows(inbox)) == 1
    assert len(await concord.rows(jobs)) == 1


async def test_different_events_with_the_same_event_id_are_both_kept(
    concord: Concord, crm: AsyncClient
) -> None:
    await crm.post("/_chaos", json={"reuse_event_id_rate": 1})
    created = {await create_deal(crm), await create_deal(crm)}
    await drain(crm)

    assert {job.resource_id for job in await concord.rows(jobs)} == created


async def test_the_graph_handshake_and_a_notification(concord: Concord, lists: AsyncClient) -> None:
    subscription = {
        "changeType": "updated",
        "notificationUrl": f"{BASE}/webhooks/lists",
        "resource": LIST,
        "expirationDateTime": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "clientState": SECRET,
    }
    assert (await lists.post(SUBSCRIPTIONS, json=subscription)).status_code == 201
    await lists.post(ITEMS, json={"fields": {"Title": "12 Elm St"}})
    assert (await drain(lists))["given_up"] == 0

    (event,), (job,) = await concord.rows(inbox), await concord.rows(jobs)
    assert (job.kind, job.resource_id) == ("pull_changes", LIST)
    assert SECRET not in json.dumps(event.payload)


async def test_a_wordpress_webhook_is_stored(concord: Concord) -> None:
    body = {"event_id": str(uuid4()), "event": "property.updated", "post_id": 12}

    for _ in range(2):
        assert (await concord.send_wordpress(body)).status_code == 202

    (job,) = await concord.rows(jobs)
    assert (job.source, job.resource_id) == ("wordpress", "12")


async def test_a_tampered_webhook_leaves_no_trace(concord: Concord) -> None:
    sent_at = str(int(time.time()))
    signature = sign_wordpress(SecretStr(SECRET), sent_at, b"{}")
    headers = {"X-Concord-Timestamp": sent_at, "X-Concord-Signature": signature}

    response = await concord.http.post("/webhooks/wordpress", content=b'{"a":1}', headers=headers)

    assert response.status_code == 401
    assert "signature" not in response.text
    assert await concord.rows(inbox) == []


async def test_a_valid_webhook_sent_again_after_ten_minutes_is_refused(concord: Concord) -> None:
    event = {"subscriptionType": "deal.creation", "objectId": 1}
    assert (await concord.send_crm([event])).status_code == 202

    concord.clock.offset = 10 * 60

    assert (await concord.send_crm([event | {"objectId": 2}])).status_code == 401
    assert len(await concord.rows(inbox)) == 1


async def test_an_oversized_body_is_refused(concord: Concord) -> None:
    async def endless() -> AsyncIterator[bytes]:
        for _ in range(20):
            yield b"x" * 100_000

    # A stream has no Content-Length, so the app has to count.
    response = await concord.http.post("/webhooks/lists", content=endless())

    assert response.status_code == 413


async def test_if_a_job_cannot_be_queued_the_event_is_not_stored(concord: Concord) -> None:
    good = WebhookEvent("a", JobKind.SYNC_RECORD, "1", {})
    broken = WebhookEvent("b", JobKind.SYNC_RECORD, None, {})  # type: ignore[arg-type]

    with pytest.raises(IntegrityError):
        await store_events(concord.database, System.CRM, [good, broken])

    assert await concord.rows(inbox) == []


@pytest.fixture
def slow_inserts(engine: Engine) -> Iterator[None]:
    """Make each inbox row take 10 ms, so that two requests are sure to overlap."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION slow() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN PERFORM pg_sleep(0.01); RETURN NEW; END $$"
            )
        )
        connection.execute(
            text("CREATE TRIGGER slow BEFORE INSERT ON inbox FOR EACH ROW EXECUTE FUNCTION slow()")
        )
    yield
    with engine.begin() as connection:
        connection.execute(text("DROP FUNCTION slow CASCADE"))


@pytest.mark.usefixtures("slow_inserts")
async def test_the_same_events_in_opposite_order_do_not_deadlock(concord: Concord) -> None:
    events = [
        WebhookEvent(f"{number:02}", JobKind.SYNC_RECORD, str(number), {}) for number in range(20)
    ]

    # Collect errors instead of raising the first one, so that both transactions are over by the
    # time the cleanup needs their locks.
    stored = await asyncio.gather(
        store_events(concord.database, System.CRM, events),
        store_events(concord.database, System.CRM, events[::-1]),
        return_exceptions=True,
    )

    assert [result for result in stored if isinstance(result, BaseException)] == []
    assert len(await concord.rows(jobs)) == 20


async def test_without_a_database_the_sender_is_told_to_retry() -> None:
    unreachable = create_async_engine("postgresql+psycopg://x:x@127.0.0.1:1/x")
    app = create_app(SETTINGS, unreachable)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE) as http:
        concord = Concord(app, http, unreachable)

        response = await concord.send_crm([{"subscriptionType": "deal.creation", "objectId": 1}])

        assert response.status_code == 503
        assert (await http.get("/healthz")).status_code == 200
        assert (await http.get("/readyz")).status_code == 503


async def test_a_database_that_hangs_is_given_up_on_within_the_senders_timeout(
    concord: Concord, engine: Engine
) -> None:
    with engine.connect() as blocker:
        blocker.execute(text("LOCK TABLE inbox IN ACCESS EXCLUSIVE MODE"))
        started = time.monotonic()

        response = await concord.send_crm([{"subscriptionType": "deal.creation", "objectId": 1}])

        assert response.status_code == 503
        assert time.monotonic() - started < 3
        blocker.rollback()

    assert await concord.rows(inbox) == []


async def test_readiness_and_metrics(concord: Concord) -> None:
    assert (await concord.http.get("/readyz")).json() == {"status": "ready"}

    await concord.http.post("/webhooks/crm", content=b"[]")

    exposed = (await concord.http.get("/metrics")).text
    assert 'failed_total{reason="bad_signature",source="crm"}' in exposed
