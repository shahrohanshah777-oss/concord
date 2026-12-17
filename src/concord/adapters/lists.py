"""Microsoft Lists, through Microsoft Graph."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr

from concord.adapters.base import RetryableError, Snapshot, to_cents, to_dollars, to_uuid
from concord.adapters.gateway import Gateway
from concord.models import DueDiligenceStatus, Fields

# How often to re-read and try again when people keep saving the item we want to change.
EDIT_CONFLICT_ATTEMPTS = 3


@dataclass(frozen=True)
class Changes:
    item_ids: list[str]
    cursor: str  # the link to continue from, to be followed exactly as received
    more: bool


class ListsAdapter:
    def __init__(self, gateway: Gateway, base_url: str, resource: str, token: SecretStr) -> None:
        self._gateway = gateway
        self._items = f"{base_url.rstrip('/')}/v1.0/{resource}/items"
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
                return await self._create(deal_id, fields | owned)
            if fields.items() <= _snapshot(item).fields.items():
                return str(item["id"])  # an earlier attempt already got through
            if await self._update(item, _columns(deal_id, fields)):
                return str(item["id"])
        raise RetryableError("the item kept changing while we tried to update it", 412)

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
            cursor=next_page or page["@odata.deltaLink"],
            more=next_page is not None,
        )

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


def _snapshot(item: Any) -> Snapshot:
    columns = item["fields"]
    return Snapshot(
        external_id=str(item["id"]),
        version=int(datetime.fromisoformat(item["lastModifiedDateTime"]).timestamp()),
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
    address, price = fields["address"], to_dollars(fields["asking_price"])
    columns = {
        "ConcordDealId": str(deal_id),
        "Title": f"{address['street']}, {address['city']}",
        "Street": address["street"],
        "City": address["city"],
        "State": address["state"],
        "Zip": address["zip"],
        "AskingPrice": None if price is None else float(price),
        "Stage": fields["stage"],
        "OwnerEmail": fields["owner_email"],
        "PublicDescription": fields["public_description"],
        "PhotoUrls": "\n".join(fields["photo_urls"]),
    }
    if "dd_status" in fields:  # only when creating: these belong to the people using the list
        columns |= {
            "DdStatus": fields["dd_status"],
            "InspectionDate": fields["inspection_date"],
            "InternalNotes": fields["internal_notes"],
        }
    return columns
