"""Jobs remember what the record said at the version a scan saw"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("seen_hash", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "seen_hash")
