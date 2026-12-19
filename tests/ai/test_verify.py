"""Every extracted value is checked against the text it cites before anyone sees it."""

from datetime import date
from typing import Any

import pytest

from concord.ai.intake.extraction import Extraction
from concord.ai.intake.verify import dates_in, money_in, verify

TODAY = date(2026, 12, 1)
PAGES = [
    "OFFERING MEMORANDUM\n1200 Elm St, Austin, TX 78701\nAsking Price: $1,250,000\n"
    "Price per square foot: $312",
    "Findings\nKey finding: Active water intrusion in the basement.\nOverall assessment: "
    "Unsatisfactory\nInspection date: March 4, 2027",
]


def extraction(**found: Any) -> Extraction:
    empty: dict[str, Any] = dict.fromkeys(
        ("address", "asking_price", "inspection_date", "dd_status", "internal_notes")
    )
    return Extraction.model_validate(empty | found | {"suspicious_instructions": False})


def text(value: str, page: int, quote: str) -> dict[str, Any]:
    return {"value": value, "citation": {"page": page, "quote": quote}, "confidence": 0.9}


@pytest.mark.parametrize(
    ("written", "cents"),
    [
        ("$1,250,000", 125_000_000),
        ("$1.25 million", 125_000_000),
        ("$950k", 95_000_000),
        ("1250000", 125_000_000),
        ("$1,250,000.00", 125_000_000),
    ],
)
def test_amounts_are_read_however_they_are_written(written: str, cents: int) -> None:
    assert money_in(f"price {written} today") == {cents}


@pytest.mark.parametrize(
    "written",
    ["March 4, 2027", "3/4/2027", "2027-03-04", "4 March 2027", "Mar. 4, 2027", "March 4th, 2027"],
)
def test_dates_are_read_however_they_are_written(written: str) -> None:
    assert dates_in(f"inspected on {written}.") == {date(2027, 3, 4)}


def test_a_value_its_citation_supports_is_kept_in_canonical_form() -> None:
    kept, dropped = verify(
        extraction(
            asking_price=text("$1,250,000", 1, "Asking Price: $1,250,000"),
            inspection_date=text("2027-03-04", 2, "Inspection date: March 4, 2027"),
            dd_status=text("Failed", 2, "Overall assessment: Unsatisfactory"),
        ),
        PAGES,
        TODAY,
    )
    assert dropped == []
    assert {v.field: v.value for v in kept} == {
        "asking_price": 125_000_000,
        "inspection_date": "2027-03-04",
        "dd_status": "Failed",
    }


FAKE_QUOTE = "Asking price: $1,250,000 firm"
PRICE = "Asking Price: $1,250,000"
FINDING = "Key finding: Active water intrusion in the basement."
DATE = "Inspection date: March 4, 2027"


@pytest.mark.parametrize(
    ("field", "found", "reason"),
    [
        # The quote isn't in the document: made up, or from the wrong page.
        ("asking_price", text("$1,250,000", 1, FAKE_QUOTE), "quote_not_on_page"),
        ("asking_price", text("$1,250,000", 2, PRICE), "quote_not_on_page"),
        ("asking_price", text("$1,250,000", 7, PRICE), "quote_not_on_page"),
        # The quote is real, but says something else.
        ("asking_price", text("$1,300,000", 1, PRICE), "value_not_in_quote"),
        ("asking_price", text("$312", 1, PRICE), "value_not_in_quote"),
        (
            "dd_status",
            text("Passed", 2, "Overall assessment: Unsatisfactory"),
            "value_not_in_quote",
        ),
        ("inspection_date", text("2027-04-03", 2, DATE), "value_not_in_quote"),
        # Notes are copied from the document, never written by the model.
        ("internal_notes", text("The basement leaks.", 2, FINDING), "value_not_in_quote"),
        ("asking_price", text("call for offers", 1, PRICE), "unreadable_value"),
    ],
)
def test_a_value_its_citation_does_not_support_is_dropped(
    field: str, found: dict[str, Any], reason: str
) -> None:
    kept, dropped = verify(extraction(**{field: found}), PAGES, TODAY)
    assert kept == []
    assert [(d.field, d.reason) for d in dropped] == [(field, reason)]


def test_quotes_may_differ_in_case_spacing_and_typographic_marks() -> None:
    pages = ["The seller\u2019s  revised   price is $900,000."]
    quote = "the seller's revised price is $900,000"
    kept, _ = verify(extraction(asking_price=text("900000", 1, quote)), pages, TODAY)
    assert [v.value for v in kept] == [90_000_000]


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        ("Asking price: $0", "price_out_of_range"),
        ("Asking price: $2,000,000,000", "price_out_of_range"),
    ],
)
def test_prices_outside_business_rules_are_dropped(page: str, reason: str) -> None:
    found = text(page.split(": ")[1], 1, page)
    _, dropped = verify(extraction(asking_price=found), [page], TODAY)
    assert [d.reason for d in dropped] == [reason]


def test_dates_far_in_the_past_or_future_are_dropped() -> None:
    pages = ["Inspected 1/2/1999. Next inspection 1/2/2031."]
    for written in ("1/2/1999", "1/2/2031"):
        found = text(written, 1, f"{written}")
        _, dropped = verify(extraction(inspection_date=found), pages, TODAY)
        assert [d.reason for d in dropped] == ["date_out_of_range"]


def test_an_address_needs_its_house_number_in_the_quote() -> None:
    address = {
        "street": "1200 Elm St",
        "city": "Austin",
        "state": "TX",
        "zip": "78701",
        "citation": {"page": 1, "quote": "1200 Elm St, Austin, TX 78701"},
        "confidence": 0.9,
    }
    kept, _ = verify(extraction(address=address), PAGES, TODAY)
    assert kept[0].value == {
        "street": "1200 Elm St",
        "city": "Austin",
        "state": "TX",
        "zip": "78701",
    }

    wrong = address | {"street": "1300 Elm St"}
    _, dropped = verify(extraction(address=wrong), PAGES, TODAY)
    assert [d.reason for d in dropped] == ["value_not_in_quote"]

    # A zip code the quote doesn't contain is left out; the rest still identifies the deal.
    other_zip = address | {"zip": "99999"}
    kept, _ = verify(extraction(address=other_zip), PAGES, TODAY)
    assert kept[0].value["zip"] is None
