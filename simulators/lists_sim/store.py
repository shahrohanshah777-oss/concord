"""List items, their columns, and the change feed behind the delta endpoint."""

from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from itertools import count
from random import Random
from time import time
from uuid import uuid4

from simulators.shared.faults import Faults, Rate

STAGES = ("Lead", "UnderReview", "Listed", "UnderContract", "Sold", "Withdrawn")
DD_STATUSES = ("NotStarted", "InProgress", "Passed", "Failed")

TEXT, NUMBER, DATE = "text", "number", "date"

type Value = str | int | float | None

# The list's columns. A tuple lists the choices of a choice column.
COLUMNS: dict[str, str | tuple[str, ...]] = {
    "Title": TEXT,
    "ConcordDealId": TEXT,
    "Street": TEXT,
    "City": TEXT,
    "State": TEXT,
    "Zip": TEXT,
    "AskingPrice": NUMBER,
    "Stage": STAGES,
    "OwnerEmail": TEXT,
    "DdStatus": DD_STATUSES,
    "InspectionDate": DATE,
    "InternalNotes": TEXT,
    "PublicDescription": TEXT,
    "PhotoUrls": TEXT,
}


class ListsFaults(Faults):
    # Before a write with If-Match, somebody else saves the item, so its eTag no longer matches.
    conflict_rate: Rate = 0


def timestamp(at: datetime) -> str:
    """Whole seconds, as in every example in the Graph docs."""
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Item:
    id: int
    fields: dict[str, Value]
    created: datetime
    modified: datetime
    modified_by: dict[str, dict[str, str]]
    change: int  # position in the list's change feed
    version: int = 1
    deleted: bool = False
    guid: str = field(default_factory=lambda: str(uuid4()).upper())
    before: "Item | None" = None  # as it was before its last change, for stale reads

    @property
    def etag(self) -> str:
        return f'"{{{self.guid}}},{self.version}"'


APPLICATION = {"application": {"displayName": "Concord"}}
PERSON = {"user": {"displayName": "Adele Vance"}}


@dataclass
class ItemStore:
    items: dict[int, Item] = field(default_factory=dict)  # includes deleted items
    last_change: int = 0
    # Like the real list, never use an id twice. Starting at the clock ensures that across restarts.
    _ids: "count[int]" = field(default_factory=lambda: count(int(time())))

    def get(self, item_id: int) -> Item | None:
        item = self.items.get(item_id)
        return None if item is None or item.deleted else item

    def active(self) -> list[Item]:
        return [item for item in self.items.values() if not item.deleted]

    def changed_since(self, change: int) -> list[Item]:
        """Each changed item once, oldest change first. A full read leaves out deleted items."""
        changed = [item for item in self.items.values() if item.change > change]
        if change == 0:
            changed = [item for item in changed if not item.deleted]
        return sorted(changed, key=lambda item: item.change)

    def create(self, fields: dict[str, Value]) -> Item:
        now = datetime.now(UTC)
        item = Item(
            next(self._ids), _without_empty(fields), now, now, APPLICATION, self._next_change()
        )
        self.items[item.id] = item
        return item

    def update(self, item: Item, changes: dict[str, Value], *, by_user: bool) -> None:
        """Every save counts as a change, even one that leaves all values as they were."""
        item.before = replace(item, before=None)
        item.fields = _without_empty(item.fields | changes)
        item.modified = datetime.now(UTC)
        item.modified_by = PERSON if by_user else APPLICATION
        item.version += 1
        item.change = self._next_change()

    def delete(self, item: Item) -> None:
        item.deleted = True
        item.change = self._next_change()

    def _next_change(self) -> int:
        self.last_change += 1
        return self.last_change


def _without_empty(fields: dict[str, Value]) -> dict[str, Value]:
    return {name: value for name, value in fields.items() if value is not None}


def clean(fields: dict[str, Value]) -> dict[str, Value]:
    """Check every value against its column. Raises ValueError with the first problem."""
    return {name: _clean_value(name, value) for name, value in fields.items()}


def _clean_value(name: str, value: Value) -> Value:
    if name not in COLUMNS:
        raise ValueError(f"Field '{name}' is not recognized")
    kind = COLUMNS[name]
    if value is None:
        return None
    if kind == NUMBER:
        if isinstance(value, str):
            raise ValueError(f"Field '{name}' needs a number")
        return value
    if not isinstance(value, str):
        raise ValueError(f"Field '{name}' needs a string")
    if kind == DATE:
        day = date.fromisoformat(value[:10])
        return f"{day.isoformat()}T00:00:00Z"
    if isinstance(kind, tuple) and value not in kind:
        raise ValueError(f"'{value}' is not a choice of field '{name}'")
    return value


def random_edit(random: Random) -> dict[str, Value]:
    """A change a person might make, including to columns that Lists doesn't own."""
    day = date(2027, 1, 1) + timedelta(days=random.randrange(365))
    edits: dict[str, Value] = {
        "DdStatus": random.choice(DD_STATUSES),
        "InspectionDate": f"{day.isoformat()}T00:00:00Z",
        "InternalNotes": f"Internal note {random.randint(1, 10_000)}",
        "AskingPrice": random.randint(100, 2_000) * 1000,
        "Stage": random.choice(STAGES),
        "PublicDescription": f"Edited description {random.randint(1, 10_000)}",
    }
    name = random.choice(sorted(edits))
    return {name: edits[name]}
