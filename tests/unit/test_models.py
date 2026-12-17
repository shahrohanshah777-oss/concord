from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from concord.models import PropertyDeal, Stage

ADDRESS = {"street": "12 Elm St", "city": "Austin", "state": "TX", "zip": "78701"}


def deal(**changes: Any) -> PropertyDeal:
    fields = {"deal_id": UUID(int=1), "address": ADDRESS, "stage": "Lead"} | changes
    return PropertyDeal.model_validate(fields)


@pytest.mark.parametrize(
    ("stage", "published"),
    [
        (Stage.LEAD, False),
        (Stage.UNDER_REVIEW, False),
        (Stage.LISTED, True),
        (Stage.UNDER_CONTRACT, True),
        (Stage.SOLD, False),
        (Stage.WITHDRAWN, False),
    ],
)
def test_published_follows_the_stage(stage: Stage, published: bool) -> None:
    assert deal(stage=stage, asking_price=50_000_000).published is published


def test_published_cannot_be_set_directly() -> None:
    with pytest.raises(ValidationError, match="published"):
        deal(published=True)


def test_a_lead_may_have_no_price_yet() -> None:
    assert deal().asking_price is None


@pytest.mark.parametrize("stage", [Stage.LISTED, Stage.UNDER_CONTRACT])
def test_a_published_deal_needs_a_price(stage: Stage) -> None:
    with pytest.raises(ValidationError, match="asking_price is required"):
        deal(stage=stage)


@pytest.mark.parametrize("price", [0, -1, 1999.99, 2000.0, "2000"])
def test_price_must_be_a_positive_whole_number_of_cents(price: object) -> None:
    with pytest.raises(ValidationError, match="asking_price"):
        deal(asking_price=price)


@pytest.mark.parametrize("change", [{"state": "Texas"}, {"zip": "7870"}, {"street": ""}])
def test_bad_addresses_are_rejected(change: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="address"):
        deal(address=ADDRESS | change)


def test_json_round_trip_loses_nothing() -> None:
    original = deal(
        stage="Listed",
        asking_price=50_000_000,
        owner_email="owner@example.com",
        inspection_date="2026-12-01",
        photo_urls=["https://example.com/a.jpg"],
    )

    assert PropertyDeal.model_validate(original.model_dump(mode="json")) == original
