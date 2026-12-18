import asyncio
import json

import pytest
from typer.testing import CliRunner, Result

from concord.cli import app
from concord.db.schema import audit_log, jobs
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
