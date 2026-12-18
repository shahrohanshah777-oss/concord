import base64
import hashlib
import hmac
import time
from typing import Any

import pytest

from tests.unit.simulators.conftest import WEBHOOK_URL, Simulator

DEALS = "/crm/v3/objects/deals"


async def create(crm: Simulator, **properties: Any) -> str:
    values = {"dealname": "12 Elm St", "dealstage": "lead"} | properties
    response = await crm.api.post(DEALS, json={"properties": values})
    assert response.status_code == 201, response.text
    deal_id: str = response.json()["id"]
    return deal_id


async def update(crm: Simulator, deal_id: str, **properties: Any) -> None:
    response = await crm.api.patch(f"{DEALS}/{deal_id}", json={"properties": properties})
    assert response.status_code == 200, response.text


async def test_a_deal_can_be_created_read_updated_and_deleted(crm: Simulator) -> None:
    deal_id = await create(crm, amount=500000)
    await update(crm, deal_id, dealstage="listed")

    wanted = {"properties": "dealstage,amount,dd_status"}
    deal = (await crm.api.get(f"{DEALS}/{deal_id}", params=wanted)).json()
    assert deal["archived"] is False
    # Values come back as text, and a property without a value as null.
    assert deal["properties"]["dealstage"] == "listed"
    assert deal["properties"]["amount"] == "500000"
    assert deal["properties"]["dd_status"] is None
    assert deal["properties"]["hs_object_id"] == deal_id

    assert (await crm.api.delete(f"{DEALS}/{deal_id}")).status_code == 204
    missing = await crm.api.get(f"{DEALS}/{deal_id}")
    assert missing.status_code == 404
    assert missing.json()["category"] == "OBJECT_NOT_FOUND"


async def test_only_default_properties_are_returned_unless_asked(crm: Simulator) -> None:
    deal_id = await create(crm, dd_status="passed")

    deal = (await crm.api.get(f"{DEALS}/{deal_id}")).json()

    assert "dealname" in deal["properties"]
    assert "dd_status" not in deal["properties"]


@pytest.mark.parametrize(
    ("properties", "code"),
    [
        ({"colour": "red"}, "PROPERTY_DOESNT_EXIST"),
        ({"dealstage": "Listed"}, "INVALID_OPTION"),
        ({"amount": "half a million"}, "INVALID_NUMBER"),
        ({"hs_object_id": "1"}, "READ_ONLY_VALUE"),
    ],
)
async def test_invalid_values_are_refused_and_change_nothing(
    crm: Simulator, properties: dict[str, str], code: str
) -> None:
    deal_id = await create(crm, amount=1)

    response = await crm.api.patch(
        f"{DEALS}/{deal_id}", json={"properties": {"dealname": "new"} | properties}
    )

    assert response.status_code == 400
    assert [error["code"] for error in response.json()["errors"]] == [code]
    deal = (await crm.api.get(f"{DEALS}/{deal_id}")).json()
    assert deal["properties"]["dealname"] == "12 Elm St"


async def test_a_deal_needs_a_name_and_a_stage(crm: Simulator) -> None:
    response = await crm.api.post(DEALS, json={"properties": {"amount": "1"}})

    assert response.status_code == 400
    assert len(response.json()["errors"]) == 2


async def test_a_unique_property_finds_one_deal_and_refuses_a_second(crm: Simulator) -> None:
    deal_id = await create(crm, concord_deal_id="abc")

    found = await crm.api.get(f"{DEALS}/abc", params={"idProperty": "concord_deal_id"})
    assert found.json()["id"] == deal_id

    values = {"dealname": "x", "dealstage": "lead", "concord_deal_id": "abc"}
    assert (await crm.api.post(DEALS, json={"properties": values})).status_code == 400
    by_name = await crm.api.get(f"{DEALS}/12 Elm St", params={"idProperty": "dealname"})
    assert by_name.status_code == 400


async def test_paging_survives_a_deletion_between_pages(crm: Simulator) -> None:
    ids = [await create(crm) for _ in range(5)]

    first = (await crm.api.get(DEALS, params={"limit": 2})).json()
    await crm.api.delete(f"{DEALS}/{ids[1]}")  # the deal the cursor points at
    second = (await crm.api.get(first["paging"]["next"]["link"])).json()
    third = (await crm.api.get(second["paging"]["next"]["link"])).json()

    seen = [deal["id"] for page in (first, second, third) for deal in page["results"]]
    assert seen == ids
    assert "paging" not in third


