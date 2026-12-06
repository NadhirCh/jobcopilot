"""posting status: your own decision on each posting (new, interested, rejected, applied)

Revision ID: 2a4e63cf2826
Revises: d9ee51447d8f
Create Date: 2026-12-06 21:00:52.947935
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2a4e63cf2826"
down_revision: str | Sequence[str] | None = "d9ee51447d8f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "postings", sa.Column("status", sa.String(length=20), server_default="new", nullable=False)
    )
    op.add_column(
        "postings", sa.Column("status_updated_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("postings", "status_updated_at")
    op.drop_column("postings", "status")
