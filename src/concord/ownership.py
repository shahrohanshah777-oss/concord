"""Who may change each field, and where its value is copied to.

This table is the only place the rules live: the planner, the reconciler and the README all read it.
The reasons behind it are in docs/decisions/0003-single-writer-ownership.md.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from concord.models import System


@dataclass(frozen=True)
class FieldRule:
    flows_to: frozenset[System]
    owner: System | None = None
    derived_from: str | None = None  # set instead of owner when Concord computes the value


CRM, LISTS, WORDPRESS = System.CRM, System.LISTS, System.WORDPRESS

OWNERSHIP: Mapping[str, FieldRule] = MappingProxyType(
    {
        "address": FieldRule(owner=CRM, flows_to=frozenset({LISTS, WORDPRESS})),
        "asking_price": FieldRule(owner=CRM, flows_to=frozenset({LISTS, WORDPRESS})),
        "stage": FieldRule(owner=CRM, flows_to=frozenset({LISTS, WORDPRESS})),
        "owner_email": FieldRule(owner=CRM, flows_to=frozenset({LISTS})),
        "dd_status": FieldRule(owner=LISTS, flows_to=frozenset({CRM})),
        # Lists only: flows nowhere, and must never reach WordPress.
        "inspection_date": FieldRule(owner=LISTS, flows_to=frozenset()),
        "internal_notes": FieldRule(owner=LISTS, flows_to=frozenset()),
        "public_description": FieldRule(owner=WORDPRESS, flows_to=frozenset({LISTS})),
        "photo_urls": FieldRule(owner=WORDPRESS, flows_to=frozenset({LISTS})),
        "published": FieldRule(derived_from="stage", flows_to=frozenset({WORDPRESS})),
    }
)


def fields_written_to(system: System) -> frozenset[str]:
    """The only fields Concord may ever send to this system."""
    return frozenset(name for name, rule in OWNERSHIP.items() if system in rule.flows_to)


def fields_owned_by(system: System) -> frozenset[str]:
    return frozenset(name for name, rule in OWNERSHIP.items() if rule.owner is system)


_LABELS = {CRM: "CRM", LISTS: "Microsoft Lists", WORDPRESS: "WordPress"}


def markdown_table() -> str:
    """The table as shown in the README. Print it with `python -m concord.ownership`."""
    lines = ["| Field | Owner | Copied to |", "|---|---|---|"]
    for name, rule in OWNERSHIP.items():
        owner = _LABELS[rule.owner] if rule.owner else f"Derived from `{rule.derived_from}`"
        targets = ", ".join(_LABELS[system] for system in System if system in rule.flows_to)
        lines.append(f"| `{name}` | {owner} | {targets or 'Nowhere'} |")
    return "\n".join(lines)


if __name__ == "__main__":
    print(markdown_table())
