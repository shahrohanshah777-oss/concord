"""What every system should hold after a history of edits, worked out without Concord's code.

It applies the ownership table in the README to the edits in the order people made them. It
imports nothing from `concord`, so a mistake in the service can't hide in here as well. It knows
each system only by its own field names, the way a person using that system would.

One thing no service can know: what a person typed into a record that was then deleted before its
change was reported. So after a deletion, the owner's fields may come back with any value they
had before, and the check is that every system agrees on it.
"""

from dataclasses import dataclass, field
from typing import Any

# Each system's field names for the parts of a deal it holds, by the deal field they stand for.
CRM = "crm"
LISTS = "lists"
WORDPRESS = "wordpress"

OWNER = {
    "price": CRM,
    "stage": CRM,
    "owner": CRM,
    "dd_status": LISTS,
    "inspection_date": LISTS,
    "internal_notes": LISTS,
    "description": WORDPRESS,
    "photos": WORDPRESS,
}
NAMES = {
    CRM: {
        "amount": "price",
        "dealstage": "stage",
        "owner_email": "owner",
        "dd_status": "dd_status",
    },
    LISTS: {
        "AskingPrice": "price",
        "Stage": "stage",
        "OwnerEmail": "owner",
        "DdStatus": "dd_status",
        "InspectionDate": "inspection_date",
        "InternalNotes": "internal_notes",
        "PublicDescription": "description",
        "PhotoUrls": "photos",
    },
    WORDPRESS: {
        "asking_price": "price",
        "stage": "stage",
        "public_description": "description",
        "photo_urls": "photos",
    },
}
# A new deal, in the deal's own terms: the CRM's values, then everybody else's empty defaults.
NEW_DEAL = {
    "price": 450_000,
    "stage": "Lead",
    "owner": "owner@example.com",
    "dd_status": "NotStarted",
    "inspection_date": None,
    "internal_notes": "",
    "description": "",
    "photos": (),
}
CRM_STAGES = {
    "lead": "Lead",
    "under_review": "UnderReview",
    "listed": "Listed",
    "under_contract": "UnderContract",
    "sold": "Sold",
    "withdrawn": "Withdrawn",
}
CRM_DD_STATUSES = {
    "not_started": "NotStarted",
    "in_progress": "InProgress",
    "passed": "Passed",
    "failed": "Failed",
}
PUBLISHED_STAGES = {"Listed", "UnderContract"}


def to_deal_value(system: str, name: str, value: Any) -> Any:
    """A value as the system stores it, in the deal's terms: dollars, stage names, tuples."""
    match system, name:
        case "crm", "amount":
            return int(float(value))
        case "crm", "dealstage":
            return CRM_STAGES.get(value, value)
        case "crm", "dd_status":
            return CRM_DD_STATUSES.get(value, value)
        case "lists", "AskingPrice":
            return None if value is None else int(value)
        case "lists", "InspectionDate":
            return value[:10] if value else None
        case "lists", "PhotoUrls":
            return tuple(value.splitlines()) if value else ()
        case "wordpress", "asking_price":
            return value // 100
        case "wordpress", "photo_urls":
            return tuple(value)
    return value


@dataclass
class Truth:
    """One deal: the values its fields may end with."""

    street: str
    values: dict[str, set[Any]] = field(default_factory=dict)
    ever: dict[str, set[Any]] = field(default_factory=dict)
    deleted_in_crm: bool = False

    def __post_init__(self) -> None:
        self.values = {name: {value} for name, value in NEW_DEAL.items()}
        self.ever = {name: {value} for name, value in NEW_DEAL.items()}


@dataclass
class Oracle:
    deals: list[Truth] = field(default_factory=list)

    def created(self, street: str) -> None:
        self.deals.append(Truth(street))

    def edited(self, deal: int, system: str, name: str, value: Any) -> None:
        field_name = NAMES[system][name]
        if OWNER[field_name] != system:
            return  # not this system's to change: the owner's value has to come back
        truth = self.deals[deal]
        value = to_deal_value(system, name, value)
        truth.values[field_name] = {value}
        truth.ever[field_name].add(value)

    def deleted(self, deal: int, system: str) -> None:
        truth = self.deals[deal]
        if system == CRM:
            truth.deleted_in_crm = True
        for name, owner in OWNER.items():
            if owner == system:
                truth.values[name] = set(truth.ever[name])

    def stage(self, truth: Truth) -> set[str]:
        return {"Withdrawn"} if truth.deleted_in_crm else truth.values["stage"]


