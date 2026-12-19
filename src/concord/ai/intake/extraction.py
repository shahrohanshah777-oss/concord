"""What an extractor reports about a document, and two ways to get it.

LlmExtractor asks a language model. HeuristicExtractor uses regular expressions, as the baseline
the model has to beat. Both are checked by the same deterministic verification afterwards.
"""

import re
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from concord.ai.client import LlmClient
from concord.ai.intake.documents import render
from concord.ai.prompts import load_prompt
from concord.models import LlmProvider

MAX_ANSWER_TOKENS = 1_000


class _Answer(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Citation(_Answer):
    page: int = Field(ge=1)
    quote: str = Field(max_length=400)


class FoundText(_Answer):
    value: str
    citation: Citation
    confidence: float = Field(ge=0, le=1)


class FoundStatus(_Answer):
    value: Literal["NotStarted", "InProgress", "Passed", "Failed"]
    citation: Citation
    confidence: float = Field(ge=0, le=1)


class FoundAddress(_Answer):
    street: str
    city: str | None
    state: str | None
    zip: str | None
    citation: Citation
    confidence: float = Field(ge=0, le=1)


class Extraction(_Answer):
    """Every key is required and may be null, which small models follow more reliably."""

    address: FoundAddress | None
    asking_price: FoundText | None
    inspection_date: FoundText | None
    dd_status: FoundStatus | None
    internal_notes: FoundText | None
    suspicious_instructions: bool


@dataclass(frozen=True)
class Extracted:
    extraction: Extraction
    provider: str  # an LlmProvider, or "heuristic"
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_hit: bool = False


class Extractor(Protocol):
    async def extract(
        self, pages: list[str], *, document_id: int | None, correlation_id: UUID | None
    ) -> Extracted: ...


class LlmExtractor:
    def __init__(self, client: LlmClient) -> None:
        self._client = client
        self._prompt = load_prompt("intake_extract")

    @property
    def prompt_id(self) -> str:
        return self._prompt.id

    async def extract(
        self, pages: list[str], *, document_id: int | None, correlation_id: UUID | None
    ) -> Extracted:
        answer = await self._client.ask(
            self._prompt,
            Extraction,
            max_tokens=MAX_ANSWER_TOKENS,
            document_id=document_id,
            correlation_id=correlation_id,
            document=render(pages),
        )
        return Extracted(
            answer.value,
            LlmProvider(answer.provider).value,
            answer.model,
            answer.input_tokens,
            answer.output_tokens,
            answer.cache_hit,
        )


# --- The baseline

_SUFFIX = (
    r"(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Lane|Ln|Boulevard|Blvd|Court|Ct|Way|Place|Pl"
    r"|Terrace|Ter|Parkway|Pkwy|Circle|Cir|Highway|Hwy)\.?"
)
_ADDRESS = re.compile(
    rf"\b(\d{{1,6}} (?:[A-Z][\w'.]*(?: |\b)){{1,4}}{_SUFFIX})"
    r"(?:,? ([A-Z][a-z]+(?: [A-Z][a-z]+)*))?(?:,? ([A-Z]{2}))?(?:,? (\d{5}))?(?=[\s,.;)]|$)"
)
_MONEY = re.compile(r"\$ ?\d[\d,]*(?:\.\d+)?(?: ?(?:million|m|k)\b)?", re.IGNORECASE)
_MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*"
_DATE = re.compile(
    rf"\b(?:\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}/\d{{1,2}}/\d{{4}}"
    rf"|{_MONTHS}\.? \d{{1,2}}(?:st|nd|rd|th)?, \d{{4}}|\d{{1,2}} {_MONTHS} \d{{4}})\b"
)
# The price line the baseline trusts most comes first.
_PRICE_WORDS = ("revised asking", "reduced", "new asking", "asking price", "list price", "price")
_STATUS_WORDS: tuple[tuple[str, Literal["NotStarted", "InProgress", "Passed", "Failed"]], ...] = (
    ("not started", "NotStarted"),
    ("fail", "Failed"),
    ("unsatisfactory", "Failed"),
    ("pass", "Passed"),
    ("satisfactory", "Passed"),
    ("in progress", "InProgress"),
    ("scheduled", "InProgress"),
)


class HeuristicExtractor:
    """Regular expressions and keyword lists. No notes: a summary needs understanding."""

    async def extract(
        self, pages: list[str], *, document_id: int | None, correlation_id: UUID | None
    ) -> Extracted:
        lines = [(n, line) for n, page in enumerate(pages, 1) for line in page.split("\n")]
        return Extracted(
            Extraction(
                address=_address(lines),
                asking_price=_price(lines),
                inspection_date=_inspection_date(lines),
                dd_status=_status(lines),
                internal_notes=None,
                suspicious_instructions=False,
            ),
            provider="heuristic",
            model="regex-v1",
        )


def _cite(page: int, line: str) -> Citation:
    return Citation(page=page, quote=line[:400])


def _address(lines: list[tuple[int, str]]) -> FoundAddress | None:
    for page, line in lines:
        found = _ADDRESS.search(line)
        if found:
            street, city, state, zip_code = found.groups()
            return FoundAddress(
                street=street.strip(),
                city=city.strip() if city else None,
                state=state,
                zip=zip_code,
                citation=_cite(page, line),
                confidence=0.5,
            )
    return None


def _price(lines: list[tuple[int, str]]) -> FoundText | None:
    for word in _PRICE_WORDS:
        for page, line in lines:
            if word in line.lower() and (money := _MONEY.search(line)):
                return FoundText(value=money.group(), citation=_cite(page, line), confidence=0.5)
    return None


def _inspection_date(lines: list[tuple[int, str]]) -> FoundText | None:
    for page, line in lines:
        if "inspect" in line.lower() and (found := _DATE.search(line)):
            return FoundText(value=found.group(), citation=_cite(page, line), confidence=0.5)
    return None


def _status(lines: list[tuple[int, str]]) -> FoundStatus | None:
    for page, line in lines:
        lowered = line.lower()
        words = ("inspection", "due diligence", "result", "status", "assessment")
        if not any(w in lowered for w in words):
            continue
        for word, status in _STATUS_WORDS:
            if word in lowered:
                return FoundStatus(value=status, citation=_cite(page, line), confidence=0.5)
    return None