async def test_webhooks_say_what_happened(crm: Simulator) -> None:
    deal_id = await create(crm)
    await update(crm, deal_id, amount="5", dealname="12 Elm St")  # the name doesn't change
    await crm.api.delete(f"{DEALS}/{deal_id}")

    events = [event for batch in await crm.webhooks() for event in batch]

    kinds = [event["subscriptionType"] for event in events]
    assert kinds == ["deal.creation", "deal.propertyChange", "deal.deletion"]
    assert {event["objectId"] for event in events} == {int(deal_id)}
    assert (events[1]["propertyName"], events[1]["propertyValue"]) == ("amount", "5")
    assert events[1]["changeSource"] == "INTEGRATION"


async def test_the_signature_matches_the_documented_recipe(crm: Simulator) -> None:
    await create(crm)
    await crm.webhooks()

    delivery = crm.receiver.deliveries[0]
    sent_at = delivery.headers["x-hubspot-request-timestamp"]
    assert abs(time.time() * 1000 - int(sent_at)) < 60_000
    signed = b"POST" + WEBHOOK_URL.encode() + delivery.body + sent_at.encode()
    expected = base64.b64encode(hmac.new(b"secret", signed, hashlib.sha256).digest())
    assert delivery.headers["x-hubspot-signature-v3"] == expected.decode()


async def test_a_refused_webhook_is_sent_again(crm: Simulator) -> None:
    crm.receiver.statuses = [500, 404]
    await create(crm)

    batches = await crm.webhooks()

    assert [batch[0]["attemptNumber"] for batch in batches] == [0, 1, 2]
    assert len({batch[0]["eventId"] for batch in batches}) == 1


async def test_delivery_stops_after_ten_retries(crm: Simulator) -> None:
    crm.receiver.statuses = [500] * 50
    await create(crm)

    assert len(await crm.webhooks()) == 11
    assert (await crm.status())["given_up"] == 1


async def test_different_events_can_share_an_event_id(crm: Simulator) -> None:
    await crm.faults(reuse_event_id_rate=1)
    first, second = await create(crm), await create(crm)

    events = [event for batch in await crm.webhooks() for event in batch]

    assert {event["objectId"] for event in events} == {int(first), int(second)}
    assert len({event["eventId"] for event in events}) == 1


async def test_human_edits_are_reported_and_marked_as_human(crm: Simulator) -> None:
    deal_id = await create(crm)
    await crm.webhooks()
    crm.receiver.deliveries.clear()
    edit = {"id": deal_id, "properties": {"dd_status": "failed"}}

    made = (await crm.api.post("/_chaos/human-edits", json={"edits": [edit], "random": 3})).json()

    assert made[0] == edit
    assert len(made) == 4
    (event, *_), *_ = await crm.webhooks()
    assert (event["propertyName"], event["changeSource"]) == ("dd_status", "CRM_UI")


async def test_throttling_has_no_retry_after_because_hubspot_documents_none(
    crm: Simulator,
) -> None:
    await crm.faults(throttle_seconds=60)

    response = await crm.api.get(DEALS)

    assert response.status_code == 429
    assert response.json()["policyName"] == "SECONDLY"
    assert "retry-after" not in response.headers


async def test_people_can_create_and_delete_deals_despite_injected_errors(
    crm: Simulator,
) -> None:
    await crm.faults(error_rate=1)
    created = await crm.api.post(
        "/_chaos/human-creates", json={"properties": {"dealname": "1 Oak St", "dealstage": "lead"}}
    )
    deal_id = created.json()["id"]
    await crm.faults()  # cleared, to read

    deleted = await crm.api.post(
        "/_chaos/human-edits", json={"edits": [{"id": deal_id, "delete": True}]}
    )

    assert created.status_code == 201
    assert deleted.json() == [{"id": deal_id, "delete": True}]
    assert (await crm.api.get(f"{DEALS}/{deal_id}")).status_code == 404
    events = [event for batch in await crm.webhooks() for event in batch]
    assert [event["subscriptionType"] for event in events][-1] == "deal.deletion"


async def test_a_stale_read_returns_the_deal_as_it_was_before_its_last_change(
    crm: Simulator,
) -> None:
    deal_id = await create(crm, amount=100)
    await update(crm, deal_id, amount=200)
    await crm.faults(stale_read_rate=1)

    stale = (await crm.api.get(f"{DEALS}/{deal_id}", params={"properties": "amount"})).json()
    listed = (await crm.api.get(DEALS, params={"properties": "amount"})).json()

    assert stale["properties"]["amount"] == "100"
    assert listed["results"][0]["properties"]["amount"] == "200"  # lists stay current
