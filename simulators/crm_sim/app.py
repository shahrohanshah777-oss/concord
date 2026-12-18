"""CRM simulator, modelled on HubSpot's CRM objects API for deals. See README.md for the sources."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings

from simulators.crm_sim.errors import HubSpotErrors, not_found, validation_failed
from simulators.crm_sim.store import (
    REQUIRED_PROPERTIES,
    UNIQUE_PROPERTIES,
    Deal,
    DealStore,
    Problem,
    random_edit,
)
from simulators.crm_sim.store import timestamp as iso
from simulators.crm_sim.webhooks import (
    MAX_BATCH,
    MAX_RETRIES,
    CrmFaults,
    EventFactory,
    WebhookSender,
)
from simulators.shared.courier import Courier
from simulators.shared.faults import FaultInjector
from simulators.shared.gate import ApiError, install_gate
from simulators.shared.rate_limit import RollingLimit

DEALS = "/crm/v3/objects/deals"
DEFAULT_PROPERTIES = ("amount", "createdate", "dealname", "dealstage", "pipeline")
ALWAYS_RETURNED = ("hs_lastmodifieddate", "hs_object_id")


class CrmSettings(BaseSettings):
    crm_api_token: SecretStr
    crm_webhook_secret: SecretStr
    crm_webhook_url: str = ""  # empty: send no webhooks
    crm_rate_limit: int = 100  # per 10 seconds, the limit for a private app on a free account
    crm_retry_base_seconds: float = 1


class PropertiesBody(BaseModel):
    properties: dict[str, str | int | float | None]

    def as_text(self) -> dict[str, str]:
        return {k: "" if v is None else str(v) for k, v in self.properties.items()}


class HumanEdit(BaseModel):
    id: str
    properties: dict[str, str] = {}
    delete: bool = False  # the person deletes the deal instead


class HumanEdits(BaseModel):
    """Either the exact edits to make, or how many random ones."""

    model_config = ConfigDict(extra="forbid")

    edits: list[HumanEdit] = []
    random: Annotated[int, Field(ge=0, le=10_000)] = 0


class HumanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    properties: dict[str, str]


def create_app(
    settings: CrmSettings | None = None, http: httpx.AsyncClient | None = None
) -> FastAPI:
    settings = settings or CrmSettings()
    client = http or httpx.AsyncClient()
    store = DealStore()
    faults = FaultInjector(CrmFaults())
    limit = RollingLimit(settings.crm_rate_limit, seconds=10)
    events = EventFactory(faults)
    courier = Courier(
        WebhookSender(
            client, settings.crm_webhook_url, settings.crm_webhook_secret.get_secret_value()
        ),
        faults,
        batch_size=MAX_BATCH,
        max_retries=MAX_RETRIES,
        retry_base_seconds=settings.crm_retry_base_seconds,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        courier.clear()
        await client.aclose()

    app = FastAPI(title="CRM simulator", lifespan=lifespan)
    install_gate(
        app,
        vendor=HubSpotErrors(),
        token=settings.crm_api_token.get_secret_value(),
        faults=faults,
        limit=limit,
        courier=courier,
    )

    def announce(kind: str, deal: Deal, *, by_user: bool = False, **details: str) -> None:
        if settings.crm_webhook_url:
            courier.publish(events.build(kind, deal, by_user=by_user, **details))

    def render(deal: Deal, wanted: str | None) -> dict[str, Any]:
        names = wanted.split(",") if wanted else DEFAULT_PROPERTIES
        values = deal.all_properties()
        return {
            "id": deal.id,
            "properties": {name: values.get(name) for name in (*names, *ALWAYS_RETURNED)},
            "createdAt": iso(deal.created),
            "updatedAt": iso(deal.updated),
            "archived": False,
        }

    def get_or_404(deal_id: str, id_property: str | None) -> Deal:
        if id_property is not None and id_property not in UNIQUE_PROPERTIES:
            message = f'"{id_property}" is not a unique property'
            problem = Problem(message, "INVALID_ID_PROPERTY", id_property)
            raise ApiError(validation_failed([problem]))
        deal = store.find(deal_id, id_property)
        if deal is None:
            raise ApiError(not_found(deal_id))
        return deal

    def apply(deal: Deal, changes: dict[str, str], *, by_user: bool) -> None:
        if problems := store.validate(changes, deal):
            raise ApiError(validation_failed(problems))
        for name, value in store.update(deal, changes).items():
            announce(
                "deal.propertyChange",
                deal,
                by_user=by_user,
                propertyName=name,
                propertyValue=value,
            )

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "crm-sim"}

    @app.get(DEALS)
    async def list_deals(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=100)] = 10,
        after: int = 0,
        properties: str | None = None,
    ) -> dict[str, Any]:
        # Deal ids only grow, so a page boundary stays valid while deals come and go.
        remaining = [deal for deal in store.deals.values() if int(deal.id) > after]
        page = remaining[:limit]
        body: dict[str, Any] = {"results": [render(deal, properties) for deal in page]}
        if len(remaining) > limit:
            cursor = page[-1].id
            link = str(request.url.include_query_params(after=cursor))
            body["paging"] = {"next": {"after": cursor, "link": link}}
        return body

    @app.post(DEALS, status_code=201)
    async def create_deal(body: PropertiesBody) -> dict[str, Any]:
        values = body.as_text()
        problems = store.validate(values) + [
            Problem(f'Required property "{name}" is missing', "REQUIRED_PROPERTY", name)
            for name in REQUIRED_PROPERTIES
            if not values.get(name)
        ]
        if problems:
            raise ApiError(validation_failed(problems))
        deal = store.create(values)
        announce("deal.creation", deal)
        return render(deal, ",".join(values))

    @app.get(DEALS + "/{deal_id}")
    async def get_deal(
        deal_id: str,
        properties: str | None = None,
        id_property: Annotated[str | None, Query(alias="idProperty")] = None,
    ) -> dict[str, Any]:
        deal = get_or_404(deal_id, id_property)
        if deal.before and faults.happens(faults.active.stale_read_rate):
            deal = deal.before
        return render(deal, properties)

    @app.patch(DEALS + "/{deal_id}")
    async def update_deal(
        deal_id: str,
        body: PropertiesBody,
        id_property: Annotated[str | None, Query(alias="idProperty")] = None,
    ) -> dict[str, Any]:
        deal = get_or_404(deal_id, id_property)
        apply(deal, body.as_text(), by_user=False)
        return render(deal, ",".join(body.properties))

    @app.delete(DEALS + "/{deal_id}", status_code=204)
    async def delete_deal(deal_id: str) -> Response:
        deal = get_or_404(deal_id, None)
        store.delete(deal)
        announce("deal.deletion", deal)
        return Response(status_code=204)

    @app.post("/_chaos")
    async def set_faults(body: CrmFaults) -> CrmFaults:
        faults.set(body)
        return body

    @app.post("/_chaos/human-edits", response_model_exclude_unset=True)
    async def human_edits(body: HumanEdits) -> list[HumanEdit]:
        """Edit deals as a person in the CRM's own screens would. Returns the edits in order."""
        edits = list(body.edits)
        for _ in range(body.random if store.deals else 0):
            deal_id = faults.random.choice(list(store.deals))
            edits.append(HumanEdit(id=deal_id, properties=random_edit(faults.random)))
        for edit in edits:
            deal = get_or_404(edit.id, None)
            if edit.delete:
                store.delete(deal)
                announce("deal.deletion", deal)
            else:
                apply(deal, edit.properties, by_user=True)
        return edits

    @app.post("/_chaos/human-creates", status_code=201)
    async def human_create(body: HumanCreate) -> dict[str, Any]:
        """Create a deal as a person would, past the injected API faults."""
        return await create_deal(PropertiesBody(properties=body.properties))

    @app.post("/_chaos/reset", status_code=204)
    async def reset() -> None:
        """Forget every deal, fault and pending webhook."""
        store.deals.clear()
        courier.clear()
        faults.clear()
        limit.clear()

    return app
