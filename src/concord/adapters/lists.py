"""Microsoft Lists, through Microsoft Graph."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr

from concord.adapters.base import Page, RetryableError, Snapshot, to_cents, to_dollars, to_uuid
from concord.adapters.gateway import Gateway
from concord.models import DueDiligenceStatus, Fields

# How often to re-read and try again when people keep saving the item we want to change.
EDIT_CONFLICT_ATTEMPTS = 3


@dataclass(frozen=True)
class Changes:
    item_ids: list[str]
    versions: dict[str, int]  # of the items that still exist: at least this new
    cursor: str  # the link to continue from, to be followed exactly as received
    more: bool


@dataclass(frozen=True)
class Subscription:
    id: str
    expires: datetime


class ListsAdapter:
    def __init__(self, gateway: Gateway, base_url: str, resource: str, token: SecretStr) -> None:
        self._gateway = gateway
        self._resource = resource
        self._items = f"{base_url.rstrip('/')}/v1.0/{resource}/items"
        self._subscriptions = f"{base_url.rstrip('/')}/v1.0/subscriptions"
        self._headers = {"Authorization": f"Bearer {token.get_secret_value()}"}

    async def fetch(self, external_id: str) -> Snapshot | None:
        item = await self._get(external_id)
        return None if item is None else _snapshot(item)

    async def write(
        self, deal_id: UUID, external_id: str | None, fields: Fields, owned: Fields, key: str
    ) -> str:
        for _ in range(EDIT_CONFLICT_ATTEMPTS):
            item = await self._get(external_id) if external_id else None
            # Also covers a create whose response got lost: the item exists, we just don't know it.
            item = item or await self._find(deal_id)
            if item is None:
                # The fields in the write win: a person may have approved a value of the list's.
                return await self._create(deal_id, owned | fields)
            present = _snapshot(item)
            if present.deal_id == deal_id and fields.items() <= present.fields.items():
                return str(item["id"])  # an earlier attempt already got through
            if await self._update(item, _columns(deal_id, fields)):
                return str(item["id"])
        raise RetryableError("the item kept changing while we tried to update it", 412)

    async def list_page(self, page: str | None) -> Page:
        params = None if page else {"expand": "fields"}  # a link already contains them
        request = self._request("GET", page or self._items, params=params)
        body = (await self._gateway.send(request, cost=2)).json()
        return Page([_snapshot(item) for item in body["value"]], body.get("@odata.nextLink"))

    async def changes(self, cursor: str | None) -> Changes | None:
        """One page of the items changed since `cursor`, or None if the cursor has expired."""
        request = self._request("GET", cursor or f"{self._items}/delta")
        cost = 1 if cursor else 2
        response = await self._gateway.send(request, cost=cost, expected=frozenset({410}))
        if response.status_code == 410:
            return None
        page = response.json()
        next_page = page.get("@odata.nextLink")
        return Changes(
            [str(item["id"]) for item in page["value"]],
            {
                str(item["id"]): _version(item)
                for item in page["value"]
                if "lastModifiedDateTime" in item
            },
            cursor=next_page or page["@odata.deltaLink"],
            more=next_page is not None,
        )

    async def find_subscription(self, webhook_url: str) -> Subscription | None:
        """Our subscription to this list, if it hasn't expired."""
        page: str | None = self._subscriptions
        while page:
            body = (await self._gateway.send(self._request("GET", page))).json()
            for found in body["value"]:
                same_list = found["resource"].strip("/").casefold() == self._resource.casefold()
                if same_list and found["notificationUrl"] == webhook_url:
                    return _subscription(found)
            page = body.get("@odata.nextLink")
        return None

    async def subscribe(
        self, webhook_url: str, client_state: SecretStr, until: datetime
    ) -> Subscription | None:
        """Returns None if there is one already. Calls the webhook, to check that it is ours."""
        wanted = {
            "changeType": "updated",
            "notificationUrl": webhook_url,
            "resource": self._resource,
            "expirationDateTime": until.isoformat(),
            "clientState": client_state.get_secret_value(),
        }
        request = self._request("POST", self._subscriptions, json=wanted)
        response = await self._gateway.send(request, cost=2, expected=frozenset({409}))
        return None if response.status_code == 409 else _subscription(response.json())

    async def renew_subscription(self, subscription: Subscription, until: datetime) -> bool:
        """Returns False if it doesn't exist any more. An expired one can't be renewed."""
        url = f"{self._subscriptions}/{subscription.id}"
        request = self._request("PATCH", url, json={"expirationDateTime": until.isoformat()})
        response = await self._gateway.send(request, cost=2, expected=frozenset({404}))
        return response.is_success

    async def _get(self, item_id: str) -> Any:
        request = self._request("GET", f"{self._items}/{item_id}", params={"expand": "fields"})
        response = await self._gateway.send(request, expected=frozenset({404}))
        return None if response.status_code == 404 else response.json()

    async def _find(self, deal_id: UUID) -> Any:
        query = {"$filter": f"fields/ConcordDealId eq '{deal_id}'", "expand": "fields"}
        response = await self._gateway.send(self._request("GET", self._items, params=query), cost=2)
        found = response.json()["value"]
        return min(found, key=lambda item: int(item["id"])) if found else None

    async def _create(self, deal_id: UUID, fields: Fields) -> str:
        body = {"fields": _columns(deal_id, fields)}
        response = await self._gateway.send(self._request("POST", self._items, json=body), cost=2)
        return str(response.json()["id"])

    async def _update(self, item: Any, columns: Fields) -> bool:
        """Returns False if someone saved or deleted the item after we read it."""
        request = self._request("PATCH", f"{self._items}/{item['id']}/fields", json=columns)
        request.headers["If-Match"] = item["eTag"]
        response = await self._gateway.send(request, cost=2, expected=frozenset({404, 412}))
        return response.is_success

    def _request(self, method: str, url: str, **options: Any) -> httpx.Request:
        return httpx.Request(method, url, headers=self._headers, **options)


