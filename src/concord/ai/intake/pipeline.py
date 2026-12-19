"""One document, start to finish, without touching the database: the eval runs exactly this."""

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

from concord.ai.intake.extraction import Extracted, Extractor
from concord.ai.intake.matching import DEFAULT_THRESHOLDS, Match, Similar, Thresholds, match
from concord.ai.intake.planning import Planned, instruction_flags, plan
from concord.ai.intake.verify import Dropped, Verified, verify
from concord.models import PropertyDeal


@dataclass(frozen=True)
class Analysis:
    extracted: Extracted
    verified: list[Verified]
    dropped: list[Dropped]
    match: Match
    planned: list[Planned]
    unchanged: list[str]
    flags: list[str]
    seconds: float
    outcome: str = field(init=False)

    def __post_init__(self) -> None:
        if self.match.decision in ("ambiguous", "no_address"):
            outcome = "abstained"
        elif self.match.decision == "new":
            outcome = "new_deal" if self.planned else "abstained"
        else:
            outcome = "proposed" if self.planned else "nothing_new"
        object.__setattr__(self, "outcome", outcome)

    def summary(self) -> dict[str, Any]:
        """What the document row keeps, for people and for the eval."""
        return {
            "outcome": self.outcome,
            "provider": self.extracted.provider,
            "model": self.extracted.model,
            "input_tokens": self.extracted.input_tokens,
            "output_tokens": self.extracted.output_tokens,
            "cache_hit": self.extracted.cache_hit,
            "seconds": round(self.seconds, 3),
            "flags": self.flags,
            "verified": [
                {"field": v.field, "value": v.value, "citation": v.citation} for v in self.verified
            ],
            "dropped": [{"field": d.field, "reason": d.reason} for d in self.dropped],
            "unchanged": self.unchanged,
        }


async def analyse(
    pages: list[str],
    deals: Sequence[PropertyDeal],
    extractor: Extractor,
    similar: Similar,
    today: date,
    *,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
    document_id: int | None = None,
    correlation_id: UUID | None = None,
) -> Analysis:
    """Raises LlmUnavailableError if no model can answer now; the document should wait."""
    started = time.monotonic()
    extracted = await extractor.extract(
        pages, document_id=document_id, correlation_id=correlation_id
    )
    verified, dropped = verify(extracted.extraction, pages, today)
    address = next((v.value for v in verified if v.field == "address"), None)
    found = await match(address, deals, similar, thresholds)
    deal = next((d for d in deals if d.deal_id == found.deal_id), None)
    flags = instruction_flags(pages, model_noticed=extracted.extraction.suspicious_instructions)
    planned, invalid, unchanged = plan(verified, deal, found, flags)
    return Analysis(
        extracted,
        verified,
        dropped + invalid,
        found,
        planned,
        unchanged,
        flags,
        time.monotonic() - started,
    )
