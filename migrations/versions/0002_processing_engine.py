"""processing engine"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JOB_KINDS = ("sync_record", "pull_changes")
WRITE_STATES = ("pending", "sending", "delivered", "dead")


def allow_only(table: str, column: str, values: tuple[str, ...]) -> None:
    name = op.f(f"ck_{table}_{column}")
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, sa.column(column).in_(values))


def upgrade() -> None:
    allow_only("jobs", "kind", (*JOB_KINDS, "push_record"))
    allow_only("outbox", "state", (*WRITE_STATES, "superseded"))
    op.create_table(
        "source_cursors",
        sa.Column(
            "source",
            sa.Enum(
                "crm",
                "lists",
                "wordpress",
                name="source",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("resource_id", sa.Text(), nullable=False),
        sa.Column("cursor", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("source", "resource_id", name=op.f("pk_source_cursors")),
    )
    target_health = op.create_table(
        "target_health",
        sa.Column(
            "system",
            sa.Enum(
                "crm",
                "lists",
                "wordpress",
                name="system",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("tokens", sa.Double(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "refilled_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "breaker",
            sa.Enum(
                "closed",
                "open",
                "half_open",
                name="breaker",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="closed",
            nullable=False,
        ),
        sa.Column("failures", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("failed_probes", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("blocked_until", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("system", name=op.f("pk_target_health")),
    )
    op.bulk_insert(target_health, [{"system": name} for name in ("crm", "lists", "wordpress")])
    op.add_column(
        "jobs",
        sa.Column(
            "attempt_log",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column("jobs", sa.Column("absorbed_by", sa.BigInteger(), nullable=True))
    op.create_index(
        "ix_jobs_queued_resource",
        "jobs",
        ["source", "resource_id"],
        unique=False,
        postgresql_where=sa.text("state = 'queued'"),
    )
    op.create_index(
        "uq_jobs_running_resource",
        "jobs",
        ["source", "resource_id"],
        unique=True,
        postgresql_where=sa.text("state = 'running'"),
    )
    op.create_foreign_key(op.f("fk_jobs_absorbed_by"), "jobs", "jobs", ["absorbed_by"], ["id"])
    op.drop_column("jobs", "last_error")
    op.add_column("mappings", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.drop_index(
        op.f("ix_outbox_unfinished"),
        table_name="outbox",
        postgresql_where=sa.text("state IN ('pending', 'sending')"),
    )
    op.create_index(
        "ix_outbox_record", "outbox", ["deal_id", "target", "delivered_at"], unique=False
    )
    op.create_index(
        "uq_outbox_pending_record",
        "outbox",
        ["deal_id", "target"],
        unique=True,
        postgresql_where=sa.text("state = 'pending'"),
    )
    op.create_index(
        "uq_outbox_sending_record",
        "outbox",
        ["deal_id", "target"],
        unique=True,
        postgresql_where=sa.text("state = 'sending'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_outbox_sending_record",
        table_name="outbox",
        postgresql_where=sa.text("state = 'sending'"),
    )
    op.drop_index(
        "uq_outbox_pending_record",
        table_name="outbox",
        postgresql_where=sa.text("state = 'pending'"),
    )
    op.drop_index("ix_outbox_record", table_name="outbox")
    op.create_index(
        op.f("ix_outbox_unfinished"),
        "outbox",
        ["deal_id", "target", "id"],
        unique=False,
        postgresql_where=sa.text("state IN ('pending', 'sending')"),
    )
    op.drop_column("mappings", "deleted_at")
    op.add_column("jobs", sa.Column("last_error", sa.TEXT(), autoincrement=False, nullable=True))
    op.drop_constraint(op.f("fk_jobs_absorbed_by"), "jobs", type_="foreignkey")
    op.drop_index(
        "uq_jobs_running_resource", table_name="jobs", postgresql_where=sa.text("state = 'running'")
    )
    op.drop_index(
        "ix_jobs_queued_resource", table_name="jobs", postgresql_where=sa.text("state = 'queued'")
    )
    op.drop_column("jobs", "absorbed_by")
    op.drop_column("jobs", "attempt_log")
    op.drop_table("target_health")
    op.drop_table("source_cursors")
    allow_only("outbox", "state", WRITE_STATES)
    allow_only("jobs", "kind", JOB_KINDS)
