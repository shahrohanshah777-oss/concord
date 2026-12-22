"""No code path lets the AI layer write to a system without a person approving it.

Read from the source, so a new path can't be added without this test noticing. The AI layer may
touch the outbox, Concord's only way out to the systems, in exactly one function: `approve`. And
`approve` is called from the CLI only, where a person names themselves.

If a new feature needs another way, such as an automatic approval policy, this test has to change
first, in plain sight.
"""

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "concord"
AI = SRC / "ai"
# The outbox itself, the functions that add to it, and the dispatcher that sends it.
WRITERS = {"outbox", "queue_write", "queue_writes", "dispatch", "Dispatcher"}
# Files that may read the outbox because nothing in them can write anything: the ops agent's source
# shows a deal's pending writes, in a read-only transaction (tests/integration/test_ops_source.py).
READS_ONLY = {"ai/ops/source.py"}
STATEMENTS = {"insert", "update", "delete"}


def parsed(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def functions_using(tree: ast.Module, names: set[str]) -> set[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Name) and inner.id in names:
                    found.add(node.name)
    return found


def can_write(tree: ast.Module) -> bool:
    """SQLAlchemy's insert, update or delete, imported or called on a table, or SQL that writes."""
    sql = re.compile(r"^\s*(INSERT|UPDATE|DELETE|TRUNCATE)\b|\bINTO\b")
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and {a.name for a in node.names} & STATEMENTS:
            return True
        if isinstance(node, ast.Attribute) and node.attr in STATEMENTS:
            return True
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and sql.search(node.value)
        ):
            return True
    return False


def test_only_approve_adds_to_the_outbox() -> None:
    users = set()
    for path in AI.rglob("*.py"):
        name, tree = path.relative_to(SRC).as_posix(), parsed(path)
        if name in READS_ONLY:
            assert not can_write(tree), name
            continue
        users |= {(name, function) for function in functions_using(tree, WRITERS)}
    assert users == {("ai/intake/store.py", "approve")}
    assert all((SRC / name).is_file() for name in READS_ONLY)


def test_the_write_detector_finds_writes() -> None:
    for code in [
        "from sqlalchemy import insert",
        "def f(): return outbox.update().values(state='sent')",
        "Q = 'INSERT INTO outbox (deal_id) VALUES (1)'",
        "Q = '''\n  UPDATE dlq SET state = 1'''",
    ]:
        assert can_write(ast.parse(code)), code
    assert not can_write(ast.parse("def f(): return select(outbox.c.state)"))


def test_the_ai_layer_imports_no_adapter_that_writes() -> None:
    for path in AI.rglob("*.py"):
        for node in ast.walk(parsed(path)):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("concord.outbox"), path
                for system in ("crm", "lists", "wordpress"):
                    assert not module.startswith(f"concord.adapters.{system}"), path


def test_approve_is_called_only_where_a_person_decides() -> None:
    callers = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(parsed(path)):
            if isinstance(node, ast.Call):
                called = node.func
                name = (
                    called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", "")
                )
                if name == "approve":
                    callers.add(path.relative_to(SRC).as_posix())
    assert callers == {"cli.py"}
