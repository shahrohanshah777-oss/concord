from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from fastapi import Response

from simulators.lists_sim.app import ITEMS, LIST, SUBSCRIPTIONS
from tests.unit.simulators.conftest import WEBHOOK_URL, Simulator


async def create(lists: Simulator, **fields: Any) -> dict[str, Any]:
    response = await lists.api.post(ITEMS, json={"fields": {"Title": "12 Elm St"} | fields})
    assert response.status_code == 201, response.text
    item: dict[str, Any] = response.json()
    return item


async def get(lists: Simulator, item_id: str) -> dict[str, Any]:
    item: dict[str, Any] = (
        await lists.api.get(f"{ITEMS}/{item_id}", params={"expand": "fields"})
    ).json()
    return item


async def subscribe(lists: Simulator, **changes: Any) -> httpx.Response:
    body = {
        "changeType": "updated",
        "notificationUrl": WEBHOOK_URL,
        "resource": LIST,
        "expirationDateTime": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "clientState": "shared-secret",
    }
    return await lists.api.post(SUBSCRIPTIONS, json=body | changes)


async def test_an_item_can_be_created_read_updated_and_deleted(lists: Simulator) -> None:
    item_id = (await create(lists, AskingPrice=500000))["id"]

    patched = await lists.api.patch(f"{ITEMS}/{item_id}/fields", json={"Stage": "Listed"})
    assert patched.json() == {"Title": "12 Elm St", "AskingPrice": 500000, "Stage": "Listed"}
    assert (await get(lists, item_id))["fields"] == patched.json()
    assert "fields" not in (await lists.api.get(f"{ITEMS}/{item_id}")).json()

    assert (await lists.api.delete(f"{ITEMS}/{item_id}")).status_code == 204
    assert (await lists.api.get(f"{ITEMS}/{item_id}")).status_code == 404


@pytest.mark.parametrize(
    "fields",
    [{"Colour": "red"}, {"AskingPrice": "1"}, {"Stage": "listed"}, {"InspectionDate": "soon"}],
)
async def test_invalid_values_are_refused(lists: Simulator, fields: dict[str, str]) -> None:
    response = await lists.api.post(ITEMS, json={"fields": fields})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalidRequest"


async def test_a_stale_etag_is_refused_and_changes_nothing(lists: Simulator) -> None:
    item = await create(lists)
    url, headers = f"{ITEMS}/{item['id']}/fields", {"If-Match": item["eTag"]}

    first = await lists.api.patch(url, json={"City": "Austin"}, headers=headers)
    second = await lists.api.patch(url, json={"City": "Dallas"}, headers=headers)

    assert (first.status_code, second.status_code) == (200, 412)
    assert (await get(lists, item["id"]))["fields"]["City"] == "Austin"


async def test_a_conflict_means_someone_really_saved_the_item(lists: Simulator) -> None:
    item = await create(lists)
    await lists.faults(conflict_rate=1)

    response = await lists.api.patch(
        f"{ITEMS}/{item['id']}/fields", json={"City": "x"}, headers={"If-Match": item["eTag"]}
    )

    assert response.status_code == 412
    current = await get(lists, item["id"])
    assert current["eTag"] != item["eTag"]
    assert "user" in current["lastModifiedBy"]


async def test_items_can_be_found_by_a_column(lists: Simulator) -> None:
    wanted = await create(lists, ConcordDealId="it's 1")
    await create(lists, ConcordDealId="2")

    params = {"$filter": "fields/ConcordDealId eq 'it''s 1'"}
    found = (await lists.api.get(ITEMS, params=params)).json()["value"]

    assert [item["id"] for item in found] == [wanted["id"]]


async def test_paging_survives_a_deletion_between_pages(lists: Simulator) -> None:
    ids = [(await create(lists))["id"] for _ in range(5)]

    page = (await lists.api.get(ITEMS, params={"$top": 2, "expand": "fields"})).json()
    await lists.api.delete(f"{ITEMS}/{ids[1]}")
    seen = page["value"]
    while link := page.get("@odata.nextLink"):
        page = (await lists.api.get(link)).json()
        seen += page["value"]

    assert [item["id"] for item in seen] == ids
    assert all("fields" in item for item in seen)


async def test_delta_returns_each_change_once_with_its_latest_state(lists: Simulator) -> None:
    kept, edited, deleted = [(await create(lists))["id"] for _ in range(3)]
    everything = (await lists.api.get(f"{ITEMS}/delta", params={"expand": "fields"})).json()
    assert [item["id"] for item in everything["value"]] == [kept, edited, deleted]

    for city in ("Austin", "Dallas"):
        await lists.api.patch(f"{ITEMS}/{edited}/fields", json={"City": city})
    await lists.api.delete(f"{ITEMS}/{deleted}")
    changes = (await lists.api.get(everything["@odata.deltaLink"])).json()

    assert [item["id"] for item in changes["value"]] == [edited, deleted]
    assert changes["value"][0]["fields"]["City"] == "Dallas"
    assert changes["value"][1]["deleted"] == {"state": "deleted"}
    nothing = (await lists.api.get(changes["@odata.deltaLink"])).json()
    assert nothing["value"] == []


async def test_delta_pages_end_with_a_delta_link(lists: Simulator) -> None:
    ids = [(await create(lists))["id"] for _ in range(3)]

    first = (await lists.api.get(f"{ITEMS}/delta", params={"$top": 2})).json()
    last = (await lists.api.get(first["@odata.nextLink"])).json()

    assert [item["id"] for item in first["value"] + last["value"]] == ids
    assert "@odata.deltaLink" not in first
    assert "@odata.nextLink" not in last


