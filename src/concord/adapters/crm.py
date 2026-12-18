"""HubSpot deals."""

from datetime import datetime
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr

from concord.adapters.base import Page, RecordGoneError, Snapshot, to_cents, to_uuid
from concord.adapters.gateway import Gateway
from concord.models import DueDiligenceStatus, Fields, Stage

STAGES = {
    "lead": Stage.LEAD,
    "under_review": Stage.UNDER_REVIEW,
    "listed": Stage.LISTED,
    "under_contract": Stage.UNDER_CONTRACT,
    "sold": Stage.SOLD,
    "withdrawn": Stage.WITHDRAWN,
}
DD_STATUSES = {
    "not_started": DueDiligenceStatus.NOT_STARTED,
    "in_progress": DueDiligenceStatus.IN_PROGRESS,
    "passed": DueDiligenceStatus.PASSED,
    "failed": DueDiligenceStatus.FAILED,
}
DD_STATUS_IDS = {status.value: option for option, status in DD_STATUSES.items()}

PAGE_SIZE = "100"  # the most that HubSpot allows

# HubSpot only returns a few properties unless asked.
PROPERTIES = "street,city,state,zip,amount,dealstage,owner_email,dd_status,concord_deal_id"


class CrmAdapter:
    def __init__(self, gateway: Gateway, base_url: str, token: SecretStr) -> None:
        self._gateway = gateway
        self._deals = f"{base_url.rstrip('/')}/crm/v3/objects/deals"
        self._headers = {"Authorization": f"Bearer {token.get_secret_value()}"}

    async def fetch(self, external_id: str) -> Snapshot | None:
        request = self._request("GET", f"/{external_id}", params={"properties": PROPERTIES})
        response = await self._gateway.send(request, expected=frozenset({404}))
        return None if response.status_code == 404 else _snapshot(response.json())

    async def list_page(self, page: str | None) -> Page:
        query = {"properties": PROPERTIES, "limit": PAGE_SIZE} | ({"after": page} if page else {})
        body = (await self._gateway.send(self._request("GET", params=query))).json()
        next_page = body.get("paging", {}).get("next", {}).get("after")
        return Page([_snapshot(deal) for deal in body["results"]], next_page)

    async def write(
        self, deal_id: UUID, external_id: str | None, fields: Fields, owned: Fields, key: str
    ) -> str:
        # Deals start in the CRM, so there is always a record, and Concord never creates one.
        if external_id is None:
            raise RecordGoneError("the deal has no CRM record")
        properties = {
            "dd_status": DD_STATUS_IDS[fields["dd_status"]],
            "concord_deal_id": str(deal_id),
        }
        request = self._request("PATCH", f"/{external_id}", json={"properties": properties})
        response = await self._gateway.send(request, expected=frozenset({404}))
        if response.status_code == 404:
            raise RecordGoneError("the deal was deleted in the CRM", 404)
        return external_id

    def _request(self, method: str, path: str = "", **options: Any) -> httpx.Request:
        return httpx.Request(method, self._deals + path, headers=self._headers, **options)


def _snapshot(deal: Any) -> Snapshot:
    values = {name: value or "" for name, value in deal["properties"].items()}
    return Snapshot(
        external_id=deal["id"],
        version=int(datetime.fromisoformat(deal["updatedAt"]).timestamp() * 1000),
        deal_id=to_uuid(values["concord_deal_id"]),
        fields={
            "address": {part: values[part] for part in ("street", "city", "state", "zip")},
            "asking_price": to_cents(values["amount"]),
            "stage": STAGES.get(values["dealstage"], values["dealstage"]),
            "owner_email": values["owner_email"] or None,
            "dd_status": DD_STATUSES.get(values["dd_status"], values["dd_status"]),
        },
    )
