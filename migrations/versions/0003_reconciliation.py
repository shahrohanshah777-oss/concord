"""reconciliation"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DLQ_STATES = ("open", "replayed", "discarded")


def allow_dlq_states(states: tuple[str, ...]) -> None:
    op.drop_constraint(op.f("ck_dlq_state"), "dlq", type_="check")
    op.create_check_constraint(op.f("ck_dlq_state"), "dlq", sa.column("state").in_(states))


def upgrade() -> None:
    allow_dlq_states((*DLQ_STATES, "superseded"))
    # Nothing has written to this table yet, so the new column needs no default.
    op.add_column("reconcile_runs", sa.Column("correlation_id", sa.Uuid(), nullable=False))
    op.add_column(
        "reconcile_runs",
        sa.Column("report", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.drop_column("reconcile_runs", "drift_counts")


def downgrade() -> None:
    op.add_column(
        "reconcile_runs",
        sa.Column(
            "drift_counts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.drop_column("reconcile_runs", "report")
    op.drop_column("reconcile_runs", "correlation_id")
    op.execute("UPDATE dlq SET state = 'replayed' WHERE state = 'superseded'")
    allow_dlq_states(DLQ_STATES)
