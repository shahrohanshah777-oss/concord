"""The listing guardrail's verdicts"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "listing_checks",
        sa.Column("deal_id", sa.Uuid(), nullable=False),
        sa.Column("description_sha256", sa.Text(), nullable=False),
        sa.Column("private_sha256", sa.Text(), nullable=False),
        sa.Column(
            "state",
            sa.Enum(
                "checking",
                "done",
                name="state",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("verdict", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("claimed_by", sa.Text(), nullable=True),
        sa.Column("claimed_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("correlation_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["deal_id"], ["deals.deal_id"], name=op.f("fk_listing_checks_deal_id_deals")
        ),
        sa.PrimaryKeyConstraint("deal_id", name=op.f("pk_listing_checks")),
    )
    op.create_index(
        "ix_listing_checks_checking",
        "listing_checks",
        ["updated_at"],
        unique=False,
        postgresql_where=sa.text("state = 'checking'"),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_listing_checks_checking",
        table_name="listing_checks",
        postgresql_where=sa.text("state = 'checking'"),
    )
    op.drop_table("listing_checks")
