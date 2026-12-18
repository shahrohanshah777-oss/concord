"""Microsoft Lists simulator, modelled on Microsoft Graph list items. Sources are in README.md."""

import base64
import binascii
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings

from simulators.lists_sim.errors import GraphErrors, error, not_found
from simulators.lists_sim.store import (
    Item,
    ItemStore,
    ListsFaults,
    Value,
    clean,
    random_edit,
    timestamp,
)
from simulators.lists_sim.subscriptions import (
    MAX_BATCH,
    MAX_RETRIES,
    NewSubscription,
    Notification,
    Renewal,
    SubscriptionError,
    Subscriptions,
    deliver,
)
from simulators.shared.courier import Courier
from simulators.shared.faults import FaultInjector
from simulators.shared.gate import ApiError, install_gate
from simulators.shared.rate_limit import RollingLimit

SITE_ID = "contoso.sharepoint.com,5a58bb09-1fba-41c1-8125-69da264370a0,9f2ec1da-0be4-4a74"
LIST_ID = "1234abcd-112a-112a-112a-123456abcdef"
LIST = f"sites/{SITE_ID}/lists/{LIST_ID}"
ITEMS = f"/v1.0/{LIST}/items"
SUBSCRIPTIONS = "/v1.0/subscriptions"

PAGE_SIZE = 200

FILTER = re.compile(r"fields/(\w+) eq '((?:[^']|'')*)'")
EXPAND = re.compile(r"fields(?:\((?:\$?select)=([\w,]+)\))?")


class ListsSettings(BaseSettings):
    lists_api_token: SecretStr
    lists_rate_limit: int = 1_250  # resource units per minute, for a tenant of up to 1,000 users
    lists_retry_base_seconds: float = 1


class NewItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: dict[str, Value]


class HumanEdit(BaseModel):
    id: str
    fields: dict[str, Value] = {}
    delete: bool = False  # the person deletes the item instead


class HumanEdits(BaseModel):
    """Either the exact edits to make, or how many random ones."""

    model_config = ConfigDict(extra="forbid")

    edits: list[HumanEdit] = []
    random: Annotated[int, Field(ge=0, le=10_000)] = 0


def invalid(message: str) -> ApiError:
    return ApiError(GraphErrors().invalid(message))


class Cursor:
    """Opaque paging and delta tokens. Expiring them makes every older token invalid."""

    def __init__(self) -> None:
        self._generation = 0

    def expire(self) -> None:
        self._generation += 1

    def encode(self, position: int) -> str:
        return base64.urlsafe_b64encode(f"{self._generation}:{position}".encode()).decode()

    def decode(self, token: str) -> int | None:
        """The position, or None if the token has expired."""
        try:
            generation, position = base64.urlsafe_b64decode(token).decode().split(":")
            return int(position) if int(generation) == self._generation else None
        except (binascii.Error, UnicodeDecodeError, ValueError) as problem:
            raise invalid("The token is malformed.") from problem


