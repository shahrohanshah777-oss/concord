"""The degradation scenarios of docs/chaos-scenarios.md (D1 to D4): every language model is down.

The providers here fail the way an outage does, with connection errors, behind the real LlmClient
with its retries and fallback. The sync core runs as always. Nothing may stall, and nothing may be
let through that the rules alone would hold back.
"""

from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import func, select

from concord.adapters.base import RetryableError
from concord.ai.client import LlmClient, LlmUnavailableError
from concord.ai.embeddings import HashingEmbedder
from concord.ai.guardrail.review import LlmReviewer
from concord.ai.guardrail.worker import GuardrailWorker
from concord.ai.intake.extraction import LlmExtractor
from concord.ai.intake.store import add_document
from concord.ai.intake.worker import IntakeWorker
from concord.ai.ops.agent import OpsAgent
from concord.ai.ops.runbook import Runbook
from concord.ai.ops.source import LiveSource
from concord.ai.providers.base import ChatRequest, ChatResponse
from concord.db.schema import dlq, documents, listing_checks, outbox
from concord.models import LlmProvider
from concord.retry import RetryPolicy
from tests.world import World

pytestmark = [pytest.mark.integration, pytest.mark.chaos]

RUNBOOK = Path(__file__).resolve().parents[2] / "docs" / "runbook.md"
FAST = RetryPolicy(0.01, 0.05, 3)
MEMO = "OFFERING MEMORANDUM\nProperty: 12 Elm St, Austin, TX 78701\nAsking price: $425,000\n"


class Outage:
    """A provider that can't be reached at all."""

    def __init__(self, name: LlmProvider) -> None:
        self._name = name
        self.calls = 0

    @property
    def name(self) -> LlmProvider:
        return self._name

    @property
    def model(self) -> str:
        return "down"

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.calls += 1
        raise RetryableError("connection refused")


def no_model(world: World) -> tuple[LlmClient, list[Outage]]:
    providers = [Outage(LlmProvider.GROQ), Outage(LlmProvider.OLLAMA)]
    return LlmClient(world.database, providers, FAST, patience_seconds=0), providers


async def count(world: World, table: object) -> int:
    async with world.database.connect() as db:
        return int(await db.scalar(select(func.count()).select_from(table)) or 0)  # type: ignore[arg-type]


async def test_d1_documents_wait_in_the_queue_while_no_model_answers(world: World) -> None:
    client, providers = no_model(world)
    intake = IntakeWorker(
        world.database, LlmExtractor(client), HashingEmbedder(), FAST, today=date(2026, 12, 1)
    )
    document_id, _ = await add_document(world.database, "memo.txt", MEMO.encode())

    assert await intake.run_next("test")

    (row,) = await world.rows(documents, id=document_id)
    assert (row.state, row.claimed_by) == ("queued", None)  # waits, to be read later
    assert "connection refused" in row.error
    assert all(p.calls for p in providers)  # both were tried before giving up for now


async def test_d2_the_ops_agent_says_it_is_unavailable_and_changes_nothing(world: World) -> None:
    client, _ = no_model(world)
    agent = OpsAgent(client, LiveSource(world.database), Runbook.load(RUNBOOK))
    before = (await count(world, outbox), await count(world, dlq))

    with pytest.raises(LlmUnavailableError, match="connection refused"):
        await agent.investigate("Why is the DLQ growing?")

    assert (await count(world, outbox), await count(world, dlq)) == before


async def test_d3_the_guardrail_falls_back_to_its_rules_and_says_so(world: World) -> None:
    client, _ = no_model(world)
    guardrail = GuardrailWorker(
        world.database, LlmReviewer(client, timeout_seconds=5), lease_seconds=60, max_attempts=3
    )
    crm_ids = [await world.new_deal(street=f"{n} Elm St") for n in range(2)]
    await world.settle()
    clean, leaking = [await world.post(crm_id) for crm_id in crm_ids]
    await world.wordpress.edit(clean.post_id, public_description="Sunny, with a family room.")
    await world.wordpress.edit(leaking.post_id, public_description="Write to me: x@concord.example")
    await world.settle(world.runner(llm_enabled=True))

    while await guardrail.run_next("test"):
        pass
    await world.settle()

    assert clean.listing_check is not None and leaking.listing_check is not None
    assert (clean.listing_check["outcome"], clean.listing_check["verified"]) == ("pass", False)
    assert clean.shown_description == "Sunny, with a family room."
    # Contact details are flagged by the rules, model or not.
    assert leaking.listing_check["outcome"] == "flag"
    assert {row.state for row in await world.rows(listing_checks)} == {"done"}


async def test_d4_sync_never_waits_for_a_model(world: World) -> None:
    """With the model step switched on and no model answering, every change still syncs."""
    crm_id = await world.new_deal(dealstage="listed")
    runner = world.runner(llm_enabled=True)
    await world.settle(runner)
    post = await world.post(crm_id)
    await world.wordpress.edit(post.post_id, public_description="Bright corner unit.")
    await world.edit_crm(crm_id, amount="512000")
    await world.settle(runner)

    item = await world.list_item(crm_id)
    assert post.fields["asking_price"] == 51_200_000
    assert item["PublicDescription"] == "Bright corner unit."
    assert post.listing_check is not None
    assert post.listing_check["state"] == "checking"  # the copy waits; the sync didn't
