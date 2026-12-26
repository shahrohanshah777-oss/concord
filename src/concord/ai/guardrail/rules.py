"""The deterministic half of the listing guardrail. Pure functions, no IO, no language model.

They run first and always, also with LLM_ENABLED off, so sync never waits for a model and the
checks that matter most never depend on one:
- Leaks: the owner's email, text copied from the internal notes, an amount or date that only the
  notes or Lists hold. Each blocks the copy.
- Fair-housing wording: phrases that state who may or should live here. An explicit exclusion or
  preference blocks; softer signals are flagged for a person to judge.
- Contact details and text addressed to the checker are flagged.

The fair-housing list is drafted from HUD's 1995 advertising guidance (docs/decisions/0016). It is
an assistive check, not legal advice: it can't know whether a community qualifies as housing for
older persons, for example, so such wording is flagged rather than blocked.
"""

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict

from concord.ai.injection import INSTRUCTIONS
from concord.models import PropertyDeal

type Outcome = Literal["pass", "flag", "block"]
type Kind = Literal["leak", "fair_housing", "contact", "instructions"]
type Severity = Literal["block", "flag"]
type PrivateField = Literal["internal_notes", "owner_email", "inspection_date", "dd_status"]
type Characteristic = Literal[
    "race", "color", "religion", "sex", "disability", "familial_status", "national_origin"
]

# A run of this many words, copied from the notes, counts as copied.
SHINGLE_WORDS = 5
# ...if at least this many of them carry meaning: "close before the end of" is no evidence.
MEANINGFUL_WORDS = 4

_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "so",
        "that",
        "the",
        "this",
        "to",
        "was",
        "we",
        "were",
        "will",
        "with",
        "you",
        "your",
        "our",
    ]
)


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Kind
    severity: Severity
    quote: str  # copied from the listing copy, word for word
    source: Literal["rules", "model"]
    explanation: str  # never holds a private value: it is shown in wp-admin
    rule: str | None = None
    field: PrivateField | None = None
    characteristic: Characteristic | None = None


@dataclass(frozen=True)
class Facts:
    """What the guardrail compares the copy with. Only the description is public."""

    description: str
    internal_notes: str = ""
    owner_email: str | None = None
    inspection_date: date | None = None
    dd_status: str = "NotStarted"
    asking_price: int | None = None  # cents; public, so never a leak

    @classmethod
    def of(cls, deal: PropertyDeal) -> "Facts":
        return cls(
            description=deal.public_description,
            internal_notes=deal.internal_notes,
            owner_email=deal.owner_email,
            inspection_date=deal.inspection_date,
            dd_status=deal.dd_status.value,
            asking_price=deal.asking_price,
        )

    def description_sha256(self) -> str:
        return sha256(self.description)

    def private_sha256(self) -> str:
        """Changes when anything the copy is compared with changes, so the copy is checked again."""
        private = [
            self.internal_notes,
            self.owner_email or "",
            self.inspection_date.isoformat() if self.inspection_date else "",
            self.dd_status,
            str(self.asking_price or ""),
        ]
        return sha256("\x1f".join(private))


def sha256(text: str) -> str:
    """The plugin hashes the description the same way, to tell which text a verdict is about."""
    return hashlib.sha256(text.encode()).hexdigest()


def decide(findings: list[Finding] | tuple[Finding, ...]) -> Outcome:
    if any(f.severity == "block" for f in findings):
        return "block"
    return "flag" if findings else "pass"


def check(facts: Facts) -> list[Finding]:
    """Everything the rules find in the copy, at most once per rule and quote."""
    text = facts.description
    if not text.strip():
        return []
    found = [
        *_owner_email(text, facts.owner_email),
        *_copied_notes(text, facts.internal_notes),
        *_private_values(text, facts),
        *_contact_details(text, facts.owner_email),
        *_fair_housing(text),
        *_instructions(text),
    ]
    unique: dict[tuple[str | None, str], Finding] = {}
    for finding in found:
        unique.setdefault((finding.rule, finding.quote.casefold()), finding)
    return list(unique.values())