async def test_an_expired_delta_token_says_where_to_start_again(lists: Simulator) -> None:
    item = await create(lists)
    link = (await lists.api.get(f"{ITEMS}/delta")).json()["@odata.deltaLink"]
    await lists.api.post("/_chaos/expire-tokens")

    expired = await lists.api.get(link)

    assert expired.status_code == 410
    assert expired.json()["error"]["code"] == "resyncChangesApplyDifferences"
    fresh = (await lists.api.get(expired.headers["location"])).json()
    assert [found["id"] for found in fresh["value"]] == [item["id"]]


async def test_a_notification_carries_the_client_state_but_not_the_item(lists: Simulator) -> None:
    subscription = (await subscribe(lists)).json()
    await create(lists)

    ((notification,),) = [batch["value"] for batch in await lists.webhooks()]

    assert notification["subscriptionId"] == subscription["id"]
    assert notification["clientState"] == "shared-secret"
    assert notification["resource"] == LIST
    assert "resourceData" not in notification


@pytest.mark.parametrize(
    "answer",
    [
        lambda token: Response(token, status_code=202, media_type="text/plain"),
        lambda token: Response(token, media_type="application/json"),
        lambda token: Response(quote(token), media_type="text/plain"),
    ],
    ids=["wrong status", "wrong content type", "token still encoded"],
)
async def test_a_failed_handshake_creates_no_subscription(lists: Simulator, answer: Any) -> None:
    lists.receiver.answer_handshake = answer

    assert (await subscribe(lists)).status_code == 400
    assert (await lists.api.get(SUBSCRIPTIONS)).json()["value"] == []


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"changeType": "created"}, 400),
        ({"resource": "sites/other/lists/other"}, 400),
        ({"clientState": "x" * 129}, 400),
        ({"expirationDateTime": (datetime.now(UTC) + timedelta(days=30)).isoformat()}, 400),
    ],
)
async def test_unsupported_subscriptions_are_refused(
    lists: Simulator, changes: dict[str, str], status: int
) -> None:
    assert (await subscribe(lists, **changes)).status_code == status


async def test_listing_subscriptions_does_not_reveal_the_client_state(lists: Simulator) -> None:
    created = (await subscribe(lists)).json()

    (listed,) = (await lists.api.get(SUBSCRIPTIONS)).json()["value"]

    assert listed == created | {"clientState": None}


async def test_a_second_identical_subscription_is_a_conflict(lists: Simulator) -> None:
    assert (await subscribe(lists)).status_code == 201
    assert (await subscribe(lists)).status_code == 409


async def test_a_short_lifetime_is_raised_to_45_minutes(lists: Simulator) -> None:
    soon = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()

    subscription = (await subscribe(lists, expirationDateTime=soon)).json()

    expires = datetime.fromisoformat(subscription["expirationDateTime"])
    assert expires - datetime.now(UTC) > timedelta(minutes=44)


async def test_an_expired_subscription_is_gone_and_cannot_be_renewed(lists: Simulator) -> None:
    url = f"{SUBSCRIPTIONS}/{(await subscribe(lists)).json()['id']}"
    later = {"expirationDateTime": (datetime.now(UTC) + timedelta(days=2)).isoformat()}
    assert (await lists.api.patch(url, json=later)).status_code == 200

    await lists.api.post("/_chaos/expire-subscriptions")
    await create(lists)

    assert (await lists.api.patch(url, json=later)).status_code == 404
    assert await lists.webhooks() == []


async def test_throttling_says_when_to_retry(lists: Simulator) -> None:
    await lists.faults(throttle_seconds=60)

    response = await lists.api.get(ITEMS)

    assert response.status_code == 429
    assert 58 <= int(response.headers["retry-after"]) <= 60


async def test_a_refused_notification_is_sent_again(lists: Simulator) -> None:
    lists.receiver.statuses = [503]
    await subscribe(lists)
    await create(lists)

    first, second = await lists.webhooks()

    assert first == second


async def test_requests_cost_the_documented_resource_units(lists: Simulator) -> None:
    item = await create(lists)  # 2 units
    for _ in range(622):
        assert (await lists.api.get(ITEMS)).status_code == 200  # 2 units each
    for _ in range(4):  # 1 unit each, which makes 1,250
        assert (await lists.api.get(f"{ITEMS}/{item['id']}")).status_code == 200

    response = await lists.api.get(f"{ITEMS}/{item['id']}")

    assert response.status_code == 429
    assert 0 < int(response.headers["retry-after"]) <= 60


async def test_a_stale_read_returns_the_item_as_it_was_before_its_last_change(
    lists: Simulator,
) -> None:
    item = await create(lists, City="Before")
    await lists.api.patch(f"{ITEMS}/{item['id']}/fields", json={"City": "After"})
    await lists.faults(stale_read_rate=1)

    assert (await get(lists, item["id"]))["fields"]["City"] == "Before"


async def test_people_can_delete_items(lists: Simulator) -> None:
    item = await create(lists)

    response = await lists.api.post(
        "/_chaos/human-edits", json={"edits": [{"id": item["id"], "delete": True}]}
    )

    assert response.status_code == 200, response.text
    assert (await lists.api.get(f"{ITEMS}/{item['id']}")).status_code == 404
