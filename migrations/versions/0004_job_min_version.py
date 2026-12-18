"""jobs remember the version they expect to read"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("min_version", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "min_version")