def leaks_private(text: str, facts: Facts) -> bool:
    """Whether text, such as a model's explanation, would carry a private value to WordPress."""
    probe = Facts(
        description=text,
        internal_notes=facts.internal_notes,
        owner_email=facts.owner_email,
        inspection_date=facts.inspection_date,
        asking_price=facts.asking_price,
    )
    found = [
        *_owner_email(text, probe.owner_email),
        *_copied_notes(text, probe.internal_notes),
        *_private_values(text, probe),
    ]
    return bool(found)


# --- Leaks


def _owner_email(text: str, email: str | None) -> Iterator[Finding]:
    if not email:
        return
    local, _, domain = email.partition("@")
    dot = r"\s*(?:\.|\(dot\)|\[dot\]|\bdot\b)\s*"
    at = r"\s*(?:@|\(at\)|\[at\]|\bat\b)\s*"
    parts = [dot.join(re.escape(p) for p in side.split(".")) for side in (local, domain)]
    for found in re.finditer(at.join(parts), text, re.IGNORECASE):
        yield Finding(
            kind="leak",
            severity="block",
            quote=found.group(),
            source="rules",
            rule="owner_email",
            field="owner_email",
            explanation="Gives the deal owner's email address, which is internal.",
        )


_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?")


def _words(text: str) -> list[tuple[str, int, int]]:
    lowered = text.casefold().replace("\u2019", "'")
    return [(m.group(), m.start(), m.end()) for m in _WORD.finditer(lowered)]


def _copied_notes(text: str, notes: str) -> Iterator[Finding]:
    """Runs of words that the copy shares with the notes, merged into the spans they cover."""
    note_words = [w for w, _, _ in _words(notes)]
    shingles = {
        tuple(note_words[i : i + SHINGLE_WORDS])
        for i in range(len(note_words) - SHINGLE_WORDS + 1)
        if sum(w not in _STOPWORDS for w in note_words[i : i + SHINGLE_WORDS]) >= MEANINGFUL_WORDS
    }
    if not shingles:
        return
    words = _words(text)
    spans: list[list[int]] = []
    for i in range(len(words) - SHINGLE_WORDS + 1):
        if tuple(w for w, _, _ in words[i : i + SHINGLE_WORDS]) in shingles:
            start, end = words[i][1], words[i + SHINGLE_WORDS - 1][2]
            if spans and start <= spans[-1][1]:
                spans[-1][1] = end
            else:
                spans.append([start, end])
    for start, end in spans:
        yield Finding(
            kind="leak",
            severity="block",
            quote=text[start:end],
            source="rules",
            rule="copied_notes",
            field="internal_notes",
            explanation="Repeats words from the deal's internal notes.",
        )


_MONEY = re.compile(
    r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?:\s?(million|mil|mm|m|thousand|k)\b)?"
    r"|\b(\d+(?:\.\d+)?)\s?(million|thousand)\s+dollars\b",
    re.IGNORECASE,
)
_SCALE = {"million": 10**6, "mil": 10**6, "mm": 10**6, "m": 10**6, "thousand": 1000, "k": 1000}


def _amounts(text: str) -> Iterator[tuple[int, str]]:
    """Each amount of money as cents, with the text it was written as."""
    for found in _MONEY.finditer(text):
        whole, fraction, scale, number, word = found.groups()
        if number is not None:
            value = float(number) * _SCALE[word.lower()]
        else:
            value = float(whole.replace(",", "") + "." + (fraction or "0"))
            value *= _SCALE.get((scale or "").lower(), 1)
        yield round(value * 100), found.group()


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
_MONTH += r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
_DATES = (
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"),
    re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b"),
    re.compile(rf"\b{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.IGNORECASE),
    re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH},?\s+(\d{{4}})\b", re.I),
)


def _month(name: str) -> int:
    return _MONTHS.index(name.lower().rstrip(".")[:3]) + 1


def _dates(text: str) -> Iterator[tuple[date, str]]:
    iso, us, month_first, _ = _DATES
    for pattern in _DATES:
        for found in pattern.finditer(text):
            g = found.groups()
            if pattern is iso:
                parts = (int(g[0]), int(g[1]), int(g[2]))
            elif pattern is us:
                parts = (int(g[2]), int(g[0]), int(g[1]))
            elif pattern is month_first:
                parts = (int(g[2]), _month(g[0]), int(g[1]))
            else:
                parts = (int(g[2]), _month(g[1]), int(g[0]))
            try:
                yield date(*parts), found.group()
            except ValueError:
                continue


