"""Decides what has to happen after looking at a record in one system. Pure functions, no IO."""

import hashlib
import json
from dataclasses import dataclass, field

from concord.models import Fields, PropertyDeal, System
from concord.ownership import fields_owned_by, fields_written_to


@dataclass(frozen=True)
class Link:
    """What we know about our writes to the system we just looked at."""

    # Hash of the fields in our last confirmed write.
    last_written_hash: str | None = None
    # A write is waiting or in flight, or was confirmed while we were looking. Then we can't tell
    # whether what we saw is from before or after it.
    write_in_doubt: bool = False


@dataclass(frozen=True)
class Plan:
    deal: PropertyDeal
    write_to: frozenset[System] = frozenset()
    # field -> {"kept": the owner's value, "rejected": the value found}
    conflicts: Fields = field(default_factory=dict)
    # What differs because our newer write failed for good. Sending it again from here would fail
    # again, once for every event, so it waits in the dead-letter queue or for reconciliation.
    undelivered: Fields = field(default_factory=dict)
    # Something is different that we can't judge yet. Look again once our write is settled.
    look_again: bool = False


def as_json(deal: PropertyDeal) -> Fields:
    """Every syncable field, including the derived ones, as plain JSON values."""
    return deal.model_dump(mode="json", exclude={"deal_id"}) | {"published": deal.published}


def fields_for(deal: PropertyDeal, target: System) -> Fields:
    """What Concord writes to this system: all of it, every time."""
    values = as_json(deal)
    return {name: values[name] for name in sorted(fields_written_to(target))}


def fields_hash(fields: Fields) -> str:
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def changes_between(before: PropertyDeal, after: PropertyDeal) -> Fields:
    old, new = as_json(before), as_json(after)
    return {name: {"from": old[name], "to": new[name]} for name in new if old[name] != new[name]}


def changed_targets(
    before: PropertyDeal | None, after: PropertyDeal, source: System
) -> frozenset[System]:
    """The other systems that hold a field which just changed. All of them for a new deal."""
    others = frozenset(System) - {source}
    if before is None:
        return others
    return frozenset(s for s in others if fields_for(before, s) != fields_for(after, s))


def plan_sync(source: System, found: Fields, deal: PropertyDeal, link: Link, *, new: bool) -> Plan:
    """Accept the fields that `source` owns, and correct the ones it doesn't.

    `found` is the record's current state there. Raises ValidationError for an invalid owned value.
    The table in docs/decisions/0004 explains the cases for the fields that Concord writes.
    """
    owned = {name: found[name] for name in fields_owned_by(source)}
    after = PropertyDeal.model_validate(deal.model_dump(mode="json") | owned)
    write_to = changed_targets(None if new else deal, after, source)

    wanted = fields_for(after, source)
    present = {name: found[name] for name in wanted}
    if present == wanted:
        return Plan(after, write_to)
    if link.write_in_doubt:
        return Plan(after, write_to, look_again=True)
    if link.last_written_hash is None:
        return Plan(after, write_to | {source})  # we never wrote here, so it's no one's mistake
    differences = {
        name: {"kept": wanted[name], "rejected": present[name]}
        for name in wanted
        if present[name] != wanted[name]
    }
    if link.last_written_hash == fields_hash(present):
        return Plan(after, write_to, undelivered=differences)  # nobody touched it since
    return Plan(after, write_to | {source}, differences)
