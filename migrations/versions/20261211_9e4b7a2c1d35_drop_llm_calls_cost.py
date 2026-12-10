"""llm_calls: drop the cost_usd column (costs are no longer tracked)

Revision ID: 9e4b7a2c1d35
Revises: 7c1d2e9f4a10
Create Date: 2026-12-11 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9e4b7a2c1d35"
down_revision: str | Sequence[str] | None = "7c1d2e9f4a10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("llm_calls") as batch:
        batch.drop_column("cost_usd")


def downgrade() -> None:
    # The column comes back empty: dropped values are not restored.
    with op.batch_alter_table("llm_calls") as batch:
        batch.add_column(sa.Column("cost_usd", sa.Numeric(precision=12, scale=6), nullable=True))
