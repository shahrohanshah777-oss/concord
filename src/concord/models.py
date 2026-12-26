"""The canonical record that Concord keeps consistent, and the systems that hold it."""

from datetime import date
from enum import StrEnum
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

# Canonical field names and their values as plain JSON.
type Fields = dict[str, Any]

# Carried by writes to WordPress next to the deal's fields: the listing guardrail's verdict on the
# copy WordPress holds. Not a field of the deal (docs/decisions/0016).
LISTING_CHECK = "listing_check"


class System(StrEnum):
    CRM = "crm"
    LISTS = "lists"
    WORDPRESS = "wordpress"


class LlmProvider(StrEnum):
    """Where language models run: a hosted free tier, and a small model on our own CPU."""

    GROQ = "groq"
    OLLAMA = "ollama"


class Stage(StrEnum):
    LEAD = "Lead"
    UNDER_REVIEW = "UnderReview"
    LISTED = "Listed"
    UNDER_CONTRACT = "UnderContract"
    SOLD = "Sold"
    WITHDRAWN = "Withdrawn"


PUBLISHED_STAGES = frozenset({Stage.LISTED, Stage.UNDER_CONTRACT})


class DueDiligenceStatus(StrEnum):
    NOT_STARTED = "NotStarted"
    IN_PROGRESS = "InProgress"
    PASSED = "Passed"
    FAILED = "Failed"


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Address(_Record):
    street: Annotated[str, Field(min_length=1)]
    city: Annotated[str, Field(min_length=1)]
    state: Annotated[str, Field(pattern=r"^[A-Z]{2}$")]
    zip: Annotated[str, Field(pattern=r"^\d{5}(-\d{4})?$")]


class PropertyDeal(_Record):
    """One property deal. Which system may change which field is decided in ownership.py."""

    deal_id: UUID

    address: Address
    # In cents. Strict, so a float or a string from an adapter fails instead of being rounded.
    asking_price: Annotated[int, Field(strict=True, gt=0)] | None = None
    stage: Stage
    owner_email: EmailStr | None = None

    # Defaults describe a deal that only exists in the CRM so far.
    dd_status: DueDiligenceStatus = DueDiligenceStatus.NOT_STARTED
    inspection_date: date | None = None
    internal_notes: str = ""

    public_description: str = ""
    photo_urls: tuple[str, ...] = ()

    @property
    def published(self) -> bool:
        return self.stage in PUBLISHED_STAGES

    @model_validator(mode="after")
    def _published_deals_need_a_price(self) -> Self:
        if self.published and self.asking_price is None:
            raise ValueError(f"asking_price is required when stage is {self.stage}")
        return self
