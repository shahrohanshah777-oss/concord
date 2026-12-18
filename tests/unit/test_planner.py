from itertools import permutations
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from concord.models import PropertyDeal, Stage, System
from concord.ownership import fields_owned_by
from concord.worker.planner import Link, as_json, fields_for, fields_hash, plan_sync

DEAL = PropertyDeal.model_validate(
    {
        "deal_id": uuid4(),
        "address": {"street": "12 Elm St", "city": "Austin", "state": "TX", "zip": "78701"},
        "asking_price": 45_000_000,
        "stage": "Listed",
        "owner_email": "owner@example.com",
        "internal_notes": "Seller is in a hurry",
    }
)
EVERYONE_ELSE = {system: frozenset(System) - {system} for system in System}


def found_in(system: System, **changes: Any) -> dict[str, Any]:
    """What a fetch returns when the record matches our copy, apart from `changes`."""
    visible = fields_owned_by(system) | fields_for(DEAL, system).keys()
    return {name: as_json(DEAL)[name] for name in visible} | changes


def written(system: System, **changes: Any) -> str:
    return fields_hash(fields_for(DEAL, system) | changes)


@pytest.mark.parametrize("system", System)
def test_an_echo_needs_nothing(system: System) -> None:
    plan = plan_sync(system, found_in(system), DEAL, Link(written(system)), new=False)

    assert (plan.deal, plan.write_to, plan.conflicts) == (DEAL, frozenset(), {})
    assert not plan.look_again


@pytest.mark.parametrize(
    ("source", "change", "expected"),
    [
        (System.CRM, {"asking_price": 1}, {System.LISTS, System.WORDPRESS}),
        (System.CRM, {"stage": "Sold"}, {System.LISTS, System.WORDPRESS}),
        (System.CRM, {"owner_email": None}, {System.LISTS}),
        (System.LISTS, {"dd_status": "Passed"}, {System.CRM}),
        (System.LISTS, {"internal_notes": "New"}, set()),
        (System.LISTS, {"inspection_date": "2027-01-31"}, set()),
        (System.WORDPRESS, {"public_description": "Sunny"}, {System.LISTS}),
        (System.WORDPRESS, {"photo_urls": ["https://x/1"]}, {System.LISTS}),
    ],
)
def test_an_owners_edit_goes_where_the_field_is_copied(
    source: System, change: dict[str, Any], expected: set[System]
) -> None:
    plan = plan_sync(source, found_in(source, **change), DEAL, Link(written(source)), new=False)

    assert plan.write_to == expected
    assert plan.conflicts == {}
    ((name, value),) = change.items()
    assert as_json(plan.deal)[name] == value


def test_a_non_owners_edit_is_corrected_and_reported() -> None:
    wordpress = System.WORDPRESS
    found = found_in(wordpress, asking_price=1, public_description="Sunny")

    plan = plan_sync(wordpress, found, DEAL, Link(written(wordpress)), new=False)

    assert plan.write_to == {wordpress, System.LISTS}
    assert plan.conflicts == {"asking_price": {"kept": 45_000_000, "rejected": 1}}
    assert plan.deal.asking_price == 45_000_000
    assert plan.deal.public_description == "Sunny"


def test_a_difference_that_our_own_write_may_explain_is_judged_later() -> None:
    link = Link(written(System.WORDPRESS), write_in_doubt=True)
    found = found_in(System.WORDPRESS, asking_price=1, public_description="Sunny")

    plan = plan_sync(System.WORDPRESS, found, DEAL, link, new=False)

    assert plan.look_again
    assert plan.conflicts == {}
    assert plan.write_to == {System.LISTS}  # the owner's edit doesn't have to wait


def test_our_own_older_write_is_not_a_conflict_and_is_not_sent_again() -> None:
    link = Link(written(System.WORDPRESS, asking_price=1))

    plan = plan_sync(
        System.WORDPRESS, found_in(System.WORDPRESS, asking_price=1), DEAL, link, new=False
    )

    assert (plan.write_to, plan.conflicts, plan.look_again) == (frozenset(), {}, False)
    assert plan.undelivered == {"asking_price": {"kept": 45_000_000, "rejected": 1}}


def test_a_system_we_never_wrote_to_is_filled_in_without_blame() -> None:
    plan = plan_sync(System.CRM, found_in(System.CRM, dd_status=""), DEAL, Link(), new=False)

    assert plan.write_to == {System.CRM}
    assert plan.conflicts == {}


@pytest.mark.parametrize("system", System)
def test_a_new_deal_is_written_to_every_other_system(system: System) -> None:
    plan = plan_sync(system, found_in(system), DEAL, Link(), new=True)

    assert plan.write_to == EVERYONE_ELSE[system]


def test_an_invalid_value_from_the_owner_is_refused() -> None:
    with pytest.raises(ValidationError, match="price"):
        plan_sync(System.CRM, found_in(System.CRM, asking_price=None), DEAL, Link(), new=False)


def test_an_unknown_value_from_a_non_owner_is_just_a_conflict() -> None:
    found = found_in(System.LISTS, stage="Banana", asking_price="lots")

    plan = plan_sync(System.LISTS, found, DEAL, Link(written(System.LISTS)), new=False)

    assert plan.conflicts.keys() == {"stage", "asking_price"}


def test_internal_notes_are_never_written_anywhere() -> None:
    for system in System:
        assert "internal_notes" not in fields_for(DEAL, system)
    assert "internal_notes" not in fields_owned_by(System.WORDPRESS)


@pytest.mark.parametrize("stage", Stage)
def test_published_follows_the_stage(stage: Stage) -> None:
    deal = DEAL.model_copy(update={"stage": stage})

    assert fields_for(deal, System.WORDPRESS)["published"] is (
        stage in {Stage.LISTED, Stage.UNDER_CONTRACT}
    )


def test_the_order_of_fields_does_not_change_the_hash() -> None:
    fields = {"a": 1, "b": [1, 2], "c": {"d": 1, "e": 2}}

    assert len({fields_hash(dict(order)) for order in permutations(fields.items())}) == 1
    assert fields_hash(fields) != fields_hash(fields | {"b": [2, 1]})
