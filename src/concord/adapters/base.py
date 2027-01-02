"""What the workers need from a system, and the ways a call to it can fail."""

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from uuid import UUID

from concord.models import Fields


@dataclass(frozen=True)
class Snapshot:
    """A record as it is right now in one system, in canonical fields.

    Values that can't be translated are passed on unchanged. If the system owns the field,
    validation refuses them. If it doesn't, they differ from the owner's value and get corrected.
    """

    external_id: str
    version: int
    deal_id: UUID | None
    fields: Fields

    def content_hash(self) -> str:
        """What the record says, without its version: two copies with one version can differ."""
        content = {"deal_id": self.deal_id, "fields": self.fields}
        return hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class Page:
    """Part of a system's records. `next_page` says where to continue, and is None at the end."""

    snapshots: list[Snapshot]
    next_page: str | None


class CallError(Exception):
    """A call failed. `status` is None if there was no answer."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class PermanentError(CallError):
    """Trying again can't help."""


class RetryableError(CallError):
    """Trying again may help.

    `counts` is False if the failure says nothing about this particular call, such as throttling or
    an outage that is already known. Those don't use up the attempts a write has.
    """

    def __init__(
        self,
        message: str,
        status: int | None = None,
        *,
        counts: bool = True,
        retry_after: float = 0,
    ) -> None:
        super().__init__(message, status)
        self.counts = counts
        self.retry_after = retry_after


class NotSentError(RetryableError):
    """The request never left, because the system is paused or the rate limit is used up."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message, counts=False, retry_after=retry_after)


class RecordGoneError(CallError):
    """The record to write to was deleted, and it isn't ours to recreate."""


class Adapter(Protocol):
    async def fetch(self, external_id: str) -> Snapshot | None:
        """The record's current state, or None if it doesn't exist."""

    async def list_page(self, page: str | None) -> Page:
        """One page of all records there are, starting from the first if `page` is None."""

    async def write(
        self, deal_id: UUID, external_id: str | None, fields: Fields, owned: Fields, key: str
    ) -> str:
        """Make the record hold `fields`, creating it if needed, and return its external id.

        `owned` holds the fields that belong to this system. They are only used to create a record.
        Doing the same write twice must have the same result as doing it once.
        """


def to_cents(amount: Any) -> Any:
    """Dollars, as text or number, to whole cents. Returns the input if that isn't possible."""
    if amount is None or amount == "":
        return None
    try:
        cents = Decimal(str(amount)) * 100
    except InvalidOperation:
        return amount
    return int(cents) if cents.is_finite() and cents == cents.to_integral_value() else amount


def to_dollars(cents: int | None) -> Decimal | None:
    return None if cents is None else Decimal(cents) / 100


def to_uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except ValueError:
        return None
