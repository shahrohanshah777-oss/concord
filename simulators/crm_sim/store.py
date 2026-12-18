"""Deals, their properties, and the validation HubSpot would apply to them."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from itertools import count
from random import Random
from time import time

STAGES = ("lead", "under_review", "listed", "under_contract", "sold", "withdrawn")
DD_STATUSES = ("not_started", "in_progress", "passed", "failed")

TEXT, NUMBER = "text", "number"

# The account's property definitions: HubSpot's own deal properties plus the custom ones Concord
# needs. A tuple lists the allowed options.
PROPERTIES: dict[str, str | tuple[str, ...]] = {
    "dealname": TEXT,
    "pipeline": ("acquisitions",),
    "dealstage": STAGES,
    "amount": NUMBER,
    "street": TEXT,
    "city": TEXT,
    "state": TEXT,
    "zip": TEXT,
    "owner_email": TEXT,
    "dd_status": DD_STATUSES,
    "concord_deal_id": TEXT,
}
UNIQUE_PROPERTIES = frozenset({"concord_deal_id"})
READ_ONLY_PROPERTIES = frozenset({"createdate", "hs_lastmodifieddate", "hs_object_id"})
REQUIRED_PROPERTIES = ("dealname", "dealstage")


def timestamp(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Problem:
    """One entry of the `errors` list in a 400 response."""

    message: str
    code: str
    property_name: str


@dataclass
class Deal:
    id: str
    properties: dict[str, str]
    created: datetime
    updated: datetime
    before: "Deal | None" = None  # as it was before its last change, for stale reads

    def all_properties(self) -> dict[str, str]:
        return self.properties | {
            "createdate": timestamp(self.created),
            "hs_lastmodifieddate": timestamp(self.updated),
            "hs_object_id": self.id,
        }


@dataclass
class DealStore:
    deals: dict[str, Deal] = field(default_factory=dict)
    # Like the real CRM, never use an id twice. Starting at the clock ensures that across restarts.
    _ids: "count[int]" = field(default_factory=lambda: count(int(time() * 1000)))

    def find(self, value: str, id_property: str | None = None) -> Deal | None:
        if id_property is None:
            return self.deals.get(value)
        matches = (d for d in self.deals.values() if d.properties.get(id_property) == value)
        return next(matches, None)

    def validate(self, changes: dict[str, str], deal: Deal | None = None) -> list[Problem]:
        problems = []
        for name, value in changes.items():
            if name in READ_ONLY_PROPERTIES:
                problems.append(Problem(f'"{name}" is read only', "READ_ONLY_VALUE", name))
            elif name not in PROPERTIES:
                message = f'Property "{name}" does not exist'
                problems.append(Problem(message, "PROPERTY_DOESNT_EXIST", name))
            elif value:
                problems += self._validate_value(name, value, deal)
        return problems

    def _validate_value(self, name: str, value: str, deal: Deal | None) -> list[Problem]:
        kind = PROPERTIES[name]
        if isinstance(kind, tuple) and value not in kind:
            message = f'"{value}" is not one of the allowed options: {", ".join(kind)}'
            return [Problem(message, "INVALID_OPTION", name)]
        if kind == NUMBER and not _is_number(value):
            return [Problem(f'"{value}" is not a valid number', "INVALID_NUMBER", name)]
        if name in UNIQUE_PROPERTIES:
            holder = self.find(value, name)
            if holder is not None and holder is not deal:
                message = f'A deal with {name} "{value}" already exists: {holder.id}'
                return [Problem(message, "DUPLICATE_VALUE", name)]
        return []

    def create(self, properties: dict[str, str]) -> Deal:
        now = datetime.now(UTC)
        values = {name: value for name, value in properties.items() if value}
        deal = Deal(str(next(self._ids)), {"pipeline": "acquisitions"} | values, now, now)
        self.deals[deal.id] = deal
        return deal

    def update(self, deal: Deal, changes: dict[str, str]) -> dict[str, str]:
        """Apply the changes and return only those that altered something. "" clears a value."""
        changed = {k: v for k, v in changes.items() if deal.properties.get(k, "") != v}
        if changed:
            deal.before = Deal(deal.id, deal.properties, deal.created, deal.updated)
            merged = deal.properties | changed
            deal.properties = {name: value for name, value in merged.items() if value}
            deal.updated = datetime.now(UTC)
        return changed

    def delete(self, deal: Deal) -> None:
        del self.deals[deal.id]


def _is_number(value: str) -> bool:
    try:
        return Decimal(value).is_finite()
    except InvalidOperation:
        return False


def random_edit(random: Random) -> dict[str, str]:
    """A change a person might make, including to dd_status, which the CRM doesn't own."""
    edits = {
        "dealstage": random.choice(STAGES),
        "amount": f"{random.randint(100, 2_000) * 1000}.00",
        "street": f"{random.randint(1, 999)} Elm St",
        "owner_email": f"agent{random.randint(1, 20)}@example.com",
        "dd_status": random.choice(DD_STATUSES),
    }
    name = random.choice(sorted(edits))
    return {name: edits[name]}
