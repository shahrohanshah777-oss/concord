"""Change notifications: subscribing, the validation handshake, expiry and delivery."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import uuid4

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from simulators.lists_sim.store import ListsFaults, timestamp
from simulators.shared.courier import Courier

TENANT_ID = "84bd8158-6d4d-4958-8b9f-9d6445542f95"

MAX_LIFETIME = timedelta(minutes=42_300)
MIN_LIFETIME = timedelta(minutes=45)
VALIDATION_TIMEOUT_SECONDS = 10
FIRST_TIMEOUT_SECONDS = 3
RETRY_TIMEOUT_SECONDS = 10

MAX_BATCH = 100
MAX_RETRIES = 10


class NewSubscription(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changeType: Literal["updated"]  # the only type that lists support
    notificationUrl: str
    resource: str
    expirationDateTime: AwareDatetime
    clientState: Annotated[str, Field(max_length=128)] | None = None


class Renewal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expirationDateTime: AwareDatetime


@dataclass
class Subscription:
    id: str
    resource: str
    url: str
    client_state: str | None
    expires: datetime

    def render(self, *, created: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "resource": self.resource,
            "changeType": "updated",
            "clientState": self.client_state if created else None,
            "notificationUrl": self.url,
            "expirationDateTime": timestamp(self.expires),
        }


@dataclass(frozen=True)
class Notification:
    url: str
    body: dict[str, Any]


class SubscriptionError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class Subscriptions:
    def __init__(self, http: httpx.AsyncClient, resource: str) -> None:
        self._http = http
        self._resource = resource
        self._by_id: dict[str, Subscription] = {}

    def active(self) -> list[Subscription]:
        """Graph deletes a subscription once it expires, so looking also cleans up."""
        now = datetime.now(UTC)
        self._by_id = {k: s for k, s in self._by_id.items() if s.expires > now}
        return list(self._by_id.values())

    def get(self, subscription_id: str) -> Subscription:
        self.active()
        if subscription_id not in self._by_id:
            raise SubscriptionError(404, "ResourceNotFound", "The subscription does not exist.")
        return self._by_id[subscription_id]

    async def create(self, wanted: NewSubscription) -> Subscription:
        resource = wanted.resource.strip("/")
        if resource != self._resource:
            raise SubscriptionError(400, "ExtensionError", f"Unknown resource '{resource}'.")
        self._refuse_duplicate(resource, wanted.notificationUrl)
        expires = _lifetime(wanted.expirationDateTime)
        await self._validate(wanted.notificationUrl)
        self._refuse_duplicate(resource, wanted.notificationUrl)  # one may have appeared meanwhile
        subscription = Subscription(
            str(uuid4()), resource, wanted.notificationUrl, wanted.clientState, expires
        )
        self._by_id[subscription.id] = subscription
        return subscription

    def renew(self, subscription_id: str, until: datetime) -> Subscription:
        subscription = self.get(subscription_id)
        subscription.expires = _lifetime(until)
        return subscription

    def delete(self, subscription_id: str) -> None:
        del self._by_id[self.get(subscription_id).id]

    def clear(self) -> None:
        self._by_id.clear()

    def notify(self, courier: Courier[Notification, ListsFaults]) -> None:
        """Tell every subscriber that the list changed, but not which item did."""
        for subscription in self.active():
            body = {
                "id": uuid4().hex,
                "subscriptionId": subscription.id,
                "subscriptionExpirationDateTime": timestamp(subscription.expires),
                "clientState": subscription.client_state,
                "changeType": "updated",
                "resource": subscription.resource,
                "tenantId": TENANT_ID,
            }
            courier.publish(Notification(subscription.url, body))

    def _refuse_duplicate(self, resource: str, url: str) -> None:
        for existing in self.active():
            if (existing.resource, existing.url) == (resource, url):
                message = f"Subscription Id {existing.id} already exists for the combination."
                raise SubscriptionError(409, "ExtensionError", message)

    async def _validate(self, url: str) -> None:
        # The token holds characters that need URL encoding, to catch receivers that echo it raw.
        token = f"Validation: Testing client application reachability + {uuid4()}"
        try:
            response = await self._http.post(
                url,
                params={"validationToken": token},
                headers={"Content-Type": "text/plain; charset=utf-8"},
                timeout=VALIDATION_TIMEOUT_SECONDS,
            )
        except (httpx.TransportError, httpx.InvalidURL) as problem:
            raise _validation_failed(f"{type(problem).__name__}") from problem
        if response.status_code != 200:
            raise _validation_failed(f"the endpoint answered {response.status_code}")
        if not response.headers.get("content-type", "").startswith("text/plain"):
            raise _validation_failed("the response was not text/plain")
        if response.text != token:
            raise _validation_failed("the response did not contain the decoded token")


async def deliver(http: httpx.AsyncClient, batch: list[Notification], attempt: int) -> bool:
    timeout = RETRY_TIMEOUT_SECONDS if attempt else FIRST_TIMEOUT_SECONDS
    accepted = True
    for url in dict.fromkeys(notification.url for notification in batch):
        value = [notification.body for notification in batch if notification.url == url]
        try:
            response = await http.post(url, json={"value": value}, timeout=timeout)
            accepted &= response.is_success
        except httpx.TransportError:
            accepted = False
    return accepted


def _lifetime(until: datetime) -> datetime:
    now = datetime.now(UTC)
    if until <= now or until > now + MAX_LIFETIME:
        message = f"expirationDateTime must be within the next {MAX_LIFETIME}."
        raise SubscriptionError(400, "InvalidRequest", message)
    return max(until, now + MIN_LIFETIME)


def _validation_failed(reason: str) -> SubscriptionError:
    message = f"Subscription validation request failed: {reason}."
    return SubscriptionError(400, "ValidationError", message)
