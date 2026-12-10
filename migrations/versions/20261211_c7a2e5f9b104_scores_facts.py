"""scores: facts column (v5 scoring: extracted facts and the decision rules that fired)

Revision ID: c7a2e5f9b104
Revises: b3f8d1e6a927
Create Date: 2026-12-11 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7a2e5f9b104"
down_revision: str | Sequence[str] | None = "b3f8d1e6a927"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("scores") as batch:
        batch.add_column(sa.Column("facts", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("scores") as batch:
        batch.drop_column("facts")
