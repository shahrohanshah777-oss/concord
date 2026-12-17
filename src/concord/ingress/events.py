"""Turns each system's webhook body into events that Concord can store and work on."""

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Literal, NoReturn
from uuid import UUID, uuid4

from pydantic import BaseModel, SecretStr, ValidationError

from concord.db.schema import JobKind
from concord.ingress.verification import RejectedError, verify_client_state


@dataclass(frozen=True)
class WebhookEvent:
    dedup_key: str
    kind: JobKind
    resource_id: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class Batch:
    events: list[WebhookEvent]
    # Events we can't use. They are skipped, so that one of them can't block the rest of the batch.
    ignored: int = 0


class WordPressWebhook(BaseModel):
    """Our own format, sent by the concord-sync plugin."""

    event_id: UUID
    event: Literal["property.updated", "property.deleted"]
    post_id: int


def parse_crm(body: bytes) -> Batch:
    received = _parse(body)
    if not isinstance(received, list):
        raise RejectedError(400, "malformed")
    events = []
    for event in received:
        if not _is_deal_event(event):
            continue
        # eventId isn't unique, so every field counts. Only attemptNumber changes on a retry.
        identity = {name: value for name, value in event.items() if name != "attemptNumber"}
        events.append(
            WebhookEvent(_hash(identity), JobKind.SYNC_RECORD, str(event["objectId"]), event)
        )
    return Batch(events, ignored=len(received) - len(events))


def parse_lists(body: bytes, client_state: SecretStr) -> Batch:
    received = _parse(body)
    notifications = received.get("value") if isinstance(received, dict) else None
    if not isinstance(notifications, list):
        raise RejectedError(400, "malformed")
    events = []
    for notification in notifications:
        if not isinstance(notification, dict):
            raise RejectedError(400, "malformed")
        verify_client_state(notification.pop("clientState", None), client_state)
        if not isinstance(notification.get("resource"), str):
            continue
        # The id is optional. Without one we can't recognise a repeat, so we process it again:
        # that costs one request, while dropping a real change would lose an update.
        identity = [notification.get("subscriptionId"), notification.get("id") or uuid4().hex]
        events.append(
            WebhookEvent(
                _hash(identity), JobKind.PULL_CHANGES, notification["resource"], notification
            )
        )
    return Batch(events, ignored=len(notifications) - len(events))


def parse_wordpress(body: bytes) -> Batch:
    received = _parse(body)
    if received == {"event": "ping"}:
        return Batch([])  # the plugin's connection test: the signature was right, nothing to store
    try:
        webhook = WordPressWebhook.model_validate(received)
    except ValidationError as error:
        raise RejectedError(400, "malformed") from error
    return Batch(
        [WebhookEvent(str(webhook.event_id), JobKind.SYNC_RECORD, str(webhook.post_id), received)]
    )


def _is_deal_event(event: object) -> bool:
    return (
        isinstance(event, dict)
        and isinstance(event.get("objectId"), int)
        and str(event.get("subscriptionType", "")).startswith("deal.")
    )


def _parse(body: bytes) -> Any:
    try:
        return _storable(json.loads(body, parse_constant=_refuse))
    except (ValueError, RecursionError) as error:
        raise RejectedError(400, "malformed") from error


def _refuse(constant: str) -> NoReturn:
    raise ValueError(f"{constant} is not valid JSON")


def _storable(value: Any) -> Any:
    """Remove the characters that JSON allows but Postgres can't store: NUL and lone surrogates."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode()
    if isinstance(value, list):
        return [_storable(item) for item in value]
    if isinstance(value, dict):
        return {_storable(name): _storable(item) for name, item in value.items()}
    return value


def _hash(identity: object) -> str:
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
