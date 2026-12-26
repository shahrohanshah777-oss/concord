"""A verdict on listing copy, as Concord stores it and WordPress gets it. No language model here:
the sync core builds the rules' verdict itself, and review.py adds a model's reading to it."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from concord.ai.guardrail.rules import Facts, Finding, Outcome, check, decide


class Verdict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: Outcome
    # A model read the copy too, or didn't need to: the rules block it, or there is no copy.
    verified: bool
    findings: tuple[Finding, ...]
    description_sha256: str
    checked_by: str
    checked_at: datetime
    # Model findings without a quote from the copy, which don't count.
    dropped: int = 0

    def for_wordpress(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude={"dropped"})


def rules_verdict(facts: Facts, at: datetime, found: list[Finding] | None = None) -> Verdict:
    """The rules' verdict. Verified if a model has nothing to add: the rules block, or there is no
    copy. Otherwise a model should read it too."""
    found = check(facts) if found is None else found
    settled = not facts.description.strip() or decide(found) == "block"
    return Verdict(
        outcome=decide(found),
        verified=settled,
        findings=tuple(found),
        description_sha256=facts.description_sha256(),
        checked_by="rules",
        checked_at=at,
    )