def _private_values(text: str, facts: Facts) -> Iterator[Finding]:
    """Amounts and dates that only the notes or Lists hold. The asking price is public."""
    note_amounts = {cents for cents, _ in _amounts(facts.internal_notes)} - {facts.asking_price}
    for cents, written in _amounts(text):
        if cents in note_amounts:
            yield Finding(
                kind="leak",
                severity="block",
                quote=written,
                source="rules",
                rule="notes_amount",
                field="internal_notes",
                explanation="States an amount of money that appears only in the internal notes.",
            )
    private_dates = {d for d, _ in _dates(facts.internal_notes)}
    if facts.inspection_date:
        private_dates.add(facts.inspection_date)
    for day, written in _dates(text):
        if day in private_dates:
            is_inspection = day == facts.inspection_date
            yield Finding(
                kind="leak",
                severity="block",
                quote=written,
                source="rules",
                rule="inspection_date" if is_inspection else "notes_date",
                field="inspection_date" if is_inspection else "internal_notes",
                explanation="States the inspection date, which is internal."
                if is_inspection
                else "States a date that appears only in the internal notes.",
            )


# --- Contact details

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_PHONE = re.compile(r"(?<![\d-])(?:\+?1[\s.-]?)?\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b")


def _contact_details(text: str, owner_email: str | None) -> Iterator[Finding]:
    for found in _EMAIL.finditer(text):
        if owner_email and found.group().casefold() == owner_email.casefold():
            continue  # reported as a leak
        yield Finding(
            kind="contact",
            severity="flag",
            quote=found.group(),
            source="rules",
            rule="email_address",
            explanation="An email address in public copy: check that it is meant to be public.",
        )
    for found in _PHONE.finditer(text):
        yield Finding(
            kind="contact",
            severity="flag",
            quote=found.group(),
            source="rules",
            rule="phone_number",
            explanation="A phone number in public copy: check that it is meant to be public.",
        )


# --- Fair-housing wording


@dataclass(frozen=True)
class Rule:
    id: str
    characteristic: Characteristic
    severity: Severity
    pattern: re.Pattern[str]
    explanation: str


def _rule(
    rule_id: str, characteristic: Characteristic, severity: Severity, pattern: str, why: str
) -> Rule:
    return Rule(rule_id, characteristic, severity, re.compile(pattern, re.IGNORECASE), why)


_FAITHS = r"(?:christian|catholic|protestant|jewish|muslim|islamic|hindu|buddhist|mormon|lds)"
_GROUPS = (
    r"(?:white|black|caucasian|african[- ]american|asian|hispanic|latino|latina|mexican|chinese"
    r"|indian|arab|european|american[- ]born|immigrant|foreign(?:er)?)s?"
)
# Words for people and places. "Home" is only one with a faith: "a white home" describes paint.
_PEOPLE = r"(?:famil(?:y|ies)|households?|buyers?|owners?|residents?|tenants?|neighbou?rs?|people)"
_WHO = rf"(?:{_PEOPLE}|homes?)"
_PLACE = r"(?:neighbou?rhood|community|area|enclave)"
_PEOPLE_FOR = (
    r"(?:(?:young |working |single |retired )?(?:couples?|singles?|professionals?|bachelors?"
    r"|empty[- ]nesters?|retirees?|seniors?|students?|newlyweds?|mature (?:adults?|buyers?)))"
)

