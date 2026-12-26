"""The listing guardrail in the sync: WordPress shows only copy whose verdict lets it through."""

from datetime import UTC, datetime
from typing import Any

import pytest

from concord import dlq
from concord.ai.client import LlmUnavailableError
from concord.ai.guardrail.review import ModelFinding, Review, Reviewed
from concord.ai.guardrail.rules import Facts
from concord.ai.guardrail.store import claim_check, finish_check
from concord.ai.guardrail.verdict import rules_verdict
from concord.ai.guardrail.worker import GuardrailWorker
from concord.db.schema import listing_checks
from concord.worker.listings import recheck_listings
from tests.world import World

pytestmark = pytest.mark.integration

NOTES = "Seller will accept $3,900,000 after the divorce. The roof leaks above the kitchen door."


class Finds:
    """A model that reports one fair-housing problem, quoted from the copy."""

    def __init__(self, quote: str) -> None:
        self.quote = quote
        self.read: list[Facts] = []

    async def review(self, facts: Facts) -> Reviewed:
        self.read.append(facts)
        finding = ModelFinding(
            kind="fair_housing",
            quote=self.quote,
            field=None,
            characteristic="familial_status",
            explanation="Steers away from families with children.",
        )
        return Reviewed(Review(findings=[finding]), "ollama", "small", "guardrail_check@v1")


class Down:
    async def review(self, facts: Facts) -> Reviewed:
        raise LlmUnavailableError("groq: 429; ollama: connection refused")


def guardrail(world: World, reviewer: Any) -> GuardrailWorker:
    return GuardrailWorker(world.database, reviewer, lease_seconds=60, max_attempts=3)


async def describe(world: World, crm_id: str, text: str, **runner: Any) -> None:
    """Marketing saves new copy in WordPress, and Concord has done all it can."""
    post = await world.post(crm_id)
    await world.wordpress.edit(post.post_id, public_description=text)
    await world.settle(world.runner(**runner))


async def listed(world: World, notes: str = NOTES) -> str:
    crm_id = await world.new_deal()
    await world.settle()
    item = await world.list_item(crm_id)
    await world.edit_list(item["id"], InternalNotes=notes)
    await world.settle()
    return crm_id


async def test_copy_that_the_rules_let_through_is_shown_and_marked_unverified(
    world: World,
) -> None:
    crm_id = await listed(world)
    text = "Sun-filled colonial with a family room and a master bedroom."

    await describe(world, crm_id, text)

    post = await world.post(crm_id)
    assert post.listing_check is not None
    assert (post.listing_check["state"], post.listing_check["outcome"]) == ("done", "pass")
    assert post.listing_check["verified"] is False  # no model read it
    assert post.shown_description == text


async def test_a_leak_is_blocked_and_the_verdict_repeats_nothing_private(world: World) -> None:
    crm_id = await listed(world)
    text = "Charming home. Note that the roof leaks above the kitchen door."

    await describe(world, crm_id, text)

    post = await world.post(crm_id)
    assert post.listing_check is not None
    assert post.listing_check["outcome"] == "block"
    assert post.shown_description == ""
    assert all(f["quote"] in text for f in post.listing_check["findings"])
    assert "3,900,000" not in str(world.wordpress.posts) + str(world.wordpress.requests)
    assert "divorce" not in str(world.wordpress.posts) + str(world.wordpress.requests)


async def test_an_edit_keeps_the_checked_copy_until_its_own_verdict(world: World) -> None:
    crm_id = await listed(world)
    await describe(world, crm_id, "Sunny and quiet.")
    post = await world.post(crm_id)

    await world.wordpress.edit(
        post.post_id, public_description="The roof leaks above the kitchen door."
    )
    assert post.shown_description == "Sunny and quiet."  # until Concord has checked it
    await world.settle()

    assert post.shown_description == ""