def create_app(
    settings: ListsSettings | None = None, http: httpx.AsyncClient | None = None
) -> FastAPI:
    settings = settings or ListsSettings()
    client = http or httpx.AsyncClient()
    store = ItemStore()
    cursor = Cursor()
    subscriptions = Subscriptions(client, LIST)
    faults = FaultInjector(ListsFaults())
    limit = RollingLimit(settings.lists_rate_limit, seconds=60)

    async def send(batch: list[Notification], attempt: int) -> bool:
        return await deliver(client, batch, attempt)

    courier = Courier(
        send,
        faults,
        batch_size=MAX_BATCH,
        max_retries=MAX_RETRIES,
        retry_base_seconds=settings.lists_retry_base_seconds,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        courier.clear()
        await client.aclose()

    app = FastAPI(title="Microsoft Lists simulator", lifespan=lifespan)
    install_gate(
        app,
        vendor=GraphErrors(),
        token=settings.lists_api_token.get_secret_value(),
        faults=faults,
        limit=limit,
        courier=courier,
    )

    @app.exception_handler(SubscriptionError)
    async def subscription_error(_: Request, problem: SubscriptionError) -> Response:
        return error(problem.status, problem.code, str(problem))

    def get_or_404(item_id: str) -> Item:
        item = store.get(int(item_id)) if item_id.isdecimal() else None
        if item is None:
            raise ApiError(not_found(f"Item {item_id}"))
        return item

    def checked(fields: dict[str, Value]) -> dict[str, Value]:
        try:
            return clean(fields)
        except ValueError as problem:
            raise invalid(str(problem)) from problem

    def require_match(item: Item, if_match: str | None) -> None:
        if if_match is None:
            return
        if faults.happens(faults.active.conflict_rate):
            store.update(item, {}, by_user=True)
            subscriptions.notify(courier)
        if if_match not in ("*", item.etag):
            message = "The item was changed after the version in If-Match."
            raise ApiError(error(412, "preconditionFailed", message))

    def render(item: Item, expand: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {"id": str(item.id), "parentReference": {"siteId": SITE_ID}}
        if item.deleted:
            return body | {"deleted": {"state": "deleted"}}
        body |= {
            "eTag": item.etag,
            "createdDateTime": timestamp(item.created),
            "lastModifiedDateTime": timestamp(item.modified),
            "lastModifiedBy": item.modified_by,
        }
        if expand is not None:
            match = EXPAND.fullmatch(expand)
            if match is None:
                raise invalid(f"Unsupported expand: {expand}")
            names = match[1].split(",") if match[1] else list(item.fields)
            body["fields"] = {k: item.fields[k] for k in names if k in item.fields}
        return body

    def matching(filter_by: str | None) -> list[Item]:
        if filter_by is None:
            return store.active()
        match = FILTER.fullmatch(filter_by)
        if match is None:
            raise invalid("This simulator only supports $filter=fields/<column> eq '<value>'.")
        column, value = match[1], match[2].replace("''", "'")
        return [item for item in store.active() if item.fields.get(column) == value]

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "lists-sim"}

    @app.get(ITEMS)
    async def list_items(
        request: Request,
        filter_by: Annotated[str | None, Query(alias="$filter")] = None,
        top: Annotated[int, Query(alias="$top", ge=1)] = PAGE_SIZE,
        skip_token: Annotated[str | None, Query(alias="$skiptoken")] = None,
        expand: str | None = None,
    ) -> dict[str, Any]:
        after = cursor.decode(skip_token) if skip_token else 0
        if after is None:
            raise invalid("The $skiptoken has expired.")
        size = min(top, PAGE_SIZE)
        remaining = [item for item in matching(filter_by) if item.id > after]
        page = remaining[:size]
        body: dict[str, Any] = {"value": [render(item, expand) for item in page]}
        if len(remaining) > size:
            next_page = {"$skiptoken": cursor.encode(page[-1].id)}
            body["@odata.nextLink"] = str(request.url.include_query_params(**next_page))
        return body

    @app.get(ITEMS + "/delta")
    async def delta(
        request: Request,
        token: str | None = None,
        top: Annotated[int, Query(alias="$top", ge=1)] = PAGE_SIZE,
        expand: str | None = None,
    ) -> dict[str, Any]:
        def link(position: int) -> str:
            return str(request.url.include_query_params(token=cursor.encode(position)))

        if token == "latest":  # noqa: S105
            return {"value": [], "@odata.deltaLink": link(store.last_change)}
        since = cursor.decode(token) if token else 0
        if since is None:
            restart = {"Location": str(request.url.remove_query_params("token"))}
            message = "The token has expired. Start again from the Location header."
            raise ApiError(error(410, "resyncChangesApplyDifferences", message, restart))
        size = min(top, PAGE_SIZE)
        changed = store.changed_since(since)
        page = changed[:size]
        body: dict[str, Any] = {"value": [render(item, expand) for item in page]}
        if len(changed) > size:
            body["@odata.nextLink"] = link(page[-1].change)
        else:
            body["@odata.deltaLink"] = link(store.last_change)
        return body

    @app.post(ITEMS, status_code=201)
    async def create_item(body: NewItem) -> dict[str, Any]:
        item = store.create(checked(body.fields))
        subscriptions.notify(courier)
        return render(item, "fields")

    @app.get(ITEMS + "/{item_id}")
    async def get_item(item_id: str, expand: str | None = None) -> dict[str, Any]:
        item = get_or_404(item_id)
        if item.before and faults.happens(faults.active.stale_read_rate):
            item = item.before
        return render(item, expand)

    @app.patch(ITEMS + "/{item_id}/fields")
    async def update_fields(
        item_id: str, body: dict[str, Value], if_match: Annotated[str | None, Header()] = None
    ) -> dict[str, Value]:
        item = get_or_404(item_id)
        changes = checked(body)
        require_match(item, if_match)
        store.update(item, changes, by_user=False)
        subscriptions.notify(courier)
        return item.fields

    @app.delete(ITEMS + "/{item_id}", status_code=204)
    async def delete_item(
        item_id: str, if_match: Annotated[str | None, Header()] = None
    ) -> Response:
        item = get_or_404(item_id)
        require_match(item, if_match)
        store.delete(item)
        subscriptions.notify(courier)
        return Response(status_code=204)

    @app.post(SUBSCRIPTIONS, status_code=201)
    async def subscribe(body: NewSubscription) -> dict[str, Any]:
        return (await subscriptions.create(body)).render(created=True)

    @app.get(SUBSCRIPTIONS)
    async def list_subscriptions() -> dict[str, Any]:
        return {"value": [subscription.render() for subscription in subscriptions.active()]}

    @app.get(SUBSCRIPTIONS + "/{subscription_id}")
    async def get_subscription(subscription_id: str) -> dict[str, Any]:
        return subscriptions.get(subscription_id).render()

    @app.patch(SUBSCRIPTIONS + "/{subscription_id}")
    async def renew(subscription_id: str, body: Renewal) -> dict[str, Any]:
        return subscriptions.renew(subscription_id, body.expirationDateTime).render()

    @app.delete(SUBSCRIPTIONS + "/{subscription_id}", status_code=204)
    async def unsubscribe(subscription_id: str) -> Response:
        subscriptions.delete(subscription_id)
        return Response(status_code=204)

    @app.post("/_chaos")
    async def set_faults(body: ListsFaults) -> ListsFaults:
        faults.set(body)
        return body

    @app.post("/_chaos/human-edits", response_model_exclude_unset=True)
    async def human_edits(body: HumanEdits) -> list[HumanEdit]:
        """Edit items as a person in the Lists app would. Returns the edits in order."""
        edits = list(body.edits)
        items = store.active()
        for _ in range(body.random if items else 0):
            item_id = str(faults.random.choice(items).id)
            edits.append(HumanEdit(id=item_id, fields=random_edit(faults.random)))
        for edit in edits:
            item = get_or_404(edit.id)
            if edit.delete:
                store.delete(item)
            else:
                store.update(item, checked(edit.fields), by_user=True)
            subscriptions.notify(courier)
        return edits

    @app.post("/_chaos/expire-subscriptions", status_code=204)
    async def expire_subscriptions() -> None:
        subscriptions.clear()

    @app.post("/_chaos/expire-tokens", status_code=204)
    async def expire_tokens() -> None:
        cursor.expire()

    @app.post("/_chaos/reset", status_code=204)
    async def reset() -> None:
        """Forget every item, subscription, fault and pending notification."""
        store.items.clear()
        subscriptions.clear()
        courier.clear()
        faults.clear()
        limit.clear()

    return app
