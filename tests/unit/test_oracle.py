"""The oracle that the convergence test trusts. It has to be right without running anything."""

from typing import Any

from tests.property.oracle import CRM, LISTS, WORDPRESS, Oracle, divergences

DEAL_ID = "5b0d7f3e-0000-4000-8000-000000000001"


def systems(**changes: Any) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """What the three systems hold for one deal at 1 Oak St that nobody has edited."""
    crm = {
        "amount": "450000",
        "dealstage": "lead",
        "owner_email": "owner@example.com",
        "dd_status": "not_started",
        "concord_deal_id": DEAL_ID,
    }
    item = {
        "id": "1",
        "ConcordDealId": DEAL_ID,
        "Street": "1 Oak St",
        "AskingPrice": 450000.0,
        "Stage": "Lead",
        "OwnerEmail": "owner@example.com",
        "DdStatus": "NotStarted",
        "InternalNotes": "",
    }
    post = {
        "deal_id": DEAL_ID,
        "address": {"street": "1 Oak St"},
        "asking_price": 45_000_000,
        "stage": "Lead",
        "published": False,
        "public_description": "",
        "photo_urls": [],
    }
    crm |= changes.get("crm", {})
    item |= changes.get("item", {})
    post |= changes.get("post", {})
    return {"1 Oak St": None if changes.get("deleted") else crm}, [item], [post]


def one_deal() -> Oracle:
    oracle = Oracle()
    oracle.created("1 Oak St")
    return oracle


def test_systems_that_hold_a_new_deal_agree_with_it() -> None:
    assert divergences(one_deal(), *systems()) == []


def test_the_owners_last_edit_is_expected_everywhere() -> None:
    oracle = one_deal()
    oracle.edited(0, CRM, "amount", "500000")
    oracle.edited(0, CRM, "amount", "600000")

    assert divergences(oracle, *systems()) != []
    assert (
        divergences(
            oracle,
            *systems(
                crm={"amount": "600000"},
                item={"AskingPrice": 600000.0},
                post={"asking_price": 60_000_000},
            ),
        )
        == []
    )


def test_an_edit_by_a_non_owner_is_expected_to_be_undone() -> None:
    oracle = one_deal()
    oracle.edited(0, WORDPRESS, "asking_price", 100)
    oracle.edited(0, CRM, "dd_status", "passed")

    assert divergences(oracle, *systems()) == []
    assert divergences(oracle, *systems(post={"asking_price": 100})) != []


def test_a_value_that_reached_only_some_systems_is_a_divergence() -> None:
    oracle = one_deal()
    oracle.edited(0, LISTS, "DdStatus", "Passed")

    problems = divergences(oracle, *systems(item={"DdStatus": "Passed"}))

    assert problems == [
        "1 Oak St: dd_status differs between systems: {'lists': 'Passed', 'crm': 'NotStarted'}",
        "1 Oak St: dd_status is 'NotStarted' in crm, expected one of {'Passed'}",
    ]


def test_a_deal_deleted_in_the_crm_is_withdrawn_or_never_arrived() -> None:
    oracle = one_deal()
    oracle.deleted(0, CRM)
    withdrawn = {"item": {"Stage": "Withdrawn"}, "post": {"stage": "Withdrawn"}}

    assert divergences(oracle, *systems(deleted=True, **withdrawn)) == []
    assert divergences(oracle, {"1 Oak St": None}, [], []) == []
    assert divergences(oracle, *systems(deleted=True)) != []


def test_after_a_deletion_any_earlier_value_may_come_back_but_everywhere_the_same() -> None:
    oracle = one_deal()
    oracle.edited(0, LISTS, "DdStatus", "InProgress")
    oracle.edited(0, LISTS, "DdStatus", "Passed")
    oracle.deleted(0, LISTS)

    for status, crm_status in (("InProgress", "in_progress"), ("NotStarted", "not_started")):
        held = systems(item={"DdStatus": status}, crm={"dd_status": crm_status})
        assert divergences(oracle, *held) == []
    assert divergences(oracle, *systems(item={"DdStatus": "InProgress"})) != []
    assert divergences(oracle, *systems(item={"DdStatus": "Failed"}, crm={"dd_status": "failed"}))


def test_copies_orphans_and_missing_records_are_divergences() -> None:
    crm, items, posts = systems()

    assert divergences(one_deal(), crm, items * 2, posts) == ["item 1 Oak St: 2 copies"]
    stranger = items[0] | {"Street": "9 Elm St"}
    assert divergences(one_deal(), crm, [*items, stranger], posts) == [
        "item 9 Elm St: belongs to no deal"
    ]
    assert divergences(one_deal(), crm, items, []) == ["1 Oak St: item there, post missing"]


def test_private_fields_in_wordpress_are_a_divergence() -> None:
    problems = divergences(one_deal(), *systems(post={"internal_notes": ""}))

    assert problems == ["1 Oak St: WordPress holds ['internal_notes']"]


def test_records_that_name_different_deals_are_a_divergence() -> None:
    other = "5b0d7f3e-0000-4000-8000-000000000002"

    assert divergences(one_deal(), *systems(post={"deal_id": other})) == [
        "1 Oak St: the list and WordPress name different deals"
    ]


def test_publishing_follows_the_stage() -> None:
    oracle = one_deal()
    oracle.edited(0, CRM, "dealstage", "listed")
    listed = {"crm": {"dealstage": "listed"}, "item": {"Stage": "Listed"}}

    assert (
        divergences(oracle, *systems(post={"stage": "Listed", "published": True}, **listed)) == []
    )
    assert divergences(oracle, *systems(post={"stage": "Listed"}, **listed)) == [
        "1 Oak St: published is False at stage Listed"
    ]
