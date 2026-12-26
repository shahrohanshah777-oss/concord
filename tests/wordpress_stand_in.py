"""Stands in for WordPress with the concord-sync plugin, so that most tests need no PHP.

It implements the part of docs/decisions/0007 that the workers use, and passes the same contract
tests as the real plugin. Unlike the plugin, it sends a webhook for Concord's own writes as well,
because that is the hardest case for us.
"""

import hashlib
import hmac
import json
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from random import Random
from typing import Any
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import SecretStr

from concord.adapters.wordpress import API, NOT_FOUND, sign_request
from concord.ingress.verification import sign_wordpress

OWNED = {"public_description": "", "photo_urls": []}
SYNCED = {"address", "asking_price", "stage", "published"}


@dataclass
class Post:
    post_id: int
    deal_id: str
    fields: dict[str, Any]
    version: int
    # The guardrail's verdict, and the copy visitors see: like the plugin, only copy whose verdict
    # has arrived and doesn't block it (docs/decisions/0016).
    listing_check: dict[str, Any] | None = None
    shown_description: str = ""

    def apply_check(self) -> None:
        check, text = self.listing_check, self.fields["public_description"]
        if check is None or check["state"] != "done":
            return
        if check["description_sha256"] == hashlib.sha256(text.encode()).hexdigest():
            self.shown_description = "" if check["outcome"] == "block" else text

    def render(self) -> dict[str, Any]:
        return {
            "post_id": self.post_id,
            "deal_id": self.deal_id,
            "version": self.version,
            "fields": self.fields,
        }


@dataclass
class WordPress:
    secret: SecretStr
    concord: httpx.AsyncClient
    posts: dict[int, Post] = field(default_factory=dict)
    # Every request that passed the signature check: method, path and body.
    requests: list[tuple[str, str, str]] = field(default_factory=list)
    # Statuses to answer next, before doing anything, with this message.
    failures: deque[int] = field(default_factory=deque)
    failure_message: str = "injected failure"
    # How many of the next writes to carry out and then answer as if the response got lost.
    lost_responses: int = 0
    retry_after: int | None = None
    largest_page: int = 100
    _loses: Callable[[], bool] = lambda: False
    # Random faults, like the simulators': the share of requests that fail before doing
    # anything, and of writes whose response gets lost.
    error_rate: float = 0
    lose_response_rate: float = 0
    _random: Random = field(default_factory=Random)
    _answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    _next_id: int = 1

    def post_for(self, deal_id: str) -> Post | None:
        return next((post for post in self.posts.values() if post.deal_id == deal_id), None)

    def lose_webhooks(self, rate: float, seed: int = 0) -> None:
        random = Random(seed)  # noqa: S311  # repeatable on purpose
        self._loses = lambda: random.random() < rate

    def fail_randomly(self, error_rate: float, lose_response_rate: float, seed: int = 0) -> None:
        self.error_rate, self.lose_response_rate = error_rate, lose_response_rate
        self._random = Random(seed)  # noqa: S311  # repeatable on purpose

    def happens(self, rate: float) -> bool:
        return rate > 0 and self._random.random() < rate

    async def edit(self, post_id: int, **changes: Any) -> None:
        """A person saves the post in wp-admin."""
        post = self.posts[post_id]
        post.fields = post.fields | changes
        await self._saved(post, "property.updated")

    async def delete(self, post_id: int) -> None:
        await self._saved(self.posts.pop(post_id), "property.deleted")

    async def _saved(self, post: Post, event: str) -> None:
        post.version = max(post.version + 1, int(time.time() * 1000))
        if self._loses():
            return
        body = json.dumps({"event_id": str(uuid4()), "event": event, "post_id": post.post_id})
        timestamp = str(int(time.time()))
        signature = sign_wordpress(self.secret, timestamp, body.encode())
        headers = {"X-Concord-Timestamp": timestamp, "X-Concord-Signature": signature}
        response = await self.concord.post("/webhooks/wordpress", content=body, headers=headers)
        assert response.status_code == 202, response.text

    async def upsert(self, deal_id: str, body: dict[str, Any], key: str) -> dict[str, Any]:
        if key in self._answers:
            return self._answers[key]
        post = self.post_for(deal_id)
        if post is None:
            post = Post(self._next_id, deal_id, OWNED | body["on_create"], version=0)
            self.posts[post.post_id] = post
            self._next_id += 1
        post.fields = post.fields | body["fields"]
        if "listing_check" in body:
            post.listing_check = body["listing_check"]
        post.apply_check()
        await self._saved(post, "property.updated")
        self._answers[key] = {"post_id": post.post_id}
        return self._answers[key]


def create_wordpress(site: WordPress) -> FastAPI:
    app = FastAPI()

    def error(status: int, message: str, code: str = "concord_error") -> Response:
        headers = {} if site.retry_after is None else {"Retry-After": str(site.retry_after)}
        return JSONResponse({"code": code, "message": message}, status, headers)

    async def rejection(request: Request) -> Response | None:
        body = await request.body()
        timestamp = request.headers.get("x-concord-timestamp", "0")
        expected = sign_request(
            site.secret,
            timestamp=timestamp,
            method=request.method,
            target=request.url.path + (f"?{request.url.query}" if request.url.query else ""),
            key=request.headers.get("idempotency-key", ""),
            body=body,
        )
        signature = request.headers.get("x-concord-signature", "")
        if not hmac.compare_digest(signature, expected) or abs(time.time() - int(timestamp)) > 300:
            return error(401, "bad signature")
        site.requests.append((request.method, request.url.path, body.decode()))
        if site.failures:
            return error(site.failures.popleft(), site.failure_message)
        if site.happens(site.error_rate):
            return error(503, "injected failure")
        return None

    @app.get(API + "/posts/{post_id}", response_model=None)
    async def get_post(post_id: int, request: Request) -> Any:
        if refused := await rejection(request):
            return refused
        post = site.posts.get(post_id)
        return post.render() if post else error(404, "no such post", NOT_FOUND)

    @app.get(API + "/properties", response_model=None)
    async def list_properties(request: Request, limit: int, after: int) -> Any:
        if refused := await rejection(request):
            return refused
        limit = min(limit, site.largest_page)
        page = [post for post in site.posts.values() if post.post_id > after][:limit]
        next_page = page[-1].post_id if len(page) == limit else None
        return {"properties": [post.render() for post in page], "next": next_page}

    @app.put(API + "/properties/{deal_id}", response_model=None)
    async def put_property(deal_id: str, request: Request) -> Any:
        if refused := await rejection(request):
            return refused
        body, key = await request.json(), request.headers.get("idempotency-key")
        if not key:
            return error(400, "Idempotency-Key is required")
        if set(body["fields"]) != SYNCED or not set(body["on_create"]) <= set(OWNED):
            return error(400, "unexpected fields")
        if not set(body) <= {"fields", "on_create", "listing_check"}:
            return error(400, "unexpected keys")
        answer = await site.upsert(deal_id, body, key)
        if site.lost_responses or site.happens(site.lose_response_rate):
            site.lost_responses = max(0, site.lost_responses - 1)
            return error(504, "gateway timeout")
        return answer

    return app
