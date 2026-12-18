"""What one reconciliation found, and how to show it."""

import json
from collections import Counter
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.db.schema import reconcile_runs
from concord.models import Fields, System


class Kind(StrEnum):
    NEW_DEAL = "new_deal"  # the CRM has a deal that we never heard of
    MISSING = "missing"  # a deal has no record in this system
    MISMATCH = "mismatch"  # a change or one of our writes never arrived
    CONFLICT = "conflict"  # someone changed a field that this system doesn't own
    ORPHAN = "orphan"  # a record without a deal, which isn't ours to touch


class Finding(BaseModel):
    """One difference in one system."""

    system: System
    kind: Kind
    external_id: str | None  # the record's id there, if it has one
    deal_id: UUID | None
    problem: str
    repair: str | None  # None means that nothing is done about it
    # field -> {"concord": what we have, "found": what the system has}
    fields: Fields = {}


class Report(BaseModel):
    run_id: int
    # Every job, write and audit entry of the repairs carries it.
    correlation_id: UUID
    dry_run: bool
    started_at: datetime
    finished_at: datetime | None = None
    records_read: dict[System, int] = {}
    # Records that were being worked on. No verdict, but they are looked at again.
    rechecked: int = 0
    # Systems that couldn't be read completely, so nothing is reported as missing there.
    errors: dict[System, str] = {}
    # Systems where more records were missing than we believe, and how many.
    held_back: dict[System, int] = {}
    findings: list[Finding] = []

    def count(self, system: System, kind: Kind) -> int:
        return Counter((found.system, found.kind) for found in self.findings)[system, kind]


async def load_report(engine: AsyncEngine, run_id: int | None = None) -> Report | None:
    """The report of one run, or of the latest one that finished."""
    query = select(reconcile_runs.c.report).where(reconcile_runs.c.report.is_not(None))
    if run_id is not None:
        query = query.where(reconcile_runs.c.id == run_id)
    async with engine.connect() as db:
        found = await db.scalar(query.order_by(reconcile_runs.c.id.desc()).limit(1))
    return None if found is None else Report.model_validate(found)


def as_markdown(report: Report) -> str:
    kinds = [kind.value.replace("_", " ") for kind in Kind]
    lines = [
        f"# Drift report {report.run_id}",
        "",
        f"- Started: {report.started_at:%Y-%m-%d %H:%M:%S} UTC",
        f"- Mode: {'dry run, nothing was changed' if report.dry_run else 'repairs queued'}",
        f"- Correlation id of the repairs: `{report.correlation_id}`",
        f"- Records in use and checked again later: {report.rechecked}",
        "",
        f"| System | Records read | {' | '.join(kinds)} |",
        f"|---|{'---:|' * (len(kinds) + 1)}",
    ]
    for system in System:
        read = str(report.records_read.get(system, 0))
        if system in report.errors:
            read += " (incomplete)"
        counts = " | ".join(str(report.count(system, kind)) for kind in Kind)
        lines.append(f"| {system} | {read} | {counts} |")
    for system, error in report.errors.items():
        lines += ["", f"**{system} could not be read completely:** {_cell(error)}"]
    for system, missing in report.held_back.items():
        lines += [
            "",
            f"**{missing} records are missing in {system}, which is too many to believe.** Check "
            "the account and its permissions. If they really are gone, run "
            "`concord reconcile --accept-missing`.",
        ]
    if not report.findings:
        return "\n".join([*lines, "", "No drift found."])
    lines += [
        "",
        "| System | Record | Deal | Kind | Problem | Differences | Repair |",
        "|---|---|---|---|---|---|---|",
    ]
    for found in report.findings:
        differences = "; ".join(
            f"{name}: {_cell(values['found'])}, but {_cell(values['concord'])} in Concord"
            for name, values in found.fields.items()
        )
        cells = (
            found.system,
            found.external_id or "none",
            found.deal_id or "none",
            found.kind.value.replace("_", " "),
            found.problem,
            differences,
            found.repair or "none",
        )
        lines.append(f"| {' | '.join(str(cell) for cell in cells)} |")
    return "\n".join(lines)


def _cell(value: Any) -> str:
    """One short line that can't break the table."""
    text = value if isinstance(value, str) else json.dumps(value)
    text = " ".join(text.split()).replace("|", "\\|")
    return text if len(text) <= 80 else f"{text[:79]}…"
