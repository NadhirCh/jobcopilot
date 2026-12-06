"""Review API: list scored postings, read one, and record your own decision on it."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app.db import PostingRow, ScoreRow, get_session

router = APIRouter(prefix="/api")

Status = Literal["new", "interested", "rejected", "applied"]
DecisionFilter = Literal["apply", "maybe", "skip", "unscored"]
SessionDep = Annotated[Session, Depends(get_session)]


class PostingSummary(BaseModel):
    id: str
    title: str
    company: str
    location: str
    url: str | None
    source: str
    remote: bool | None
    first_seen_at: datetime
    status: str
    score: int | None
    decision: str | None
    track: str | None
    reasons: list[str]
    red_flags: list[str]
    prompt_version: str | None
    # True when the posting changed after it was scored.
    score_outdated: bool


class PostingDetail(PostingSummary):
    description: str
    published_at: datetime | None


class PostingPage(BaseModel):
    total: int
    items: list[PostingSummary]


class StatusUpdate(BaseModel):
    status: Status


class Stats(BaseModel):
    postings: int
    by_decision: dict[str, int]
    by_status: dict[str, int]


def latest_scores() -> Select[ScoreRow]:
    """The most recent score of each posting (so a new prompt version replaces older scores)."""
    ranked = select(
        ScoreRow.id,
        func.row_number()
        .over(partition_by=ScoreRow.posting_id, order_by=ScoreRow.created_at.desc())
        .label("rank"),
    ).subquery()
    return select(ScoreRow).join(ranked, ranked.c.id == ScoreRow.id).where(ranked.c.rank == 1)


def to_summary(posting: PostingRow, score: ScoreRow | None) -> PostingSummary:
    return PostingSummary(
        id=posting.id,
        title=posting.title,
        company=posting.company,
        location=posting.location,
        url=posting.url,
        source=posting.source,
        remote=posting.remote,
        first_seen_at=posting.first_seen_at,
        status=posting.status,
        score=score.score if score else None,
        decision=score.decision if score else None,
        track=score.track if score else None,
        reasons=score.reasons if score else [],
        red_flags=score.red_flags if score else [],
        prompt_version=score.prompt_version if score else None,
        score_outdated=bool(score and score.content_hash != posting.content_hash),
    )


@router.get("/postings")
def list_postings(
    session: SessionDep,
    decision: Annotated[list[DecisionFilter] | None, Query()] = None,
    status: Annotated[list[Status] | None, Query()] = None,
    min_score: Annotated[int, Query(ge=0, le=100)] = 0,
    company: str | None = None,
    q: Annotated[str | None, Query(description="Text to find in the title")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PostingPage:
    """Postings with their latest score, best scores first."""
    scored = latest_scores().subquery()
    query = select(PostingRow, scored.c.id).outerjoin(scored, scored.c.posting_id == PostingRow.id)

    if decision:
        wanted = [d for d in decision if d != "unscored"]
        conditions = [scored.c.decision.in_(wanted)] if wanted else []
        if "unscored" in decision:
            conditions.append(scored.c.id.is_(None))
        query = query.where(or_(*conditions))
    if status:
        query = query.where(PostingRow.status.in_(status))
    if min_score:
        query = query.where(scored.c.score >= min_score)
    if company:
        query = query.where(func.lower(PostingRow.company) == company.lower())
    if q:
        query = query.where(PostingRow.title.ilike(f"%{q}%"))

    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = session.execute(
        query.order_by(
            scored.c.score.desc().nulls_last(), PostingRow.first_seen_at.desc(), PostingRow.id
        )
        .limit(limit)
        .offset(offset)
    ).all()
    score_ids = [score_id for _, score_id in rows if score_id]
    scores = {s.id: s for s in session.scalars(select(ScoreRow).where(ScoreRow.id.in_(score_ids)))}
    items = [to_summary(posting, scores.get(score_id)) for posting, score_id in rows]
    return PostingPage(total=total, items=items)


def get_posting(session: Session, posting_id: str) -> PostingRow:
    posting = session.get(PostingRow, posting_id)
    if posting is None:
        raise HTTPException(status_code=404, detail="Posting not found")
    return posting


def latest_score_of(session: Session, posting_id: str) -> ScoreRow | None:
    return session.scalars(
        select(ScoreRow)
        .where(ScoreRow.posting_id == posting_id)
        .order_by(ScoreRow.created_at.desc())
        .limit(1)
    ).first()


@router.get("/postings/{posting_id}")
def read_posting(posting_id: str, session: SessionDep) -> PostingDetail:
    posting = get_posting(session, posting_id)
    summary = to_summary(posting, latest_score_of(session, posting_id))
    return PostingDetail(
        **summary.model_dump(),
        description=posting.description,
        published_at=posting.published_at,
    )


@router.post("/postings/{posting_id}/status")
def update_status(posting_id: str, update: StatusUpdate, session: SessionDep) -> PostingSummary:
    """Record your decision. JobCopilot never applies anywhere: "applied" is only a note for you."""
    posting = get_posting(session, posting_id)
    posting.status = update.status
    posting.status_updated_at = datetime.now(UTC)
    session.commit()
    return to_summary(posting, latest_score_of(session, posting_id))


@router.get("/stats")
def stats(session: SessionDep) -> Stats:
    score = latest_scores().subquery()
    rows = session.execute(
        select(score.c.decision, func.count())
        .select_from(PostingRow)
        .outerjoin(score, score.c.posting_id == PostingRow.id)
        .group_by(score.c.decision)
    ).all()
    by_decision = {decision or "unscored": count for decision, count in rows}
    by_status: dict[str, int] = dict(
        session.execute(select(PostingRow.status, func.count()).group_by(PostingRow.status)).all()
    )
    total = session.scalar(select(func.count()).select_from(PostingRow)) or 0
    return Stats(postings=total, by_decision=by_decision, by_status=by_status)
