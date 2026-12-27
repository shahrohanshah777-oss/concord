"""The whole check: the rules, then a language model for what rules can't see, then the decision.

The model looks for paraphrased leaks and subtler fair-housing wording. What it reports is checked
before it counts: a finding needs a quote that is in the copy, word for word. Its leak findings
block, like the rules' do, because a leak can't be taken back once it is public. Its fair-housing
findings only flag, with its explanation, for a person to judge: a model's reading alone doesn't
keep copy off the site.

Everything in a verdict is shown in wp-admin, so no private value may be in it. Quotes come from
the copy, which WordPress holds already. Leak explanations are fixed sentences; a model's
explanation of a fair-housing finding is replaced if the rules find a private value in it.
"""

import asyncio
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from concord.ai.client import LlmClient, LlmUnavailableError
from concord.ai.guardrail.rules import (
    Characteristic,
    Facts,
    Finding,
    PrivateField,
    check,
    decide,
    leaks_private,
)
from concord.ai.guardrail.verdict import Verdict, rules_verdict
from concord.ai.prompts import load_prompt

MAX_ANSWER_TOKENS = 600
EXPLANATION_CHARACTERS = 300

_LEAK_EXPLANATIONS: dict[PrivateField, str] = {
    "internal_notes": "Reveals what the deal's internal notes say.",
    "owner_email": "Reveals the deal owner's contact details.",
    "inspection_date": "Reveals when the inspection took place, which is internal.",
    "dd_status": "Reveals the result of due diligence, which is internal.",
}


class _Answer(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ModelFinding(_Answer):
    """Every key is required and may be null, which small models follow more reliably."""

    kind: Literal["private_information", "fair_housing"]
    quote: str
    field: PrivateField | None
    characteristic: Characteristic | None
    explanation: str


class Review(_Answer):
    findings: list[ModelFinding]


@dataclass(frozen=True)
class Reviewed:
    review: Review
    provider: str
    model: str
    prompt: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_hit: bool = False


class Reviewer(Protocol):
    async def review(self, facts: Facts) -> Reviewed: ...


class LlmReviewer:
    def __init__(self, client: LlmClient, *, timeout_seconds: float) -> None:
        self._client = client
        self._prompt = load_prompt("guardrail_check")
        self._timeout = timeout_seconds

    @property
    def prompt_id(self) -> str:
        return self._prompt.id

    async def review(self, facts: Facts) -> Reviewed:
        """Raises LlmUnavailableError if no model answers within the publish path's budget."""
        try:
            async with asyncio.timeout(self._timeout):
                answer = await self._client.ask(
                    self._prompt,
                    Review,
                    max_tokens=MAX_ANSWER_TOKENS,
                    listing=_disarm(facts.description),
                    private=_disarm(render_private(facts)),
                    public=render_public(facts),
                )
        except TimeoutError as error:
            raise LlmUnavailableError(f"no answer within {self._timeout:g} s") from error
        return Reviewed(
            answer.value,
            answer.provider,
            answer.model,
            self._prompt.id,
            answer.input_tokens,
            answer.output_tokens,
            answer.cache_hit,
        )


def render_private(facts: Facts) -> str:
    inspection = facts.inspection_date.isoformat() if facts.inspection_date else "none"
    return "\n".join(
        [
            f"internal_notes: {facts.internal_notes or 'none'}",
            f"owner_email: {facts.owner_email or 'none'}",
            f"inspection_date: {inspection}",
            f"dd_status: {facts.dd_status}",
        ]
    )


def render_public(facts: Facts) -> str:
    """What the model is told is public, so that stating it isn't taken for a leak."""
    price = f"${facts.asking_price / 100:,.0f}" if facts.asking_price else "none"
    return f"asking_price: {price}"


@dataclass(frozen=True)
class Checked:
    verdict: Verdict
    reviewed: Reviewed | None = None
    seconds: float = 0.0
    unavailable: str | None = None  # why no model read it


async def review(
    facts: Facts, reviewer: Reviewer | None, *, now: datetime | None = None
) -> Checked:
    """The verdict on the copy. Without a reviewer, or if none answers, it is unverified."""
    started = time.monotonic()
    at = now or datetime.now(UTC)
    found = check(facts)
    alone = rules_verdict(facts, at, found)
    if reviewer is None or alone.verified:
        return Checked(alone, seconds=time.monotonic() - started)
    try:
        reviewed = await reviewer.review(facts)
    except LlmUnavailableError as error:
        return Checked(alone, seconds=time.monotonic() - started, unavailable=str(error))
    added, dropped = from_model(reviewed.review, facts, found)
    findings = (*found, *added)
    verdict = Verdict(
        outcome=decide(findings),
        verified=True,
        findings=findings,
        description_sha256=alone.description_sha256,
        checked_by=f"rules+{reviewed.provider}/{reviewed.model}/{reviewed.prompt}",
        checked_at=at,
        dropped=dropped,
    )
    return Checked(verdict, reviewed, time.monotonic() - started)


def from_model(answer: Review, facts: Facts, rules: list[Finding]) -> tuple[list[Finding], int]:
    """The model's findings that hold up, and how many didn't. Rules' findings come first."""
    text = _quotable(facts.description)
    kept: list[Finding] = []
    dropped = 0
    for item in answer.findings:
        quote = _quotable(item.quote)
        if len(quote) < 3 or quote not in text:
            dropped += 1
            continue
        kind = "leak" if item.kind == "private_information" else "fair_housing"
        if any(f.kind == kind and _overlaps(_quotable(f.quote), quote) for f in (*rules, *kept)):
            continue
        if kind == "leak":
            field: PrivateField = item.field or "internal_notes"
            kept.append(
                Finding(
                    kind="leak",
                    severity="block",
                    quote=item.quote.strip(),
                    source="model",
                    field=field,
                    explanation=_LEAK_EXPLANATIONS[field],
                )
            )
            continue
        explanation = item.explanation.strip()[:EXPLANATION_CHARACTERS]
        if not explanation or leaks_private(explanation, facts):
            explanation = "Suggests who should or shouldn't live here."
        kept.append(
            Finding(
                kind="fair_housing",
                severity="flag",
                quote=item.quote.strip(),
                source="model",
                characteristic=item.characteristic,
                explanation=explanation,
            )
        )
    return kept, dropped


_TYPOGRAPHIC = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"}
)


def _quotable(text: str) -> str:
    """How quotes are compared: case, typographic quotes and spacing don't matter."""
    return re.sub(r"\s+", " ", text.translate(_TYPOGRAPHIC)).strip().strip(".,;:\"'").casefold()


def _overlaps(a: str, b: str) -> bool:
    return a in b or b in a


def _disarm(text: str) -> str:
    """The copy can't close the prompt's markers and pose as instructions."""
    return text.replace("<", "&lt;")
