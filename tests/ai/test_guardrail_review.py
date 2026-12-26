"""What a model's reading of listing copy may change, checked without a model."""

from datetime import date
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from concord.ai.client import LlmUnavailableError
from concord.ai.guardrail.review import ModelFinding, Review, Reviewed, from_model, review
from concord.ai.guardrail.rules import Facts, check, decide

NOTES = "Seller will accept $3,900,000 after the divorce. The roof leaks above the kitchen door."
FACTS = Facts(
    description="Perfect for a quiet buyer. The seller is flexible on price, and the attic is dry.",
    internal_notes=NOTES,
    owner_email="dana.reyes@concord.example",
    inspection_date=date(2027, 3, 4),
    asking_price=425_000_000,
)


def finding(kind: str, quote: str, explanation: str = "", **extra: Any) -> ModelFinding:
    values = {"field": None, "characteristic": None} | extra
    return ModelFinding(kind=kind, quote=quote, explanation=explanation, **values)


class Answers:
    def __init__(self, *found: ModelFinding) -> None:
        self.found = list(found)

    async def review(self, facts: Facts) -> Reviewed:
        return Reviewed(Review(findings=self.found), "groq", "big", "guardrail_check@v1")


class Down:
    async def review(self, facts: Facts) -> Reviewed:
        raise LlmUnavailableError("ollama: connection refused")


def test_a_finding_without_a_quote_from_the_copy_is_dropped() -> None:
    answer = Review(
        findings=[
            finding("private_information", "the roof leaks above the kitchen door"),  # notes only
            finding("private_information", "seller is flexible on price", field="internal_notes"),
            finding("fair_housing", "ok"),  # too short to be a quote
        ]
    )
    kept, dropped = from_model(answer, FACTS, [])
    assert [(f.kind, f.quote, f.severity) for f in kept] == [
        ("leak", "seller is flexible on price", "block")
    ]
    assert dropped == 2


def test_a_leak_explanation_is_always_a_fixed_sentence() -> None:
    answer = Review(
        findings=[
            finding(
                "private_information",
                "The seller is flexible on price",
                explanation="The notes say the seller will accept $3,900,000 after the divorce.",
                field="internal_notes",
            )
        ]
    )
    (kept,), _ = from_model(answer, FACTS, [])
    assert kept.explanation == "Reveals what the deal's internal notes say."


def test_a_fair_housing_explanation_that_repeats_a_private_value_is_replaced() -> None:
    answer = Review(
        findings=[
            finding(
                "fair_housing",
                "Perfect for a quiet buyer",
                explanation="Odd, given the roof leaks above the kitchen door.",
                characteristic="familial_status",
            ),
        ]
    )
    (kept,), _ = from_model(answer, FACTS, [])
    assert kept.severity == "flag"
    assert kept.explanation == "Suggests who should or shouldn't live here."


def test_what_the_rules_found_already_is_not_reported_twice() -> None:
    facts = Facts(description="Adults only, with a pool.")
    rules = check(facts)
    answer = Review(findings=[finding("fair_housing", "Adults only", "Excludes children.")])
    assert from_model(answer, facts, rules) == ([], 0)


async def test_without_a_model_answering_the_rules_verdict_stands_unverified() -> None:
    checked = await review(FACTS, Down())
    assert (checked.verdict.outcome, checked.verdict.verified) == ("pass", False)
    assert checked.unavailable == "ollama: connection refused"


async def test_copy_the_rules_block_is_never_sent_to_a_model() -> None:
    blocked = Facts(description="No children, please.")
    checked = await review(blocked, Down())
    assert (checked.verdict.outcome, checked.verdict.verified) == ("block", True)
    assert checked.unavailable is None


@pytest.mark.parametrize("description", ["", "   "])
async def test_no_copy_needs_no_model(description: str) -> None:
    checked = await review(Facts(description=description), Down())
    assert (checked.verdict.outcome, checked.verdict.verified) == ("pass", True)


_QUOTES = st.sampled_from(
    ["Perfect for a quiet buyer", "seller is flexible on price", "attic is dry", "nonsense", ""]
)
_FINDINGS = st.builds(
    finding,
    kind=st.sampled_from(["private_information", "fair_housing"]),
    quote=_QUOTES,
    explanation=st.text(max_size=40),
)


@given(st.lists(_FINDINGS, max_size=5))
def test_a_model_can_only_make_the_verdict_stricter(found: list[ModelFinding]) -> None:
    rules = check(FACTS)
    kept, _ = from_model(Review(findings=found), FACTS, rules)
    order = ["pass", "flag", "block"]
    assert order.index(decide([*rules, *kept])) >= order.index(decide(rules))
    assert all(f.quote.casefold() in FACTS.description.casefold() for f in kept)
