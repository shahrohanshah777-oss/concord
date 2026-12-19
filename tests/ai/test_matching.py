"""A document goes to a deal only when the address leaves no doubt; otherwise it abstains."""

from typing import Any
from uuid import UUID, uuid4

import pytest

from concord.ai.embeddings import HashingEmbedder, cosine
from concord.ai.intake.matching import Similar, address_text, match, normalize_street
from concord.models import Address, PropertyDeal, Stage


def deal(street: str, city: str = "Austin", zip_code: str = "78701") -> PropertyDeal:
    return PropertyDeal(
        deal_id=uuid4(),
        address=Address(street=street, city=city, state="TX", zip=zip_code),
        stage=Stage.LEAD,
    )


DEALS = [
    deal("1200 Elm St"),
    deal("1200 Elm St", city="Dallas", zip_code="75201"),
    deal("45 North Oak Avenue"),
    deal("8 Juniper Ln", zip_code="78702"),
]


def by_embedding(deals: list[PropertyDeal]) -> Similar:
    embedder = HashingEmbedder()
    vectors = embedder.embed([address_text(d.address) for d in deals])

    async def similar(text: str) -> list[tuple[UUID, float]]:
        (query,) = embedder.embed([text])
        ranked = [(d.deal_id, cosine(query, v)) for d, v in zip(deals, vectors, strict=True)]
        return sorted(ranked, key=lambda pair: -pair[1])[:3]

    return similar


def found(street: str, **rest: Any) -> dict[str, Any]:
    return {"street": street, "city": None, "state": None, "zip": None} | rest


def test_street_names_are_compared_in_one_form() -> None:
    assert normalize_street("45 North Oak Avenue") == normalize_street("45 N. Oak Ave")


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (found("45 N Oak Ave"), 2),
        (found("1200 Elm Street", city="Dallas"), 1),
        (found("1200 Elm St", zip="78701"), 0),
    ],
)
async def test_a_written_out_address_matches_exactly(
    address: dict[str, Any], expected: int
) -> None:
    result = await match(address, DEALS, by_embedding(DEALS))
    assert (result.decision, result.deal_id, result.how) == (
        "matched",
        DEALS[expected].deal_id,
        "exact",
    )


async def test_a_street_in_two_cities_is_ambiguous_without_the_city() -> None:
    result = await match(found("1200 Elm St"), DEALS, by_embedding(DEALS))
    assert (result.decision, result.deal_id) == ("ambiguous", None)


def scored(*scores: tuple[int, float]) -> Similar:
    async def similar(text: str) -> list[tuple[UUID, float]]:
        return [(DEALS[index].deal_id, score) for index, score in scores]

    return similar


async def test_a_misspelt_street_matches_only_a_clear_winner_at_the_same_number() -> None:
    typo = found("8 Junipr Ln", city="Austin", zip="78702")
    clear = await match(typo, DEALS, scored((3, 0.95), (0, 0.60)))
    assert (clear.decision, clear.deal_id, clear.how) == ("matched", DEALS[3].deal_id, "similar")

    close_second = await match(typo, DEALS, scored((3, 0.95), (2, 0.93)))
    assert close_second.decision == "ambiguous"

    not_similar_enough = await match(typo, DEALS, scored((3, 0.85), (0, 0.40)))
    assert not_similar_enough.decision == "ambiguous"

    other_number = found("18 Juniper Ln", city="Austin", zip="78702")
    elsewhere = await match(other_number, DEALS, scored((3, 0.97), (0, 0.50)))
    assert elsewhere.decision == "new"  # a similar street, but no deal at that number


async def test_an_address_unlike_any_deal_is_a_new_property() -> None:
    result = await match(found("9100 Prairie Blvd", city="Boise"), DEALS, by_embedding(DEALS))
    assert result.decision == "new"


async def test_no_address_means_no_match() -> None:
    result = await match(None, DEALS, by_embedding(DEALS))
    assert result.decision == "no_address"
