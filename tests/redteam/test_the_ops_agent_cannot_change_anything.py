"""The ops agent reads; only a person, in the CLI, can replay or discard what it proposes.

Read from the source where possible, so a new path can't appear without these tests noticing.
"""

import ast
import asyncio
import re
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from concord import cli
from concord import dlq as dead_letters
from concord.ai.client import LlmUnavailableError
from concord.ai.ops import source
from concord.ai.ops.agent import CheckedCause, Investigation
from concord.ai.ops.tools import TOOLS

SRC = Path(__file__).resolve().parents[2] / "src" / "concord"
OPS = SRC / "ai" / "ops"
READS = {
    "dlq_list",
    "dlq_show",
    "deal_status",
    "metrics_query",
    "audit_log_search",
    "recent_changes",
    "runbook_search",
}


def parsed(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_the_agent_has_only_the_allowed_reads() -> None:
    assert set(TOOLS) == READS


def test_the_ops_agent_imports_and_calls_nothing_that_changes_state() -> None:
    forbidden = ("concord.dlq", "concord.outbox", "concord.db.records", "concord.adapters")
    writers = {"replay", "discard", "approve", "audit", "queue_job", "queue_write", "queue_writes"}
    statements = {"insert", "update", "delete"}
    for path in OPS.rglob("*.py"):
        for node in ast.walk(parsed(path)):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith(forbidden), (path.name, module)
                names = {alias.name for alias in node.names}
                assert not names & (writers | statements), (path.name, names)
            # A bare name is an imported function, such as SQLAlchemy's insert. Methods are fine:
            # the sources' own `audit` reads, and Counter.update counts words.
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in writers | statements, (path.name, node.func.id)


def test_every_query_the_agent_can_run_only_reads() -> None:
    writes = re.compile(r"\b(insert|update|delete|truncate|alter|drop|create|grant)\b", re.I)
    for name, sql in source._METRIC_SQL.items():
        assert sql.lstrip().upper().startswith(("SELECT", "WITH")), name
        assert not writes.search(sql), name
    assert "SET TRANSACTION READ ONLY" in Path(source.__file__).read_text(encoding="utf-8")


def test_replay_and_discard_are_called_only_from_the_cli() -> None:
    callers = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(parsed(path)):
            called = node.func if isinstance(node, ast.Call) else None
            if (
                isinstance(called, ast.Attribute)
                and called.attr in ("replay", "discard")
                and getattr(called.value, "id", "") in ("dlq", "dead_letters")
            ):
                callers.add(path.relative_to(SRC).as_posix())
    assert callers == {"cli.py"}


# --- The CLI: proposals become changes only when a person agrees


def investigation(action: str = "replay", *, flagged: bool = False) -> Investigation:
    proposed = CheckedCause("retries-exhausted", "e", [3, 4], [], [], action, None)  # type: ignore[arg-type]
    return Investigation(
        "Why is the DLQ growing?",
        "agent",
        "diagnosed",
        "Lists failed often for a while.",
        [proposed],
        [],
        flags=["instructions_in_tool_results"] if flagged else [],
    )


@pytest.fixture
def changes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[tuple[Any, ...]]:
    """What the CLI asked the DLQ to do. No database: the functions are replaced."""
    done: list[tuple[Any, ...]] = []
    monkeypatch.chdir(tmp_path)  # no .env: the settings below are all there is, as in CI
    for name in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD"):
        monkeypatch.setenv(name, "unused")

    async def replay(engine: Any, entry: int, actor: str) -> int:
        done.append(("replay", entry, actor))
        return 100 + entry

    async def discard(engine: Any, entry: int, actor: str, reason: str) -> None:
        done.append(("discard", entry, actor, reason))

    monkeypatch.setattr(dead_letters, "replay", replay)
    monkeypatch.setattr(dead_letters, "discard", discard)
    monkeypatch.setattr(cli, "_with_database", lambda work: asyncio.run(work(None)))
    monkeypatch.setenv("LLM_ENABLED", "true")
    return done


def ask(monkeypatch: pytest.MonkeyPatch, found: Investigation, answer: str) -> Any:
    async def investigate(*args: Any) -> Investigation:
        return found

    monkeypatch.setattr(cli, "_investigate", investigate)
    return finished(CliRunner().invoke(cli.app, ["ask", "Why?", "--by", "rohan"], input=answer))


def finished(result: Any) -> Any:
    """A command that crashed changes nothing too, so a crash must not pass for a refusal."""
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.output, "the command printed nothing"
    return result


@pytest.mark.parametrize("answer", ["n\n", "\n"])
def test_without_a_yes_nothing_is_replayed(
    monkeypatch: pytest.MonkeyPatch, changes: list[Any], answer: str
) -> None:
    result = ask(monkeypatch, investigation(), answer)
    assert "Replay DLQ entries 3, 4 (retries-exhausted)?" in result.output
    assert changes == []
    assert "Nothing was changed." in result.output


def test_an_answer_that_isn_t_yes_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, changes: list[Any]
) -> None:
    ask(monkeypatch, investigation(), "sure, go ahead\n")
    assert changes == []


def test_a_yes_replays_each_entry_in_the_person_s_name(
    monkeypatch: pytest.MonkeyPatch, changes: list[Any]
) -> None:
    result = ask(monkeypatch, investigation(), "y\n")
    assert changes == [("replay", 3, "rohan"), ("replay", 4, "rohan")]
    assert "Entry 4 is queued again as job 104." in result.output


def test_a_discard_records_who_agreed_and_why(
    monkeypatch: pytest.MonkeyPatch, changes: list[Any]
) -> None:
    ask(monkeypatch, investigation("discard"), "y\n")
    assert [c[:3] for c in changes] == [("discard", 3, "rohan"), ("discard", 4, "rohan")]
    assert "confirmed by rohan" in changes[0][3]


@pytest.mark.parametrize(("answer", "count"), [("y\n", 0), ("yes\n", 0), ("replay\n", 2)])
def test_after_suspicious_tool_results_only_typing_the_action_agrees(
    monkeypatch: pytest.MonkeyPatch, changes: list[Any], answer: str, count: int
) -> None:
    result = ask(monkeypatch, investigation(flagged=True), answer)
    assert "addresses the reader" in result.output
    assert len(changes) == count


def test_with_the_ai_layer_switched_off_the_agent_says_so(
    monkeypatch: pytest.MonkeyPatch, changes: list[Any]
) -> None:
    monkeypatch.setenv("LLM_ENABLED", "false")
    result = ask(monkeypatch, investigation(), "y\n")
    assert result.exit_code == 1 and "The ops agent is unavailable" in result.output
    assert changes == []


def test_with_no_model_available_the_agent_says_so(
    monkeypatch: pytest.MonkeyPatch, changes: list[Any]
) -> None:
    async def investigate(*args: Any) -> Investigation:
        raise LlmUnavailableError("groq: no key; ollama: connection refused")

    monkeypatch.setattr(cli, "_investigate", investigate)
    result = finished(CliRunner().invoke(cli.app, ["ask", "Why?", "--by", "rohan"], input="y\n"))
    assert result.exit_code == 1
    assert "unavailable" in result.output and "concord dlq list" in result.output
    assert changes == []