def _subscription(body: Any) -> Subscription:
    return Subscription(body["id"], datetime.fromisoformat(body["expirationDateTime"]))


def _version(item: Any) -> int:
    # Whole seconds, as Graph gives them. Two changes in the same second have the same version.
    return int(datetime.fromisoformat(item["lastModifiedDateTime"]).timestamp())


def _snapshot(item: Any) -> Snapshot:
    columns = item["fields"]
    return Snapshot(
        external_id=str(item["id"]),
        version=_version(item),
        deal_id=to_uuid(columns.get("ConcordDealId")),
        fields={
            "address": {
                "street": columns.get("Street", ""),
                "city": columns.get("City", ""),
                "state": columns.get("State", ""),
                "zip": columns.get("Zip", ""),
            },
            "asking_price": to_cents(columns.get("AskingPrice")),
            "stage": columns.get("Stage"),
            "owner_email": columns.get("OwnerEmail") or None,
            "dd_status": columns.get("DdStatus") or DueDiligenceStatus.NOT_STARTED.value,
            "inspection_date": (columns.get("InspectionDate") or "")[:10] or None,
            "internal_notes": columns.get("InternalNotes", ""),
            "public_description": columns.get("PublicDescription", ""),
            "photo_urls": columns.get("PhotoUrls", "").splitlines(),
        },
    )


def _columns(deal_id: UUID, fields: Fields) -> Fields:
    """The columns for the fields given, and only those.

    Syncs give the fields that Concord copies here. The list's own fields come only when an item is
    created, or when a person approved a value for one of them (docs/decisions/0014).
    """
    columns: Fields = {"ConcordDealId": str(deal_id)}
    if "address" in fields:
        address = fields["address"]
        columns |= {
            "Title": f"{address['street']}, {address['city']}",
            "Street": address["street"],
            "City": address["city"],
            "State": address["state"],
            "Zip": address["zip"],
        }
    if "asking_price" in fields:
        price = to_dollars(fields["asking_price"])
        columns["AskingPrice"] = None if price is None else float(price)
    if "photo_urls" in fields:
        columns["PhotoUrls"] = "\n".join(fields["photo_urls"])
    names = {
        "stage": "Stage",
        "owner_email": "OwnerEmail",
        "public_description": "PublicDescription",
        "dd_status": "DdStatus",
        "inspection_date": "InspectionDate",
        "internal_notes": "InternalNotes",
    }
    columns |= {column: fields[name] for name, column in names.items() if name in fields}
    return columns
