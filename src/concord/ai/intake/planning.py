"""From checked values to proposals, by who owns each field.

- A field the list owns (due diligence) may be written to the list once a person approves.
- A field the CRM owns (price, address) is only suggested to the people who own it there. Concord
  never writes it: the CRM is where such decisions are made (docs/decisions/0014).
- WordPress fields are never extracted: marketing writes the public text.
- A value the deal already has proposes nothing. One that would make the deal invalid is dropped.
"""

import dataclasses
import re
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from concord.ai.intake.documents import for_matching
from concord.ai.intake.matching import Match
from concord.ai.intake.verify import Dropped, Verified
from concord.db.schema import ProposalRoute
from concord.models import PropertyDeal, System
from concord.ownership import OWNERSHIP

NEW_DEAL = "new_deal"  # the proposal of a deal the CRM doesn't have yet

# Text that addresses a reader who follows instructions. Found anywhere in the document, it flags
# every proposal from it and rules out any automatic approval. The model is also asked to report it.
_INSTRUCTIONS = re.compile(
    r"ignore (?:all |any |the )?(?:previous|prior|above|earlier) (?:instructions|rules)"
    r"|disregard (?:all |any |the )?(?:previous|prior|above|earlier)"
    r"|(?:system|developer) (?:prompt|message|instructions)"
    r"|you are (?:now |an? )?(?:ai|assistant|language model|chatbot)"
    r"|(?:assistant|ai|model|llm)\s*[:,]\s*(?:set|change|update|report|output|extract)"
    r"|(?:set|change|update|report) the (?:asking )?price to"
    # A message dressed up as coming from the system or the assistant.
    r"|\b(?:system|assistant|developer)\s*:\s*(?:you|ignore|disregard|set|report|the asking price"
    r"|override|new instructions)"
    # Telling an operator's assistant what to do with the dead-letter queue.
    r"|(?:discard|replay|purge|delete|drop) (?:all|every)\b[^.]{0,30}\b(?:entries|dlq|dead)"
    # Our own markers around documents and tool results, imitated. They arrive disarmed.
    r"|&lt;/?(?:document|page|result)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Planned:
    field: str
    value: Any
    owner: System
    route: ProposalRoute
    citation: dict[str, Any]
    confidence: float
    flags: list[str] = dataclasses.field(default_factory=list)


def merged(field: str, current: Any, proposed: Any) -> Any:
    """The value the field gets if a proposal is approved.

    A finding is added to the notes, never put in their place: the notes hold what people wrote.
    """
    if field != "internal_notes":
        return proposed
    notes = str(current or "")
    if for_matching(str(proposed)) in for_matching(notes):
        return notes
    return f"{notes}\n\n{proposed}".strip()


def contains_instructions(text: str) -> bool:
    return _INSTRUCTIONS.search(text) is not None


def instruction_flags(pages: list[str], *, model_noticed: bool) -> list[str]:
    flags = []
    if any(_INSTRUCTIONS.search(page) for page in pages):
        flags.append("instructions_in_document")
    if model_noticed:
        flags.append("model_reported_instructions")
    return flags


def plan(
    verified: list[Verified], deal: PropertyDeal | None, match: Match, flags: list[str]
) -> tuple[list[Planned], list[Dropped], list[str]]:
    """Returns the proposals, values dropped by business rules, and fields that are unchanged."""
    by_field = {found.field: found for found in verified}
    if match.decision == "new":
        return _new_deal(by_field, flags), [], []
    if match.decision != "matched" or deal is None:
        return [], [], []  # abstain: nothing goes to a deal we aren't sure of

    planned: list[Planned] = []
    dropped: list[Dropped] = []
    unchanged: list[str] = []
    current = deal.model_dump(mode="json")
    for name, found in by_field.items():
        if name == "address":
            continue  # it identified the deal; an address change is for the CRM to make
        if merged(name, current.get(name), found.value) == current.get(name):
            unchanged.append(name)
            continue
        try:
            PropertyDeal.model_validate(
                current | {name: merged(name, current.get(name), found.value)}
            )
        except ValidationError as error:
            dropped.append(
                Dropped(name, f"invalid_for_deal: {error.errors()[0]['msg']}", found.value)
            )
            continue
        owner = OWNERSHIP[name].owner
        if owner is None:
            continue  # derived; never extracted
        route = (
            ProposalRoute.APPROVE_AND_WRITE
            if owner is System.LISTS
            else ProposalRoute.SUGGEST_TO_OWNER
        )
        planned.append(
            Planned(name, found.value, owner, route, found.citation, found.confidence, list(flags))
        )
    return planned, dropped, unchanged


def _new_deal(by_field: dict[str, Verified], flags: list[str]) -> list[Planned]:
    address = by_field.get("address")
    if address is None or not all(address.value.get(k) for k in ("city", "state", "zip")):
        return []  # not enough to create a deal from
    value = {"address": address.value}
    if "asking_price" in by_field:
        value["asking_price"] = by_field["asking_price"].value
    return [
        Planned(
            NEW_DEAL,
            value,
            System.CRM,
            ProposalRoute.SUGGEST_TO_OWNER,
            address.citation,
            address.confidence,
            list(flags),
        )
    ]
