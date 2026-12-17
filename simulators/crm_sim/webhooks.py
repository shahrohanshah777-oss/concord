"""Webhook events and their v3 signature."""

import base64
import hashlib
import hmac
import json
import time
from typing import Any

import httpx

from simulators.crm_sim.store import Deal
from simulators.shared.faults import FaultInjector, Faults, Rate

PORTAL_ID = 4_242_424
APP_ID = 1_160_452
SUBSCRIPTION_IDS = {"deal.creation": 25, "deal.propertyChange": 26, "deal.deletion": 27}

MAX_BATCH = 100
MAX_RETRIES = 10
TIMEOUT_SECONDS = 5


class CrmFaults(Faults):
    # HubSpot says an eventId isn't guaranteed to be unique. This reuses the previous one.
    reuse_event_id_rate: Rate = 0


class EventFactory:
    def __init__(self, faults: FaultInjector[CrmFaults]) -> None:
        self._faults = faults
        self._last_id = 0

    def build(self, kind: str, deal: Deal, *, by_user: bool, **details: str) -> dict[str, Any]:
        reuse = self._last_id and self._faults.happens(self._faults.active.reuse_event_id_rate)
        if not reuse:
            self._last_id = self._faults.random.randrange(1, 2**32)
        return {
            "eventId": self._last_id,
            "subscriptionId": SUBSCRIPTION_IDS[kind],
            "portalId": PORTAL_ID,
            "appId": APP_ID,
            "occurredAt": time.time_ns() // 1_000_000,
            "subscriptionType": kind,
            "attemptNumber": 0,
            "objectId": int(deal.id),
            "changeSource": "CRM_UI" if by_user else "INTEGRATION",
            **details,
        }


def sign(secret: str, method: str, url: str, body: bytes, timestamp: str) -> str:
    message = method.encode() + url.encode() + body + timestamp.encode()
    return base64.b64encode(hmac.digest(secret.encode(), message, hashlib.sha256)).decode()


class WebhookSender:
    def __init__(self, http: httpx.AsyncClient, url: str, secret: str) -> None:
        self._http = http
        self._url = url
        self._secret = secret

    async def __call__(self, events: list[dict[str, Any]], attempt: int) -> bool:
        body = json.dumps([event | {"attemptNumber": attempt} for event in events]).encode()
        timestamp = str(time.time_ns() // 1_000_000)
        headers = {
            "Content-Type": "application/json",
            "X-HubSpot-Request-Timestamp": timestamp,
            "X-HubSpot-Signature-v3": sign(self._secret, "POST", self._url, body, timestamp),
        }
        try:
            response = await self._http.post(
                self._url, content=body, headers=headers, timeout=TIMEOUT_SECONDS
            )
        except httpx.TransportError:
            return False
        return response.is_success
