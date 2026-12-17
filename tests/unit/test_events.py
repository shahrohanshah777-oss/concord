import json
from collections.abc import Callable
from typing import Any

import pytest
from pydantic import SecretStr

from concord.db.schema import JobKind
from concord.ingress.events import Batch, parse_crm, parse_lists, parse_wordpress
from concord.ingress.verification import RejectedError

STATE = SecretStr("the-client-state")


def crm_event(**changes: Any) -> dict[str, Any]:
    return {
        "eventId": 1,
        "subscriptionType": "deal.propertyChange",
        "occurredAt": 1_800_000_000_000,
        "objectId": 7,
        "propertyName": "amount",
        "propertyValue": "5",
        "attemptNumber": 0,
    } | changes


def notification(**changes: Any) -> dict[str, Any]:
    return {
        "id": "n1",
        "subscriptionId": "s1",
        "clientState": "the-client-state",
        "resource": "sites/a/lists/b",
    } | changes


def crm_keys(*events: object) -> list[str]:
    return [event.dedup_key for event in parse_crm(json.dumps(events).encode()).events]


def lists_keys(*notifications: object) -> list[str]:
    body = json.dumps({"value": notifications}).encode()
    return [event.dedup_key for event in parse_lists(body, STATE).events]


def test_a_retried_crm_event_keeps_its_key() -> None:
    first, retry = crm_keys(crm_event(), crm_event(attemptNumber=3))

    assert first == retry


@pytest.mark.parametrize(
    "change", [{"objectId": 8}, {"occurredAt": 1_800_000_000_001}, {"propertyName": "dealstage"}]
)
def test_crm_events_that_share_an_event_id_stay_separate(change: dict[str, Any]) -> None:
    first, second = crm_keys(crm_event(), crm_event(**change))

    assert first != second


def test_crm_events_we_cannot_use_do_not_block_the_others() -> None:
    contact = crm_event(subscriptionType="contact.creation")
    broken = {"subscriptionType": "deal.creation"}

    batch = parse_crm(json.dumps([contact, crm_event(), broken, "?"]).encode())

    assert [(event.kind, event.resource_id) for event in batch.events] == [
        (JobKind.SYNC_RECORD, "7")
    ]
    assert batch.ignored == 3


def test_a_list_notification_asks_for_the_changes_of_the_whole_list() -> None:
    batch = parse_lists(json.dumps({"value": [notification()]}).encode(), STATE)

    (event,) = batch.events
    assert (event.kind, event.resource_id) == (JobKind.PULL_CHANGES, "sites/a/lists/b")


def test_the_client_state_is_never_stored() -> None:
    (event,) = parse_lists(json.dumps({"value": [notification()]}).encode(), STATE).events

    assert "the-client-state" not in json.dumps(event.payload)


def test_one_notification_with_a_wrong_client_state_refuses_them_all() -> None:
    body = json.dumps({"value": [notification(), notification(clientState="guess")]}).encode()

    with pytest.raises(RejectedError, match="bad_client_state"):
        parse_lists(body, STATE)


def test_notifications_are_recognised_by_their_id() -> None:
    first, again, other = lists_keys(notification(), notification(), notification(id="n2"))

    assert first == again
    assert first != other


def test_notifications_without_an_id_are_never_taken_for_duplicates() -> None:
    first, second = lists_keys(notification(id=None), notification(id=None))

    assert first != second


def test_a_wordpress_webhook_uses_its_own_event_id() -> None:
    body = {"event_id": "6f1c1c0e-58e2-4c3e-9f7d-2f6a0c2f5b11", "event": "property.updated"}

    (event,) = parse_wordpress(json.dumps(body | {"post_id": 12}).encode()).events

    assert event.dedup_key == body["event_id"]
    assert (event.kind, event.resource_id) == (JobKind.SYNC_RECORD, "12")


def test_the_plugins_connection_test_is_accepted_but_has_nothing_to_store() -> None:
    assert parse_wordpress(b'{"event":"ping"}') == Batch([])


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{",
        b"\xff\xfe",
        b"null",
        b"3",
        b'{"value": 1}',
        b'{"value": [1]}',
        b"[NaN]",
        pytest.param(b"[" * 100_000, id="nested too deeply"),
    ],
)
def test_malformed_bodies_are_refused_not_crashed_on(body: bytes) -> None:
    readers: list[Callable[[], Batch]] = [
        lambda: parse_lists(body, STATE),
        lambda: parse_wordpress(body),
    ]
    if body not in (b'{"value": 1}', b'{"value": [1]}'):
        readers.append(lambda: parse_crm(body))

    for read in readers:
        with pytest.raises(RejectedError, match="malformed") as rejection:
            read()
        assert rejection.value.status == 400


def test_characters_postgres_cannot_store_are_removed() -> None:
    body = rb'[{"subscriptionType": "deal.creation", "objectId": 1, "x": "a\u0000b\ud800"}]'

    (event,) = parse_crm(body).events

    assert event.payload["x"] == "ab?"
