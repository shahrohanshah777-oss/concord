import asyncio
import json
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from concord.ai.embeddings import HashingEmbedder
from concord.ai.intake.extraction import HeuristicExtractor
from concord.ai.intake.worker import IntakeWorker
from concord.cli import app
from concord.db.schema import audit_log, jobs
from concord.retry import RetryPolicy
from tests.world import World

pytestmark = pytest.mark.integration


@pytest.fixture
def use_test_database(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTGRES_DB", str(world.database.url.database))


async def concord(*arguments: str) -> Result:
    # The command starts its own event loop, so it needs its own thread.
    return await asyncio.to_thread(CliRunner().invoke, app, list(arguments))


@pytest.mark.usefixtures("use_test_database")
async def test_an_operator_works_through_the_dead_letter_queue(world: World) -> None:
    assert "empty" in (await concord("dlq", "list")).output
    world.wordpress.failures.extend([422, 422])
    for _ in range(2):
        await world.new_deal()
    await world.settle()
    replayed, discarded = [entry.id for entry in await world.open_dlq()]

    listed = (await concord("dlq", "list")).output.splitlines()
    assert len(listed) == 2
    assert "422" in listed[0]

    shown = json.loads((await concord("dlq", "show", str(replayed))).output)
    assert shown["planned_write"]["target"] == "wordpress"

    assert (await concord("dlq", "replay", str(replayed), "--by", "rohan")).exit_code == 0
    reason = ("--by", "rohan", "--reason", "test deal")
    assert (await concord("dlq", "discard", str(discarded), *reason)).exit_code == 0
    await world.settle()

    assert len(world.wordpress.posts) == 1
    assert "empty" in (await concord("dlq", "list")).output
    assert {row.actor for row in await world.rows(audit_log, action="dlq_replayed")} == {"rohan"}


@pytest.mark.usefixtures("use_test_database")
async def test_an_unknown_entry_is_an_error(world: World) -> None:
    result = await concord("dlq", "replay", "12345", "--by", "rohan")

    assert result.exit_code == 1
    assert "no open entry 12345" in result.output


@pytest.mark.usefixtures("use_test_database")
async def test_reconcile_and_report(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    ports = {"CRM_API_URL": "8081", "LISTS_API_URL": "8082", "WORDPRESS_API_URL": "8080"}
    for name, port in ports.items():  # the running stack, which a dry run only reads
        monkeypatch.setenv(name, f"http://127.0.0.1:{port}")
    monkeypatch.setenv("LISTS_WEBHOOK_URL", "http://unused")
    assert (await concord("report")).exit_code == 1

    printed = await concord("reconcile", "--dry-run")

    assert printed.exit_code == 0, printed.output
    assert "dry run, nothing was changed" in printed.stdout
    assert (await concord("report")).stdout == printed.stdout
    stored = json.loads((await concord("report", "--json")).stdout)
    assert stored["dry_run"] is True
    assert stored["errors"] == {}
    assert await world.rows(jobs) == []


@pytest.mark.usefixtures("use_test_database")
async def test_replaying_needs_a_name(world: World) -> None:
    assert (await concord("dlq", "replay", "1")).exit_code == 2


@pytest.mark.usefixtures("use_test_database")
async def test_an_operator_decides_what_a_document_proposes(world: World, tmp_path: Any) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    report = tmp_path / "inspection.txt"
    report.write_text(
        "Property: 12 Elm St, Austin, TX 78701\nOverall result: FAIL\n"
        "Revised asking price: $425,000\n",
        encoding="utf-8",
    )

    queued = await concord("intake", str(report))
    assert "queued" in queued.output
    assert "already known" in (await concord("intake", str(report))).output
    worker = IntakeWorker(world.database, HeuristicExtractor(), HashingEmbedder(), RetryPolicy())
    assert await worker.run_next("test")

    listed = (await concord("proposals", "list")).output.splitlines()
    by_field = {line.split()[6]: int(line.split()[0]) for line in listed}
    assert set(by_field) == {"asking_price", "dd_status"}
    suggestions = (await concord("proposals", "list", "--suggestions")).output
    assert "asking_price" in suggestions and "dd_status" not in suggestions

    refused = await concord("proposals", "approve", str(by_field["asking_price"]), "--by", "dana")
    assert (refused.exit_code, "only be rejected" in refused.output) == (1, True)
    approved = await concord("proposals", "approve", str(by_field["dd_status"]), "--by", "dana")
    assert approved.exit_code == 0, approved.output
    reason = ("--by", "dana", "--reason", "seller disagrees")
    rejected = await concord("proposals", "reject", str(by_field["asking_price"]), *reason)
    assert rejected.exit_code == 0
    await world.settle()

    assert (await world.list_item(crm_id))["DdStatus"] == "Failed"
    assert "No proposals are waiting" in (await concord("proposals", "list")).output


@pytest.mark.usefixtures("use_test_database")
async def test_status_shows_a_deal_in_every_system(world: World) -> None:
    crm_id = await world.new_deal()
    await world.settle()
    deal_id = await world.deal_id(crm_id)

    result = await concord("status", str(deal_id))

    assert result.exit_code == 0, result.output
    assert f"Deal {deal_id}" in result.output
    for system in ("crm", "lists", "wordpress"):
        assert f"  {system} " in result.output
    assert "Writes waiting: 0" in result.output
    assert "Open DLQ entries: 0" in result.output
    assert "internal_notes" in result.output  # an operator may see it; WordPress may not


@pytest.mark.usefixtures("use_test_database")
async def test_status_of_an_unknown_deal_is_an_error() -> None:
    result = await concord("status", "00000000-0000-0000-0000-000000000000")

    assert result.exit_code == 1
    assert "there is no deal" in result.output


async def test_an_unknown_chaos_scenario_is_refused() -> None:
    result = await concord("chaos", "meteor")

    assert result.exit_code == 2
    assert "duplicates" in result.output
