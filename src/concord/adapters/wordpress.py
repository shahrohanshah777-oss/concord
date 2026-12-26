"""The REST API of our own WordPress plugin, concord-sync."""

import hashlib
import hmac
import json
import time
from typing import Any
from uuid import UUID

import httpx
from pydantic import SecretStr

from concord.adapters.base import Page, RetryableError, Snapshot, to_uuid
from concord.adapters.gateway import Gateway
from concord.models import LISTING_CHECK, Fields

API = "/wp-json/concord/v1"
NOT_FOUND = "concord_not_found"
PAGE_SIZE = 100  # the most that the plugin allows

# How long to wait before trying again while the plugin is switched off.
PLUGIN_MISSING_PAUSE_SECONDS = 60


def sign_request(
    secret: SecretStr, *, timestamp: str, method: str, target: str, key: str, body: bytes
) -> str:
    """Covers the whole request, so no part of it can be exchanged.

    `target` is the path with the query string. Neither it nor a header can contain a line break,
    so two different requests never have the same message.
    """
    message = "\n".join([timestamp, method, target, key, ""]).encode() + body
    digest = hmac.new(secret.get_secret_value().encode(), message, hashlib.sha256)
    return f"sha256={digest.hexdigest()}"


def encode(body: Any) -> bytes:
    """The same body always gives the same bytes, whatever order its keys were added in.

    The plugin recognises a retry by a hash of the bytes. A retry from a restarted worker builds
    dictionaries from sets in another order, because each process seeds string hashing anew.
    """
    return json.dumps(body, sort_keys=True).encode()


class WordPressAdapter:
    def __init__(self, gateway: Gateway, base_url: str, secret: SecretStr) -> None:
        self._gateway = gateway
        self._base_url = base_url.rstrip("/")
        self._secret = secret

    async def fetch(self, external_id: str) -> Snapshot | None:
        response = await self._send("GET", f"/posts/{external_id}")
        if response.status_code == 404:
            return None
        return _snapshot(response.json())

    async def list_page(self, page: str | None) -> Page:
        body = (await self._send("GET", f"/properties?limit={PAGE_SIZE}&after={page or 0}")).json()
        next_page = None if body["next"] is None else str(body["next"])
        return Page([_snapshot(post) for post in body["properties"]], next_page)

    async def write(
        self, deal_id: UUID, external_id: str | None, fields: Fields, owned: Fields, key: str
    ) -> str:
        # The plugin finds the post by deal_id, and creates it if it isn't there.
        synced = {k: v for k, v in fields.items() if k != LISTING_CHECK}
        body: dict[str, Any] = {"fields": synced, "on_create": owned}
        if LISTING_CHECK in fields:
            body[LISTING_CHECK] = fields[LISTING_CHECK]
        response = await self._send("PUT", f"/properties/{deal_id}", body, key)
        return str(response.json()["post_id"])

    async def _send(
        self, method: str, path: str, body: Any = None, key: str = ""
    ) -> httpx.Response:
        url = httpx.URL(self._base_url + API + path)
        content = b"" if body is None else encode(body)
        timestamp = str(int(time.time()))
        signature = sign_request(
            self._secret,
            timestamp=timestamp,
            method=method,
            target=url.raw_path.decode(),
            key=key,
            body=content,
        )
        headers = {
            "Content-Type": "application/json",
            "X-Concord-Timestamp": timestamp,
            "X-Concord-Signature": signature,
        }
        if key:
            headers["Idempotency-Key"] = key
        request = httpx.Request(method, url, content=content, headers=headers)
        response = await self._gateway.send(request, expected=frozenset({404}))
        if response.status_code == 404 and not _is_from_plugin(response):
            # Taking this for a deleted post would make us recreate every post we ask about.
            raise RetryableError(
                "the concord-sync plugin isn't answering; is it active?",
                404,
                counts=False,
                retry_after=PLUGIN_MISSING_PAUSE_SECONDS,
            )
        return response


def _snapshot(post: Any) -> Snapshot:
    return Snapshot(
        external_id=str(post["post_id"]),
        version=post["version"],
        deal_id=to_uuid(post["deal_id"]),
        fields=post["fields"],
    )


def _is_from_plugin(response: httpx.Response) -> bool:
    """WordPress itself also answers 404, for example while the plugin is switched off."""
    try:
        error = response.json()
    except ValueError:
        return False
    return isinstance(error, dict) and error.get("code") == NOT_FOUND
