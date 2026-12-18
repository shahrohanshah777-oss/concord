"""Decides whether a record is as it should be. Pure functions, no IO."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from concord.adapters.base import Snapshot
from concord.db.schema import JobKind
from concord.models import Fields, PropertyDeal, System
from concord.ownership import fields_owned_by
from concord.reconcile.report import Finding, Kind
from concord.worker.planner import Link, as_json, changed_targets, changes_between, plan_sync
from concord.worker.processor import InvalidRecordError

# Records rarely vanish in numbers. An empty account, a wrong id or a lost permission looks the same
# to us, and believing it would take every property off the website.
MISSING_ALWAYS_BELIEVED = 3
MISSING_BELIEVED_SHARE = 0.1


def is_believable(missing: int, *, known: int) -> bool:
    return missing <= max(MISSING_ALWAYS_BELIEVED, MISSING_BELIEVED_SHARE * known)


@dataclass(frozen=True)
class Known:
    """What Concord has stored about a deal and its record in one system."""

    deal: PropertyDeal
    external_id: str | None = None  # None if we know of no record there
    last_applied_version: int | None = None
    last_written_hash: str | None = None
    deleted: bool = False
    touched_at: datetime | None = None


@dataclass
class Verdict:
    findings: list[Finding] = field(default_factory=list)
    jobs: set[JobKind] = field(default_factory=set)
    # The version we remember is newer than the record, so jobs would ignore it as outdated.
    forget_version: bool = False


def judge(system: System, snapshot: Snapshot, known: Known | None, *, in_doubt: bool) -> Verdict:
    """Compare a record with Concord's copy. The planner makes the decisions here as well, so a
    repair can't disagree with what was reported."""
    verdict = Verdict()

    def found(
        kind: Kind,
        problem: str,
        repair: str | None,
        job: JobKind | None,
        fields: Fields | None = None,
    ) -> None:
        verdict.findings.append(
            Finding(
                system=system,
                kind=kind,
                external_id=snapshot.external_id,
                deal_id=known.deal.deal_id if known else snapshot.deal_id,
                problem=problem,
                repair=repair,
                fields=fields or {},
            )
        )
        if job is not None:
            verdict.jobs.add(job)

    if known is None:
        if system is System.CRM:
            problem = "Concord never heard of this deal"
            found(Kind.NEW_DEAL, problem, "create it everywhere", JobKind.SYNC_RECORD)
        else:
            found(Kind.ORPHAN, "belongs to no deal", None, None)
        return verdict
    if known.external_id is None:
        problem = "belongs to a deal, but isn't linked to it"
        found(Kind.MISMATCH, problem, "link it", JobKind.SYNC_RECORD)
        return verdict
    if known.external_id != snapshot.external_id:
        found(Kind.ORPHAN, f"a copy: the deal's record is {known.external_id}", None, None)
        return verdict

    if snapshot.version < (known.last_applied_version or 0):
        verdict.forget_version = True
        problem = "went back to an older version, as if restored from a backup"
        found(Kind.MISMATCH, problem, "accept it as the current one", JobKind.SYNC_RECORD)
    if known.deleted:
        found(Kind.MISMATCH, "exists again after its deletion", "link it", JobKind.SYNC_RECORD)

    link = Link(known.last_written_hash, write_in_doubt=in_doubt)
    try:
        plan = plan_sync(system, snapshot.fields, known.deal, link, new=False)
    except ValidationError as error:
        ours = as_json(known.deal)
        changed = {
            name: {"concord": ours[name], "found": snapshot.fields[name]}
            for name in sorted(fields_owned_by(system))
            if ours[name] != snapshot.fields[name]
        }
        problem = f"holds a value we can't accept: {InvalidRecordError(error, snapshot)}"
        repair = "none until someone corrects it there; see the dead-letter queue"
        found(Kind.MISMATCH, problem, repair, JobKind.SYNC_RECORD, changed)
        return verdict

    changes = changes_between(known.deal, plan.deal)
    if changes:
        targets = sorted(changed_targets(known.deal, plan.deal, system))
        repair = f"copy to {' and '.join(targets)}" if targets else "update Concord's copy"
        fields = _renamed(changes, concord="from", found="to")
        found(
            Kind.MISMATCH, "a change made here never arrived", repair, JobKind.SYNC_RECORD, fields
        )
    if plan.conflicts:
        fields = _renamed(plan.conflicts, concord="kept", found="rejected")
        problem = "changed in a system that doesn't own it"
        found(Kind.CONFLICT, problem, "restore the owner's value", JobKind.SYNC_RECORD, fields)
    elif system in plan.write_to:
        found(Kind.MISMATCH, "never filled in by Concord", "write it", JobKind.SYNC_RECORD)
    if plan.undelivered:
        fields = _renamed(plan.undelivered, concord="kept", found="rejected")
        problem = "our last write never arrived"
        found(Kind.MISMATCH, problem, "write it again", JobKind.PUSH_RECORD, fields)
    if plan.look_again:
        verdict.jobs.add(JobKind.SYNC_RECORD)
    elif snapshot.deal_id != known.deal.deal_id:
        ids: dict[str, Any] = {
            "concord": str(known.deal.deal_id),
            "found": str(snapshot.deal_id) if snapshot.deal_id else None,
        }
        problem = "doesn't carry its deal's id"
        found(Kind.MISMATCH, problem, "write it", JobKind.SYNC_RECORD, {"deal_id": ids})
    return verdict


def _renamed(differences: Fields, *, concord: str, found: str) -> Fields:
    return {
        name: {"concord": values[concord], "found": values[found]}
        for name, values in differences.items()
    }
