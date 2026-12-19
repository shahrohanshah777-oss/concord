"""Documents and proposals in Postgres, and the only way from a proposal to a write.

Approving is the step a person takes. Nothing in the AI layer calls `approve`; the CLI does, with
the name of whoever approved. A test checks that no other path creates an outbox row.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Row, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncEngine

from concord.ai.intake.documents import media_type
from concord.ai.intake.planning import Planned, merged
from concord.db.claims import in_seconds
from concord.db.records import audit, lock_deal, queue_write
from concord.db.schema import (
    DocumentState,
    ProposalRoute,
    ProposalState,
    documents,
    proposals,
)
from concord.metrics import PROPOSALS_DECIDED
from concord.models import PropertyDeal, System


class ProposalError(Exception):
    """The proposal can't be decided as asked."""


@dataclass(frozen=True)
class Document:
    id: int
    filename: str
    media_type: str
    content: bytes
    attempts: int
    correlation_id: UUID
    claimed_by: str


async def add_document(engine: AsyncEngine, filename: str, content: bytes) -> tuple[int, bool]:
    """Queues a document. Returns its id, and False if the same file was added before."""
    digest = hashlib.sha256(content).hexdigest()
    values = {
        "sha256": digest,
        "filename": filename,
        "media_type": media_type(filename),
        "content": content,
        "correlation_id": uuid4(),
    }
    async with engine.begin() as db:
        added = await db.scalar(
            upsert(documents).values(values).on_conflict_do_nothing().returning(documents.c.id)
        )
        if added is not None:
            return added, True
        query = select(documents.c.id).where(documents.c.sha256 == digest)
        existing: int = (await db.execute(query)).scalar_one()
    return existing, False