def divergences(
    oracle: Oracle,
    crm: dict[str, dict[str, Any] | None],
    items: list[dict[str, Any]],
    posts: list[dict[str, Any]],
) -> list[str]:
    """Everything that differs from the oracle. Empty means the systems converged.

    `crm` maps each deal's street to its CRM properties, or to None if it was deleted there. `items`
    are the list's items and `posts` WordPress's, each with every field the system stores.
    """
    problems: list[str] = []
    by_street: dict[str, list[dict[str, Any] | None]] = {}
    for item in items:
        by_street.setdefault(f"item {item.get('Street')}", []).append(item)
    for post in posts:
        by_street.setdefault(f"post {post['address']['street']}", []).append(post)
    streets = {truth.street for truth in oracle.deals}
    for key, found in by_street.items():
        if key.split(" ", 1)[1] not in streets:
            problems.append(f"{key}: belongs to no deal")
        if len(found) > 1:
            problems.append(f"{key}: {len(found)} copies")

    for truth in oracle.deals:
        in_list = by_street.get(f"item {truth.street}") or [None]
        in_wordpress = by_street.get(f"post {truth.street}") or [None]
        problems += _check_deal(oracle, truth, crm[truth.street], in_list[0], in_wordpress[0])
    return problems


def _check_deal(
    oracle: Oracle,
    truth: Truth,
    crm: dict[str, Any] | None,
    item: dict[str, Any] | None,
    post: dict[str, Any] | None,
) -> list[str]:
    where = truth.street
    if item is None and post is None and truth.deleted_in_crm:
        return []  # deleted before Concord heard of it
    if item is None or post is None:
        return [
            f"{where}: item {'missing' if item is None else 'there'}, post "
            f"{'missing' if post is None else 'there'}"
        ]

    held = {
        LISTS: {NAMES[LISTS][n]: to_deal_value(LISTS, n, item.get(n)) for n in NAMES[LISTS]},
        WORDPRESS: {
            NAMES[WORDPRESS][n]: to_deal_value(WORDPRESS, n, post[n]) for n in NAMES[WORDPRESS]
        },
    }
    if crm is not None:
        held[CRM] = {NAMES[CRM][n]: to_deal_value(CRM, n, crm[n]) for n in NAMES[CRM]}
    # The text columns of a list come back empty or missing; both mean no text.
    held[LISTS]["internal_notes"] = held[LISTS]["internal_notes"] or ""
    held[LISTS]["description"] = held[LISTS]["description"] or ""

    problems: list[str] = []
    allowed = dict(truth.values, stage=oracle.stage(truth))
    for name, possible in allowed.items():
        seen = {system: values[name] for system, values in held.items() if name in values}
        if len(set(map(repr, seen.values()))) > 1:
            problems.append(f"{where}: {name} differs between systems: {seen}")
        problems += [
            f"{where}: {name} is {value!r} in {system}, expected one of {possible!r}"
            for system, value in seen.items()
            if value not in possible
        ]
    published = held[WORDPRESS]["stage"] in PUBLISHED_STAGES
    if post["published"] != published:
        problems.append(
            f"{where}: published is {post['published']} at stage {held[WORDPRESS]['stage']}"
        )
    private = {"InternalNotes", "internal_notes", "dd_status", "inspection_date"}
    if leaked := private & set(post):
        problems.append(f"{where}: WordPress holds {sorted(leaked)}")
    if crm is not None and crm.get("concord_deal_id") != item.get("ConcordDealId"):
        problems.append(f"{where}: the CRM and the list name different deals")
    if item.get("ConcordDealId") != post["deal_id"]:
        problems.append(f"{where}: the list and WordPress name different deals")
    if crm is None and not truth.deleted_in_crm:
        problems.append(f"{where}: gone from the CRM")
    return problems
