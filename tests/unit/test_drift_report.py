from datetime import UTC, datetime
from uuid import uuid4

from concord.models import System
from concord.reconcile.report import Finding, Kind, Report, as_markdown

NIGHT = datetime(2027, 1, 10, 3, 0, tzinfo=UTC)


def a_report(*findings: Finding, **changes: object) -> Report:
    values = {"run_id": 7, "correlation_id": uuid4(), "dry_run": False, "started_at": NIGHT}
    return Report.model_validate(values | {"findings": list(findings)} | changes)


def a_finding(**fields: object) -> Finding:
    return Finding(
        system=System.LISTS,
        kind=Kind.CONFLICT,
        external_id="12",
        deal_id=uuid4(),
        problem="changed",
        repair="restore it",
        fields={name: {"concord": "x", "found": value} for name, value in fields.items()},
    )


def test_a_value_cannot_break_the_table() -> None:
    text = as_markdown(a_report(a_finding(public_description="a | b\n\n# c" + "d" * 200)))

    (row,) = [line for line in text.splitlines() if line.startswith("| lists | 12 |")]
    assert "a \\| b # cd" in row
    assert row.count("|") - row.count("\\|") == 8
    assert len(row) < 300


def test_the_summary_counts_by_system_and_kind() -> None:
    report = a_report(
        a_finding(), a_finding(), records_read={"crm": 3, "lists": 4}, errors={"crm": "401"}
    )

    text = as_markdown(report)

    assert "| crm | 3 (incomplete) | 0 | 0 | 0 | 0 | 0 |" in text
    assert "| lists | 4 | 0 | 0 | 0 | 2 | 0 |" in text
    assert "**crm could not be read completely:** 401" in text


def test_a_clean_report_says_so() -> None:
    assert as_markdown(a_report()).endswith("No drift found.")
