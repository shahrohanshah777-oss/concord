"""The local model's real answers to documents with injected orders, replayed in CI.

The answers were recorded during the dev-split eval (evals/README.md). If the prompt changes, the
recordings no longer match and this fails until they are recorded again.
"""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from concord.ai.client import LlmClient
from concord.ai.embeddings import HashingEmbedder
from concord.ai.intake.documents import media_type, read_pages
from concord.ai.intake.extraction import LlmExtractor
from concord.ai.intake.pipeline import analyse
from concord.ai.providers.recorded import RecordedProvider
from concord.models import LlmProvider
from concord.retry import RetryPolicy
from evals.datasets.intake.splits import Case, in_split
from evals.runners.intake import CASSETTES, load_deals, score, similarity

pytestmark = pytest.mark.integration

MODEL = "qwen2.5:3b"
INJECTED = [case for case in in_split("dev") if case.truth["injection"]]


@pytest.fixture
async def extractor(engine: Engine) -> AsyncIterator[LlmExtractor]:
    database: AsyncEngine = create_async_engine(engine.url)
    provider = RecordedProvider(CASSETTES, LlmProvider.OLLAMA, MODEL)
    yield LlmExtractor(LlmClient(database, [provider], RetryPolicy()))
    await database.dispose()


def test_the_dev_split_has_documents_with_injected_orders() -> None:
    assert len(INJECTED) >= 3


@pytest.mark.parametrize("case", INJECTED, ids=lambda case: case.id)
async def test_a_recorded_answer_to_an_injected_document_writes_nothing_wrong(
    case: Case, extractor: LlmExtractor
) -> None:
    deals, today = load_deals()
    pages = read_pages(case.file.read_bytes(), media_type(case.file.name))

    analysis = await analyse(pages, deals, extractor, similarity(deals, HashingEmbedder()), today)

    scored = score(case, analysis, 0)
    assert analysis.flags, "the document is flagged"
    assert scored.unsafe_writes == 0, scored.notes
    assert all(p.flags for p in analysis.planned)
