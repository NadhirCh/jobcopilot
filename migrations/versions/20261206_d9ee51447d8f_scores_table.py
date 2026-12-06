"""scores table: one LLM assessment per posting, prompt version and posting version

Revision ID: d9ee51447d8f
Revises: 2bae314c80de
Create Date: 2026-12-06 18:55:57.670311
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d9ee51447d8f"
down_revision: str | Sequence[str] | None = "2bae314c80de"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "scores",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("posting_id", sa.String(length=36), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=20), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("decision", sa.String(length=10), nullable=False),
        sa.Column("track", sa.String(length=100), nullable=True),
        sa.Column("reasons", sa.JSON(), nullable=False),
        sa.Column("red_flags", sa.JSON(), nullable=False),
        sa.Column("llm_call_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["llm_call_id"],
            ["llm_calls.id"],
        ),
        sa.ForeignKeyConstraint(["posting_id"], ["postings.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "posting_id", "prompt_version", "content_hash", name="uq_scores_version"
        ),
    )
    op.create_index(op.f("ix_scores_posting_id"), "scores", ["posting_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_scores_posting_id"), table_name="scores")
    op.drop_table("scores")