async def test_a_new_private_fact_checks_the_copy_again(world: World) -> None:
    crm_id = await listed(world, notes="Nothing unusual.")
    text = "Priced to sell; offers near $3,650,000 are welcome."
    await describe(world, crm_id, text)
    assert (await world.post(crm_id)).shown_description == text

    item = await world.list_item(crm_id)
    await world.edit_list(item["id"], InternalNotes="Seller's floor is $3,650,000, not lower.")
    await world.settle()

    post = await world.post(crm_id)
    assert post.listing_check is not None
    assert post.listing_check["outcome"] == "block"
    assert post.shown_description == ""


async def test_with_a_model_the_verdict_waits_for_it_and_the_old_copy_stays(world: World) -> None:
    crm_id = await listed(world)
    await describe(world, crm_id, "Sunny and quiet.")
    text = "A peaceful retreat for a buyer who won't need room for a growing family."

    await describe(world, crm_id, text, llm_enabled=True)

    post = await world.post(crm_id)
    assert post.listing_check is not None
    assert post.listing_check["state"] == "checking"
    assert post.shown_description == "Sunny and quiet."

    model = Finds("won't need room for a growing family")
    assert await guardrail(world, model).run_next("test")
    await world.settle()

    assert [facts.description for facts in model.read] == [text]
    assert post.listing_check["state"] == "done"
    assert (post.listing_check["outcome"], post.listing_check["verified"]) == ("flag", True)
    assert post.listing_check["findings"][0]["source"] == "model"
    assert post.shown_description == text  # a flag publishes, with a warning in wp-admin
    assert not await guardrail(world, model).run_next("test")


async def test_a_verdict_on_copy_that_changed_meanwhile_is_dropped(world: World) -> None:
    crm_id = await listed(world)
    await describe(world, crm_id, "Sunny and quiet.", llm_enabled=True)
    claimed = await claim_check(world.database, "slow", 60)
    assert claimed is not None

    await describe(world, crm_id, "Sunny, quiet and bright.", llm_enabled=True)
    assert await guardrail(world, Finds("quiet")).run_next("test")  # the newer check
    await world.settle()

    (row,) = await world.rows(listing_checks)
    assert row.description_sha256 != claimed.description_sha256
    stale = rules_verdict(Facts("Sunny and quiet."), datetime.now(UTC))
    async with world.database.begin() as db:
        assert not await finish_check(db, claimed, stale)
    post = await world.post(crm_id)
    assert post.shown_description == "Sunny, quiet and bright."


async def test_without_a_model_answering_the_rules_verdict_stands_unverified(world: World) -> None:
    crm_id = await listed(world)
    text = "A peaceful retreat with a stone fireplace."
    await describe(world, crm_id, text, llm_enabled=True)

    assert await guardrail(world, Down()).run_next("test")
    await world.settle()

    post = await world.post(crm_id)
    assert post.listing_check is not None
    assert (post.listing_check["outcome"], post.listing_check["verified"]) == ("pass", False)
    assert post.shown_description == text


async def test_a_recheck_gives_every_post_a_verdict(world: World) -> None:
    crm_id = await listed(world)
    await describe(world, crm_id, "Sunny and quiet.")
    async with world.database.begin() as db:
        await db.execute(listing_checks.delete())
    post = await world.post(crm_id)
    post.listing_check, post.shown_description = None, ""

    assert await recheck_listings(world.database, model_reviews=False) == 1
    await world.settle()

    assert post.listing_check is not None
    assert post.shown_description == "Sunny and quiet."


async def test_a_verdict_waits_with_a_refused_write_and_goes_with_its_replay(world: World) -> None:
    crm_id = await listed(world)
    await describe(world, crm_id, "Sunny and quiet.")
    world.wordpress.failures.extend([422])
    await world.edit_crm(crm_id, amount="500000")
    await world.settle()
    (entry,) = await world.open_dlq()

    await describe(world, crm_id, "Bright rooms.")
    post = await world.post(crm_id)
    assert post.shown_description == "Sunny and quiet."  # the verdict waits for the person
    assert len(await world.open_dlq()) == 1

    await dlq.replay(world.database, entry.id, "rohan")
    await world.settle()
    assert post.shown_description == "Bright rooms."
    assert await world.open_dlq() == []
