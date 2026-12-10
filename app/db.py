"""Database access (SQLAlchemy 2) and tables. Schema changes go through Alembic (migrations/)."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Engine,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import get_settings


class Base(DeclarativeBase):
    pass


class LLMCall(Base):
    """One call to a model. Every call goes through app.llm.call_llm, which writes here."""

    __tablename__ = "llm_calls"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), index=True
    )
    model: Mapped[str] = mapped_column(String(100))
    purpose: Mapped[str | None] = mapped_column(String(100))
    system: Mapped[str | None] = mapped_column(Text)
    prompt: Mapped[str] = mapped_column(Text)
    response: Mapped[str | None] = mapped_column(Text)
    stop_reason: Mapped[str | None] = mapped_column(String(50))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class PostingRow(Base):
    """A collected posting (mirror of app.models.Posting). One row per (source, source_id)."""

    __tablename__ = "postings"
    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_postings_source"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    source: Mapped[str] = mapped_column(String(30), index=True)
    source_id: Mapped[str] = mapped_column(String(200))
    url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    company: Mapped[str] = mapped_column(String(200), index=True)
    location: Mapped[str] = mapped_column(Text, default="")
    remote: Mapped[bool | None] = mapped_column(Boolean)
    description: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    # Your own decision, set from the review page: new, interested, rejected or applied.
    status: Mapped[str] = mapped_column(String(20), server_default="new", default="new")
    status_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ScoreRow(Base):
    """The LLM's assessment of one posting, per prompt version and per posting version."""

    __tablename__ = "scores"
    __table_args__ = (
        UniqueConstraint("posting_id", "prompt_version", "content_hash", name="uq_scores_version"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    posting_id: Mapped[str] = mapped_column(
        ForeignKey("postings.id", ondelete="CASCADE"), index=True
    )
    content_hash: Mapped[str] = mapped_column(String(64))  # the posting version that was scored
    prompt_version: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(100))
    score: Mapped[int] = mapped_column(Integer)
    decision: Mapped[str] = mapped_column(String(10))
    track: Mapped[str | None] = mapped_column(String(100))
    reasons: Mapped[list[str]] = mapped_column(JSON)
    red_flags: Mapped[list[str]] = mapped_column(JSON)
    # From v5: the facts the model extracted, and the decision rules that fired ("rules").
    facts: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    llm_call_id: Mapped[str | None] = mapped_column(ForeignKey("llm_calls.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class LetterRow(Base):
    """A draft cover letter for a posting you marked interested. Each draft is kept."""

    __tablename__ = "letters"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    posting_id: Mapped[str] = mapped_column(
        ForeignKey("postings.id", ondelete="CASCADE"), index=True
    )
    content_hash: Mapped[str] = mapped_column(String(64))  # the posting version it was written for
    prompt_version: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(100))
    track: Mapped[str | None] = mapped_column(String(100))
    language: Mapped[str] = mapped_column(String(10))
    body: Mapped[str] = mapped_column(Text)  # the draft as written, with your signature added
    edited_body: Mapped[str | None] = mapped_column(Text)  # your own edits, if any
    claims: Mapped[list[dict[str, str]]] = mapped_column(JSON)  # facts used, with profile quotes
    issues: Mapped[list[str]] = mapped_column(JSON)  # grounding problems found after writing
    llm_call_id: Mapped[str | None] = mapped_column(ForeignKey("llm_calls.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RunRow(Base):
    """One automatic collection run (the worker): what it found and scored, and how it ended."""

    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    new: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)
    scored: Mapped[int] = mapped_column(Integer, default=0)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    unscored_left: Mapped[int] = mapped_column(Integer, default=0)
    # Why collection or scoring stopped early or failed; None if all went well.
    problem: Mapped[str | None] = mapped_column(Text)


@lru_cache
def get_engine() -> Engine:
    url = get_settings().database_url
    if url in ("sqlite://", "sqlite:///:memory:"):
        # In-memory SQLite (tests): one shared connection, usable from the API's worker thread.
        return create_engine(url, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    # Fail in seconds, not minutes, when the database is not running.
    connect_args = {"connect_timeout": 5} if url.startswith("postgresql") else {}
    return create_engine(url, pool_pre_ping=True, connect_args=connect_args)


def get_session() -> Iterator[Session]:
    with sessionmaker(get_engine())() as session:
        yield session
