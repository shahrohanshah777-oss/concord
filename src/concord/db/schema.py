"""Tables, as SQLAlchemy Core. Migrations live in migrations/versions.

A webhook moves through the tables in this order:

    inbox -> jobs -> outbox -> (target system), or dlq when it can't succeed

Rows that a process claims (jobs, outbox) carry `claimed_until`. If the process dies, the claim
runs out and another worker takes the row over.
"""

from enum import StrEnum

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Double,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from concord.models import LlmProvider, System

metadata = MetaData(
    naming_convention={
        "pk": "pk_%(table_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s",
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "ix": "ix_%(table_name)s_%(column_0_N_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
    }
)


class JobKind(StrEnum):
    SYNC_RECORD = "sync_record"
    # Microsoft Graph reports that a list changed, not which item did, so this job asks the
    # source for its changes and enqueues one SYNC_RECORD job per changed record.
    PULL_CHANGES = "pull_changes"
    # Writes Concord's current copy of a deal to one system. Here `source` is the system to write to
    # and `resource_id` is the deal_id.
    PUSH_RECORD = "push_record"


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    DEAD = "dead"


class OutboxState(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    DELIVERED = "delivered"
    SUPERSEDED = "superseded"  # a newer write for the same record replaced it
    DEAD = "dead"


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"  # one request is testing whether the system works again


class DocumentState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"  # read, with or without proposals
    FAILED = "failed"  # can't be read, such as a damaged PDF


class ProposalState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"  # a write to the owner is queued
    REJECTED = "rejected"


class ProposalRoute(StrEnum):
    # A field Concord may write to its owner once a person approves.
    APPROVE_AND_WRITE = "approve_and_write"
    # A field of the CRM's, or a new deal: only its owner's people may change it, in the CRM.
    SUGGEST_TO_OWNER = "suggest_to_owner"


class ListingCheckState(StrEnum):
    CHECKING = "checking"  # the rules found nothing to block; a language model reads it next
    DONE = "done"


class DlqState(StrEnum):
    OPEN = "open"
    REPLAYED = "replayed"
    DISCARDED = "discarded"
    SUPERSEDED = "superseded"  # a later attempt at the same record succeeded


def _enum(kind: type[StrEnum], name: str) -> Enum:
    """Text plus a CHECK constraint, which is easier to extend than a Postgres enum type."""
    return Enum(
        kind,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda members: [member.value for member in members],
    )


def _id() -> Column[int]:
    return Column("id", BigInteger, Identity(always=True), primary_key=True)


def _timestamp(name: str) -> Column[object]:
    return Column(name, DateTime(timezone=True), nullable=False, server_default=func.now())


# Concord's copy of each deal, as last agreed by the owners of its fields. A change in one system
# is planned against this copy, so the other two don't have to be fetched as well.
deals = Table(
    "deals",
    metadata,
    Column("deal_id", Uuid, primary_key=True),
    Column("fields", JSONB, nullable=False),  # PropertyDeal without deal_id
    _timestamp("created_at"),
    _timestamp("updated_at"),
)

mappings = Table(
    "mappings",
    metadata,
    Column("deal_id", ForeignKey("deals.deal_id"), primary_key=True),
    Column("system", _enum(System, "system"), primary_key=True),
    Column("external_id", Text, nullable=False),
    # Ordered version of the newest state read from this system (docs/decisions/0002).
    Column("last_applied_version", BigInteger),
    # Hash of the fields Concord writes here, as of the last confirmed write (0004).
    Column("last_written_hash", Text),
    # Only set for the CRM: the deal was deleted there, so there is nothing left to write to.
    Column("deleted_at", DateTime(timezone=True)),
    _timestamp("updated_at"),
    UniqueConstraint("system", "external_id"),
)

inbox = Table(
    "inbox",
    metadata,
    _id(),
    Column("source", _enum(System, "source"), nullable=False),
    # Built by each source's adapter, because event ids alone aren't always unique (0002).
    Column("dedup_key", Text, nullable=False),
    # Secrets such as Graph's clientState are removed before the payload is stored.
    Column("payload", JSONB, nullable=False),
    Column("correlation_id", Uuid, nullable=False),
    _timestamp("received_at"),
    UniqueConstraint("source", "dedup_key"),
)

jobs = Table(
    "jobs",
    metadata,
    _id(),
    Column("kind", _enum(JobKind, "kind"), nullable=False),
    Column("source", _enum(System, "source"), nullable=False),
    Column("resource_id", Text, nullable=False),
    Column("inbox_id", ForeignKey("inbox.id")),  # empty for jobs we create ourselves
    Column("correlation_id", Uuid, nullable=False),
    Column("state", _enum(JobState, "state"), nullable=False, server_default=JobState.QUEUED),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("attempt_log", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    # Another job for the same record that started later, and so already covered this one.
    Column("absorbed_by", ForeignKey("jobs.id")),
    # The record is known to be at least this new, because a scan or a change feed saw it. A read
    # that returns an older version came from a copy that lags behind, and is tried again (0011).
    Column("min_version", BigInteger),
    # What the record said at min_version. Versions with milliseconds can still be shared by two
    # edits, so a read of that version that says something else may be the older copy too (0011).
    Column("seen_hash", Text),
    _timestamp("run_after"),
    Column("claimed_by", Text),
    Column("claimed_until", DateTime(timezone=True)),
    _timestamp("created_at"),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint(
        "(state = 'running') = (claimed_by IS NOT NULL AND claimed_until IS NOT NULL)",
        name="claimed_while_running",
    ),
    Index("ix_jobs_queued", "run_after", "id", postgresql_where=text("state = 'queued'")),
    Index("ix_jobs_running", "claimed_until", postgresql_where=text("state = 'running'")),
    # One job at a time per record, so a state fetched earlier can't be applied after a later one.
    Index(
        "uq_jobs_running_resource",
        "source",
        "resource_id",
        unique=True,
        postgresql_where=text("state = 'running'"),
    ),
    Index(
        "ix_jobs_queued_resource",
        "source",
        "resource_id",
        postgresql_where=text("state = 'queued'"),
    ),
)

outbox = Table(
    "outbox",
    metadata,
    _id(),
    Column("deal_id", ForeignKey("deals.deal_id"), nullable=False),
    Column("target", _enum(System, "target"), nullable=False),
    Column("fields", JSONB, nullable=False),
    Column("idempotency_key", Text, nullable=False, unique=True),
    Column("job_id", ForeignKey("jobs.id")),
    Column("correlation_id", Uuid, nullable=False),
    Column(
        "state", _enum(OutboxState, "state"), nullable=False, server_default=OutboxState.PENDING
    ),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    # One {at, status, error} object per attempt; copied into the dlq if the write is given up.
    Column("attempt_log", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    _timestamp("next_attempt_at"),
    Column("claimed_by", Text),
    Column("claimed_until", DateTime(timezone=True)),
    _timestamp("created_at"),
    Column("delivered_at", DateTime(timezone=True)),
    CheckConstraint(
        "(state = 'sending') = (claimed_by IS NOT NULL AND claimed_until IS NOT NULL)",
        name="claimed_while_sending",
    ),
    CheckConstraint("(state = 'delivered') = (delivered_at IS NOT NULL)", name="delivered_at_set"),
    Index("ix_outbox_pending", "next_attempt_at", "id", postgresql_where=text("state = 'pending'")),
    Index("ix_outbox_sending", "claimed_until", postgresql_where=text("state = 'sending'")),
    Index("ix_outbox_record", "deal_id", "target", "delivered_at"),
    # For each record: at most one write in flight, and at most one waiting behind it.
    Index(
        "uq_outbox_pending_record",
        "deal_id",
        "target",
        unique=True,
        postgresql_where=text("state = 'pending'"),
    ),
    Index(
        "uq_outbox_sending_record",
        "deal_id",
        "target",
        unique=True,
        postgresql_where=text("state = 'sending'"),
    ),
)

dlq = Table(
    "dlq",
    metadata,
    _id(),
    # What failed: processing a job, or delivering a write.
    Column("job_id", ForeignKey("jobs.id")),
    Column("outbox_id", ForeignKey("outbox.id")),
    Column("deal_id", ForeignKey("deals.deal_id")),
    Column("error", Text, nullable=False),
    # Snapshots, so an entry still explains itself after the live rows move on.
    Column("event", JSONB),
    Column("fetched_state", JSONB),
    Column("planned_write", JSONB),
    Column("attempt_log", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column("correlation_id", Uuid, nullable=False),
    Column("state", _enum(DlqState, "state"), nullable=False, server_default=DlqState.OPEN),
    Column("resolution_reason", Text),
    _timestamp("created_at"),
    Column("resolved_at", DateTime(timezone=True)),
    CheckConstraint("num_nonnulls(job_id, outbox_id) = 1", name="one_origin"),
    CheckConstraint("(state = 'open') = (resolved_at IS NULL)", name="resolved_at_set"),
    CheckConstraint(
        "state <> 'discarded' OR resolution_reason IS NOT NULL", name="discard_needs_reason"
    ),
    Index("ix_dlq_open", "created_at", postgresql_where=text("state = 'open'")),
)

# History that is only ever inserted into: conflicts, writes, repairs, replays and discards.
audit_log = Table(
    "audit_log",
    metadata,
    _id(),
    _timestamp("at"),
    Column("action", Text, nullable=False),
    Column("actor", Text, nullable=False),
    Column("deal_id", ForeignKey("deals.deal_id")),
    Column("system", _enum(System, "system")),
    Column("details", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("correlation_id", Uuid),
    Index("ix_audit_log_deal_id_at", "deal_id", "at"),
)

# Where to continue reading each source's change feed.
source_cursors = Table(
    "source_cursors",
    metadata,
    Column("source", _enum(System, "source"), primary_key=True),
    Column("resource_id", Text, primary_key=True),
    Column("cursor", Text, nullable=False),
    _timestamp("updated_at"),
)

# Rate limit and circuit breaker of each system, shared by every worker process. One row each.
target_health = Table(
    "target_health",
    metadata,
    # A system Concord syncs, or a language model provider (docs/decisions/0013).
    Column(
        "system",
        Enum(
            *[*System, *LlmProvider],
            name="system",
            native_enum=False,
            create_constraint=True,
            length=32,
        ),
        primary_key=True,
    ),
    Column("tokens", Double, nullable=False, server_default=text("0")),
    _timestamp("refilled_at"),
    Column(
        "breaker",
        _enum(BreakerState, "breaker"),
        nullable=False,
        server_default=BreakerState.CLOSED,
    ),
    Column("failures", Integer, nullable=False, server_default=text("0")),  # in a row
    Column("failed_probes", Integer, nullable=False, server_default=text("0")),  # in a row
    # No requests before this time: the breaker is open, or the system told us to slow down.
    Column("blocked_until", DateTime(timezone=True)),
)

reconcile_runs = Table(
    "reconcile_runs",
    metadata,
    _id(),
    Column("dry_run", Boolean, nullable=False),
    Column("correlation_id", Uuid, nullable=False),  # shared by all the jobs of its repairs
    _timestamp("started_at"),
    Column("finished_at", DateTime(timezone=True)),
    Column("report", JSONB),
    Column("error", Text),
)


# --- AI layer (docs/decisions/0013, 0014). Nothing in the sync core reads these tables.

EMBEDDING_DIMENSIONS = 384  # BAAI/bge-small-en-v1.5

# A document to read, such as an offering memorandum. Claimed like a job.
documents = Table(
    "documents",
    metadata,
    _id(),
    Column("sha256", Text, nullable=False, unique=True),  # the same file twice is read once
    Column("filename", Text, nullable=False),
    Column("media_type", Text, nullable=False),
    Column("content", LargeBinary, nullable=False),
    Column(
        "state", _enum(DocumentState, "state"), nullable=False, server_default=DocumentState.QUEUED
    ),
    _timestamp("run_after"),
    Column("claimed_by", Text),
    Column("claimed_until", DateTime(timezone=True)),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("error", Text),
    # The deal it was matched to, if any, and how: candidates, scores and the decision.
    Column("deal_id", ForeignKey("deals.deal_id")),
    Column("match", JSONB),
    # What happened, for the eval and for people: fields found, dropped and why, tokens, model.
    Column("result", JSONB),
    Column("correlation_id", Uuid, nullable=False),
    _timestamp("created_at"),
    Column("finished_at", DateTime(timezone=True)),
    Index("ix_documents_queued", "run_after", postgresql_where=text("state = 'queued'")),
)

document_chunks = Table(
    "document_chunks",
    metadata,
    _id(),
    Column("document_id", ForeignKey("documents.id", ondelete="CASCADE"), nullable=False),
    Column("page", Integer, nullable=False),  # from 1
    Column("ordinal", Integer, nullable=False),
    Column("text", Text, nullable=False),
    Column("embedding", Vector(EMBEDDING_DIMENSIONS), nullable=False),
    UniqueConstraint("document_id", "ordinal"),
)

# The listing guardrail's verdict on each deal's public description (docs/decisions/0016). Every
# write to WordPress carries it, and WordPress shows only copy with a verdict that lets it through.
listing_checks = Table(
    "listing_checks",
    metadata,
    Column("deal_id", ForeignKey("deals.deal_id"), primary_key=True),
    # What the verdict is about. A change to either means the copy is checked again.
    Column("description_sha256", Text, nullable=False),
    Column("private_sha256", Text, nullable=False),
    Column("state", _enum(ListingCheckState, "state"), nullable=False),
    Column("verdict", JSONB, nullable=False),  # a guardrail Verdict, as WordPress gets it
    Column("claimed_by", Text),
    Column("claimed_until", DateTime(timezone=True)),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("correlation_id", Uuid, nullable=False),
    _timestamp("created_at"),
    _timestamp("updated_at"),
    Index("ix_listing_checks_checking", "updated_at", postgresql_where=text("state = 'checking'")),
)

# Embeddings of deal addresses, to match documents to deals. Refreshed when an address changes.
deal_embeddings = Table(
    "deal_embeddings",
    metadata,
    Column("deal_id", ForeignKey("deals.deal_id", ondelete="CASCADE"), primary_key=True),
    Column("text", Text, nullable=False),
    Column("embedding", Vector(EMBEDDING_DIMENSIONS), nullable=False),
    _timestamp("updated_at"),
)

# A change that a document suggests. Never written anywhere until a person approves it.
proposals = Table(
    "proposals",
    metadata,
    _id(),
    Column("document_id", ForeignKey("documents.id"), nullable=False),
    Column("deal_id", ForeignKey("deals.deal_id")),  # none for a proposed new deal
    Column("field", Text, nullable=False),
    Column("value", JSONB, nullable=False),
    Column("owner", _enum(System, "owner"), nullable=False),
    Column("route", _enum(ProposalRoute, "route"), nullable=False),
    # Where in the document the value comes from: page, quote, and that the quote was checked.
    Column("citation", JSONB, nullable=False),
    Column("confidence", Double, nullable=False),
    # Reasons for a person to look twice, such as text in the document that reads like orders.
    Column("flags", JSONB, nullable=False, server_default=text("'[]'::jsonb")),
    Column(
        "state", _enum(ProposalState, "state"), nullable=False, server_default=ProposalState.PENDING
    ),
    Column("decided_by", Text),
    Column("decided_at", DateTime(timezone=True)),
    Column("reason", Text),
    Column("outbox_id", ForeignKey("outbox.id")),
    Column("correlation_id", Uuid, nullable=False),
    _timestamp("created_at"),
    CheckConstraint("(state = 'pending') = (decided_at IS NULL)", name="decided_at_set"),
    CheckConstraint(
        "state <> 'approved' OR route = 'approve_and_write'", name="only_approved_writes"
    ),
    Index("ix_proposals_pending", "created_at", postgresql_where=text("state = 'pending'")),
)

# One row per call to a language model, or per answer from the cache: the trace.
llm_calls = Table(
    "llm_calls",
    metadata,
    _id(),
    _timestamp("at"),
    Column("prompt", Text, nullable=False),  # name@version
    Column("provider", Text, nullable=False),
    Column("model", Text, nullable=False),
    Column("request_hash", Text, nullable=False),
    Column("input_tokens", Integer, nullable=False, server_default=text("0")),
    Column("output_tokens", Integer, nullable=False, server_default=text("0")),
    Column("latency_ms", Integer, nullable=False),
    Column("cache_hit", Boolean, nullable=False),
    # ok, invalid (didn't match the schema), error, or unavailable (not sent)
    Column("outcome", Text, nullable=False),
    Column("error", Text),
    Column("document_id", ForeignKey("documents.id", ondelete="SET NULL")),
    Column("correlation_id", Uuid),
)

# Answers by content hash of the request, so the same question isn't paid for twice.
llm_cache = Table(
    "llm_cache",
    metadata,
    Column("request_hash", Text, primary_key=True),
    Column("provider", Text, nullable=False),
    Column("model", Text, nullable=False),
    Column("response", JSONB, nullable=False),
    Column("input_tokens", Integer, nullable=False),
    Column("output_tokens", Integer, nullable=False),
    _timestamp("created_at"),
)

# Requests and tokens per provider and UTC day, against the daily budget.
llm_usage = Table(
    "llm_usage",
    metadata,
    Column("provider", Text, primary_key=True),
    Column("day", Date, primary_key=True),
    Column("requests", Integer, nullable=False, server_default=text("0")),
    Column("tokens", Integer, nullable=False, server_default=text("0")),
)
