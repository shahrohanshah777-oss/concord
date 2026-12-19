"""Which deal is a document about? Matched, new, or not sure: then it abstains.

First by the normalised street address. If no deal has exactly that address, by the embedding
similarity of the addresses, but only with the same house number and a clear lead over the next
candidate. A wrong match puts proposals on the wrong deal, so being unsure means abstaining.
"""

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from concord.models import Address, PropertyDeal

_WORDS = {
    "street": "st",
    "avenue": "ave",
    "av": "ave",
    "road": "rd",
    "drive": "dr",
    "lane": "ln",
    "boulevard": "blvd",
    "court": "ct",
    "place": "pl",
    "terrace": "ter",
    "parkway": "pkwy",
    "circle": "cir",
    "highway": "hwy",
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
    "northeast": "ne",
    "northwest": "nw",
    "southeast": "se",
    "southwest": "sw",
}

# Deal ids with a similarity from 0 to 1, best first.
type Similar = Callable[[str], Awaitable[list[tuple[UUID, float]]]]


@dataclass(frozen=True)
class Thresholds:
    similar: float = 0.92  # at least this similar to count as the same address
    lead: float = 0.04  # ahead of the next candidate by at least this
    unknown: float = 0.75  # below this, no deal is like it: a new property


DEFAULT_THRESHOLDS = Thresholds()


@dataclass(frozen=True)
class Match:
    decision: Literal["matched", "new", "ambiguous", "no_address"]
    deal_id: UUID | None = None
    how: Literal["exact", "similar", ""] = ""
    candidates: list[tuple[str, float]] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "deal_id": str(self.deal_id) if self.deal_id else None,
            "how": self.how,
            "candidates": [{"deal_id": d, "score": round(s, 4)} for d, s in self.candidates],
        }


def normalize_street(street: str) -> str:
    words = re.findall(r"[a-z0-9]+", street.lower())
    return " ".join(_WORDS.get(word, word) for word in words)


def address_text(address: Address | dict[str, Any]) -> str:
    """One line, the same way for deals and documents, for embeddings."""
    parts = address.model_dump() if isinstance(address, Address) else address
    found = [normalize_street(parts["street"])]
    found += [str(parts[k]).lower() for k in ("city", "state", "zip") if parts.get(k)]
    return ", ".join(found)


async def match(
    address: dict[str, Any] | None,
    deals: Sequence[PropertyDeal],
    similar: Similar,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> Match:
    if address is None:
        return Match("no_address")
    street = normalize_street(address["street"])
    city = (address.get("city") or "").lower() or None
    zip_code = address.get("zip")
    exact = [
        deal
        for deal in deals
        if normalize_street(deal.address.street) == street
        and (city is None or deal.address.city.lower() == city)
        and (zip_code is None or deal.address.zip[:5] == zip_code)
    ]
    if len(exact) == 1:
        return Match("matched", exact[0].deal_id, "exact", [(str(exact[0].deal_id), 1.0)])
    if len(exact) > 1:
        return Match("ambiguous", candidates=[(str(d.deal_id), 1.0) for d in exact])

    ranked = (await similar(address_text(address)))[:3]
    candidates = [(str(deal_id), score) for deal_id, score in ranked]
    if not ranked or ranked[0][1] < thresholds.unknown:
        return Match("new", candidates=candidates)
    by_id = {deal.deal_id: deal for deal in deals}
    best, score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0.0
    best_deal = by_id.get(best)
    same_number = best_deal is not None and _number(best_deal.address.street) == _number(street)
    if score >= thresholds.similar and score - runner_up >= thresholds.lead and same_number:
        return Match("matched", best, "similar", candidates)
    if not any(
        _number(by_id[d].address.street) == _number(street) for d, _ in ranked if d in by_id
    ):
        return Match("new", candidates=candidates)  # similar streets, but no deal at that number
    return Match("ambiguous", candidates=candidates)


def _number(street: str) -> str:
    found = re.match(r"\d+", street.strip())
    return found.group() if found else ""
