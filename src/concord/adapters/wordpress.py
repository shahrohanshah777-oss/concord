"""The REST API of our own WordPress plugin, concord-sync."""

import hashlib
import hmac
import json
import time
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr

from concord.adapters.base import Snapshot, to_uuid
from concord.adapters.gateway import Gateway
from concord.models import Fields

API = "/wp-json/concord/v1"


def sign_request(secret: SecretStr, timestamp: str, method: str, path: str, body: bytes) -> str:
    """Covers method and path too, so a signed body can't be sent to another endpoint."""
    message = f"{timestamp}.{method}.{path}.".encode() + body
    digest = hmac.new(secret.get_secret_value().encode(), message, hashlib.sha256)
    return f"sha256={digest.hexdigest()}"


class WordPressAdapter:
    def __init__(self, gateway: Gateway, base_url: str, secret: SecretStr) -> None:
        self._gateway = gateway
        self._base_url = base_url.rstrip("/")
        self._secret = secret

    async def fetch(self, external_id: str) -> Snapshot | None:
        request = self._request("GET", f"{API}/posts/{external_id}")
        response = await self._gateway.send(request, expected=frozenset({404}))
        if response.status_code == 404:
            return None
        post = response.json()
        return Snapshot(
            external_id=str(post["post_id"]),
            version=post["version"],
            deal_id=to_uuid(post["deal_id"]),
            fields=post["fields"],
        )

    async def write(
        self, deal_id: UUID, external_id: str | None, fields: Fields, owned: Fields, key: str
    ) -> str:
        # The plugin finds the post by deal_id, and creates it if it isn't there.
        body = {"fields": fields, "on_create": owned}
        request = self._request("PUT", f"{API}/properties/{deal_id}", body)
        request.headers["Idempotency-Key"] = key
        response = await self._gateway.send(request)
        return str(response.json()["post_id"])

    def _request(self, method: str, path: str, body: Any = None) -> httpx.Request:
        content = b"" if body is None else json.dumps(body).encode()
        timestamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "X-Concord-Timestamp": timestamp,
            "X-Concord-Signature": sign_request(self._secret, timestamp, method, path, content),
        }
        return httpx.Request(method, self._base_url + path, content=content, headers=headers)
