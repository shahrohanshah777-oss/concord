"""Deterministic checks of every extracted value, before anyone sees it.

A value survives only if its citation holds: the quote is on the cited page, and the value is in
the quote (the same amount, the same date, words that mean that status). Then business rules apply.
Whatever fails is dropped with a reason, and counted.
"""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from concord.ai.intake.documents import for_matching
from concord.ai.intake.extraction import Citation, Extraction

MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        1,
    )
    for name in names
}
_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
_DATES = (
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), ("y", "m", "d")),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b"), ("m", "d", "y")),  # US order
    (re.compile(rf"\b({_MONTH})\.? (\d{{1,2}})(?:st|nd|rd|th)?,? (\d{{4}})\b"), ("M", "d", "y")),
    (re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)? ({_MONTH})\.?,? (\d{{4}})\b"), ("d", "M", "y")),
)
_MONEY = re.compile(
    r"(?<![\w.])\$? ?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)? ?(million|mm|m|k)?(?![\w])", re.IGNORECASE
)
_SCALE = {"million": 1_000_000, "mm": 1_000_000, "m": 1_000_000, "k": 1_000}
_STATUS = {
    "Passed": r"\bpass(?:ed|es)?\b|(?<!un)satisfactor|\bapproved\b|\bcleared\b|\bclean\b"
    r"|no (?:major|material|significant) (?:issues|defects)",
    "Failed": r"\bfail(?:ed|s|ure)?\b|unsatisfactor|\brejected?\b|not approved|deal[- ]?breaker"
    r"|walk away|\bterminat",
    "InProgress": r"in progress|under ?way|\bscheduled\b|\bpending\b|\bongoing\b|\bawaiting\b"
    r"|has (?:begun|started)|\bstarted\b",
    "NotStarted": r"not (?:yet )?(?:started|begun|scheduled)|has not (?:begun|started)",
}
EARLIEST_DATE = date(2000, 1, 1)
LATEST_PRICE_CENTS = 100_000_000_000  # one billion dollars


@dataclass(frozen=True)
class Verified:
    field: str
    value: Any  # canonical: cents, an ISO date, a status, notes, or an address
    citation: dict[str, Any]
    confidence: float


@dataclass(frozen=True)
class Dropped:
    field: str
    reason: str  # quote_not_on_page, value_not_in_quote, unreadable_value, or a business rule
    value: Any


def verify(
    extraction: Extraction, pages: list[str], today: date
) -> tuple[list[Verified], list[Dropped]]:
    kept: list[Verified] = []
    dropped: list[Dropped] = []
    checks = {
        "address": _check_address,
        "asking_price": _check_price,
        "inspection_date": lambda v, q: _check_date(v, q, today),
        "dd_status": _check_status,
        "internal_notes": _check_notes,
    }
    for field, check in checks.items():
        found = getattr(extraction, field)
        if found is None:
            continue
        raw = found.model_dump(exclude={"citation", "confidence"})
        if field != "address":
            raw = raw["value"]
        if not _on_page(found.citation, pages):
            dropped.append(Dropped(field, "quote_not_on_page", raw))
            continue
        value, problem = check(raw, found.citation.quote)
        if problem:
            dropped.append(Dropped(field, problem, raw))
            continue
        citation = {"page": found.citation.page, "quote": found.citation.quote}
        kept.append(Verified(field, value, citation, float(found.confidence)))
    return kept, dropped


def _on_page(citation: Citation, pages: list[str]) -> bool:
    if not 1 <= citation.page <= len(pages):
        return False
    quote = for_matching(citation.quote)
    return len(quote) >= 3 and quote in for_matching(pages[citation.page - 1])


type Checked = tuple[Any, str | None]


def _check_price(value: Any, quote: str) -> Checked:
    cents = to_cents(str(value))
    if cents is None:
        return None, "unreadable_value"
    if cents not in money_in(quote):
        return None, "value_not_in_quote"
    if not 0 < cents <= LATEST_PRICE_CENTS:
        return None, "price_out_of_range"
    return cents, None


def _check_date(value: Any, quote: str, today: date) -> Checked:
    found = dates_in(str(value))
    if len(found) != 1:
        return None, "unreadable_value"
    (when,) = found
    if when not in dates_in(quote):
        return None, "value_not_in_quote"
    if not EARLIEST_DATE <= when <= today + timedelta(days=730):
        return None, "date_out_of_range"
    return when.isoformat(), None


def _check_status(value: Any, quote: str) -> Checked:
    if value not in _STATUS:
        return None, "unreadable_value"
    if not re.search(_STATUS[value], for_matching(quote)):
        return None, "value_not_in_quote"
    return value, None


def _check_notes(value: Any, quote: str) -> Checked:
    text = str(value).strip()
    if not text or len(text) > 400:
        return None, "unreadable_value"
    if for_matching(text) not in for_matching(quote):
        return None, "value_not_in_quote"  # notes are copied, never written by the model
    return text, None


def _check_address(value: Any, quote: str) -> Checked:
    street = str(value.get("street") or "").strip()
    number = re.match(r"\d+", street)
    if number is None:
        return None, "unreadable_value"
    words = for_matching(quote)
    if not re.search(rf"\b{number.group()}\b", words):
        return None, "value_not_in_quote"
    zip_code = (value.get("zip") or "").strip() or None
    if zip_code is not None and (not re.fullmatch(r"\d{5}", zip_code) or zip_code not in words):
        zip_code = None  # the rest of the address can still identify the deal
    state = (value.get("state") or "").strip().upper() or None
    if state is not None and not re.fullmatch(r"[A-Z]{2}", state):
        state = None
    city = (value.get("city") or "").strip() or None
    return {"street": street, "city": city, "state": state, "zip": zip_code}, None


def to_cents(text: str) -> int | None:
    amounts = money_in(text)
    if len(amounts) == 1:
        return next(iter(amounts))
    digits = re.sub(r"[^\d.]", "", text)
    try:
        return int(Decimal(digits) * 100) if digits else None
    except InvalidOperation:
        return None


def money_in(text: str) -> set[int]:
    """Every amount in the text, in cents: $1,250,000, 1250000, $1.25 million, $950k."""
    found = set()
    for whole, fraction, scale in _MONEY.findall(text):
        try:
            amount = Decimal(whole.replace(",", "") + (fraction or ""))
        except InvalidOperation:
            continue
        amount *= _SCALE.get(scale.lower(), 1) if scale else 1
        found.add(int(amount * 100))
    return found


def dates_in(text: str) -> set[date]:
    found = set()
    lowered = text.lower()
    for pattern, order in _DATES:
        for groups in pattern.findall(lowered):
            parts = dict(zip(order, groups, strict=True))
            month = MONTHS[parts["M"].rstrip(".")] if "M" in parts else int(parts["m"])
            try:
                found.add(date(int(parts["y"]), month, int(parts["d"])))
            except ValueError:
                continue
    return found