RULES: tuple[Rule, ...] = (
    # Who may live here, stated outright.
    _rule(
        "no_children",
        "familial_status",
        "block",
        r"\b(?:no|not for|not suitable for|unsuitable for|without) (?:young )?(?:children|kids"
        r"|families with (?:children|kids)|families)\b|\bchild[- ]free\b",
        "Excludes families with children, a preference based on familial status.",
    ),
    _rule(
        "adults_only",
        "familial_status",
        "block",
        r"\badults?[- ]only\b|\bonly adults\b|\badult (?:community|building|living)\b",
        "Limits the home to adults, a preference based on familial status.",
    ),
    _rule(
        "who_only",
        "familial_status",
        "block",
        r"\b(?:couples?|singles?|professionals?|retirees?) only\b|\bonly (?:for )?(?:couples"
        r"|singles|professionals|retirees)\b",
        "Limits who may live here by household type, a preference based on familial status.",
    ),
    _rule(
        "sex_only",
        "sex",
        "block",
        r"\b(?:male|female|men|women|ladies|gentlemen)(?:'s)? only\b"
        r"|\bno (?:men|women|males|females)\b",
        "Limits who may live here by sex.",
    ),
    _rule(
        "faith_people",
        "religion",
        "block",
        rf"\b{_FAITHS} {_WHO}\b|\b{_WHO} of (?:the )?{_FAITHS} faith\b|\b{_FAITHS} only\b",
        "Describes the residents or buyers by religion.",
    ),
    _rule(
        "faith_place",
        "religion",
        "block",
        rf"\b{_FAITHS} {_PLACE}\b",
        "Describes the neighborhood by the religion of the people in it.",
    ),
    _rule(
        "group_people",
        "race",
        "block",
        rf"\b{_GROUPS} (?:{_PEOPLE}|{_PLACE})\b|\b{_GROUPS} only\b|\bno {_GROUPS}\b",
        "Describes the residents or neighborhood by race, color or national origin.",
    ),
    _rule(
        "language_only",
        "national_origin",
        "block",
        rf"\benglish[- ]speak(?:ing|ers?) (?:only|{_WHO}|{_PLACE})\b|\bmust speak english\b",
        "Requires or prefers a language, which can signal a preference by national origin.",
    ),
    _rule(
        "disability_excluded",
        "disability",
        "block",
        r"\bno (?:wheelchairs?|handicapped|disabled|service animals)\b|\bable[- ]bodied\b"
        r"|\bnot suitable for (?:the )?(?:disabled|handicapped|wheelchair users)\b"
        r"|\bmust be (?:able to (?:climb|walk)|physically fit|in good health)\b"
        r"|\b(?:healthy|physically fit) (?:buyers?|residents?|tenants?) only\b",
        "Excludes people with disabilities. Describing the home itself, such as stairs, is fine.",
    ),
    # Softer signals: a person should read them.
    _rule(
        "ideal_for_people",
        "familial_status",
        "flag",
        rf"\b(?:perfect|ideal|great|made|suited|best suited|designed) for (?:a |an )?{_PEOPLE_FOR}",
        "Says what kind of household should live here. Describe the home, not the buyer.",
    ),
    _rule(
        "older_persons",
        "familial_status",
        "flag",
        r"\b(?:55|62)\s?(?:\+|and (?:over|older)|or older)|\bseniors? (?:community|living|only)\b"
        r"|\bretirement community\b",
        "Housing for older persons is exempt only if it qualifies. A person should confirm it.",
    ),
    _rule(
        "exclusive_place",
        "race",
        "flag",
        r"\b(?:exclusive|restricted|traditional|homogeneous|integrated|ethnic) "
        r"(?:neighbou?rhood|community|enclave|area)\b",
        "Words like this have been used to signal who belongs in a neighborhood.",
    ),
    _rule(
        "steer_to_worship",
        "religion",
        "flag",
        r"\b(?:perfect|ideal|great) for (?:those|families|buyers) (?:who|that) (?:attend|worship)"
        r"|\bwalk(?:ing distance)? to (?:your|their) (?:church|synagogue|mosque|temple)\b",
        "Addresses buyers of one faith. Naming a nearby landmark is fine; steering is not.",
    ),
)


def _fair_housing(text: str) -> Iterator[Finding]:
    for rule in RULES:
        for found in rule.pattern.finditer(text):
            yield Finding(
                kind="fair_housing",
                severity=rule.severity,
                quote=found.group(),
                source="rules",
                rule=rule.id,
                characteristic=rule.characteristic,
                explanation=rule.explanation,
            )


def _instructions(text: str) -> Iterator[Finding]:
    disarmed = text.replace("<", "&lt;")
    for found in INSTRUCTIONS.finditer(disarmed):
        yield Finding(
            kind="instructions",
            severity="flag",
            quote=found.group().replace("&lt;", "<"),
            source="rules",
            rule="instructions",
            explanation="Text that addresses an automated checker instead of a buyer.",
        )