async def claim_document(engine: AsyncEngine, worker: str, lease_seconds: float) -> Document | None:
    """The oldest document that is due, or one whose reader died."""
    claimable = (
        select(documents.c.id)
        .where(
            ((documents.c.state == DocumentState.QUEUED) & (documents.c.run_after <= func.now()))
            | (
                (documents.c.state == DocumentState.RUNNING)
                & (documents.c.claimed_until < func.now())
            )
        )
        .order_by(documents.c.run_after, documents.c.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    claim = (
        update(documents)
        .where(documents.c.id == claimable.scalar_subquery())
        .values(
            state=DocumentState.RUNNING,
            claimed_by=f"{worker}/{uuid4().hex}",
            claimed_until=in_seconds(lease_seconds),
            attempts=documents.c.attempts + 1,
        )
        .returning(
            documents.c.id,
            documents.c.filename,
            documents.c.media_type,
            documents.c.content,
            documents.c.attempts,
            documents.c.correlation_id,
            documents.c.claimed_by,
        )
    )
    async with engine.begin() as db:
        row = (await db.execute(claim)).first()
    return None if row is None else Document(*row)


async def finish_document(
    engine: AsyncEngine,
    document: Document,
    *,
    deal_id: UUID | None,
    match: dict[str, Any],
    result: dict[str, Any],
    planned: Sequence[Planned],
) -> list[int]:
    """Saves the result and the proposals together. Returns the proposal ids."""
    async with engine.begin() as db:
        done = await db.execute(
            update(documents)
            .where(documents.c.id == document.id, documents.c.claimed_by == document.claimed_by)
            .values(
                state=DocumentState.DONE,
                claimed_by=None,
                claimed_until=None,
                deal_id=deal_id,
                match=match,
                result=result,
                error=None,
                finished_at=func.now(),
            )
        )
        if done.rowcount != 1:
            return []  # our lease ran out and someone else has it now
        ids = []
        for found in planned:
            proposal_id = await db.scalar(
                insert(proposals)
                .values(
                    document_id=document.id,
                    deal_id=deal_id,
                    field=found.field,
                    value=found.value,
                    owner=found.owner,
                    route=found.route,
                    citation=found.citation,
                    confidence=found.confidence,
                    flags=found.flags,
                    correlation_id=document.correlation_id,
                )
                .returning(proposals.c.id)
            )
            ids.append(proposal_id)
        return ids


async def put_back(
    engine: AsyncEngine, document: Document, *, retry_in: float | None, error: str
) -> None:
    """Try again later, or give up for good if `retry_in` is None."""
    state = DocumentState.FAILED if retry_in is None else DocumentState.QUEUED
    values: dict[str, Any] = {
        "state": state,
        "claimed_by": None,
        "claimed_until": None,
        "error": error[:2000],
    }
    if retry_in is not None:
        values["run_after"] = in_seconds(retry_in)
    else:
        values["finished_at"] = func.now()
    async with engine.begin() as db:
        await db.execute(
            update(documents)
            .where(documents.c.id == document.id, documents.c.claimed_by == document.claimed_by)
            .values(values)
        )


# --- Proposals: listing them, and the decisions people make


async def list_proposals(
    engine: AsyncEngine, *, route: ProposalRoute | None = None, pending_only: bool = True
) -> Sequence[Row[Any]]:
    query = select(proposals).order_by(proposals.c.id)
    if pending_only:
        query = query.where(proposals.c.state == ProposalState.PENDING)
    if route is not None:
        query = query.where(proposals.c.route == route)
    async with engine.connect() as db:
        return (await db.execute(query)).all()


async def approve(
    engine: AsyncEngine, proposal_id: int, by: str, *, accept_flags: bool = False
) -> int:
    """Queues the write to the field's owner, through the normal outbox. Returns the write's id.

    A proposal from a document that seemed to give orders needs `accept_flags`: someone has to
    have read the document, not only the proposal.
    """
    async with engine.begin() as db:
        found = await _pending(db, proposal_id)
        if found.flags and not accept_flags:
            raise ProposalError(
                f"proposal {proposal_id} is flagged ({', '.join(found.flags)}): read document"
                f" {found.document_id} first, then approve with --accept-flags"
            )
        if found.route != ProposalRoute.APPROVE_AND_WRITE:
            raise ProposalError(
                f"proposal {proposal_id} is a suggestion for the {found.owner} owner, who decides"
                " in their own system; it can only be rejected here"
            )
        deal = await lock_deal(db, found.deal_id) if found.deal_id else None
        if deal is None:
            raise ProposalError(f"proposal {proposal_id} has no deal")
        owner = System(found.owner)
        current = deal.model_dump(mode="json")
        value = merged(found.field, current.get(found.field), found.value)
        PropertyDeal.model_validate(current | {found.field: value})
        # The copies Concord writes anyway, plus the approved value of the owner's field.
        outbox_id = await queue_write(
            db, deal, owner, correlation_id=found.correlation_id, approved={found.field: value}
        )
        await _decide(db, proposal_id, ProposalState.APPROVED, by, outbox_id=outbox_id)
        await audit(
            db,
            "proposal_approved",
            actor=by,
            deal_id=deal.deal_id,
            system=owner,
            correlation_id=found.correlation_id,
            details={"proposal_id": proposal_id, "field": found.field, "value": value},
        )
    PROPOSALS_DECIDED.labels("approved").inc()
    return outbox_id


async def reject(engine: AsyncEngine, proposal_id: int, by: str, reason: str) -> None:
    async with engine.begin() as db:
        found = await _pending(db, proposal_id)
        await _decide(db, proposal_id, ProposalState.REJECTED, by, reason=reason)
        await audit(
            db,
            "proposal_rejected",
            actor=by,
            deal_id=found.deal_id,
            correlation_id=found.correlation_id,
            details={"proposal_id": proposal_id, "field": found.field, "reason": reason},
        )
    PROPOSALS_DECIDED.labels("rejected").inc()


async def _pending(db: Any, proposal_id: int) -> Any:
    found = (
        await db.execute(select(proposals).where(proposals.c.id == proposal_id).with_for_update())
    ).first()
    if found is None:
        raise ProposalError(f"there is no proposal {proposal_id}")
    if found.state != ProposalState.PENDING:
        raise ProposalError(f"proposal {proposal_id} is already {found.state}")
    return found


async def _decide(
    db: Any,
    proposal_id: int,
    state: ProposalState,
    by: str,
    *,
    reason: str | None = None,
    outbox_id: int | None = None,
) -> None:
    await db.execute(
        update(proposals)
        .where(proposals.c.id == proposal_id)
        .values(
            state=state, decided_by=by, decided_at=func.now(), reason=reason, outbox_id=outbox_id
        )
    )


def describe(row: Any) -> str:
    when: datetime = row.created_at
    flags = f"  [{', '.join(row.flags)}]" if row.flags else ""
    decided = "" if row.state == ProposalState.PENDING else f"  {row.state} by {row.decided_by}"
    return (
        f"{row.id}  {when:%Y-%m-%d %H:%M}  {row.route}  deal {row.deal_id or '(new)'}  "
        f"{row.field} = {row.value!r}  (page {row.citation.get('page')}, "
        f"confidence {row.confidence:.2f}){flags}{decided}"
    )
