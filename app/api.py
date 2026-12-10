"""Review API: list scored postings, read one, record your own decision, draft a cover letter."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.db import LetterRow, PostingRow, RunRow, ScoreRow, get_session
from app.letters import (
    DEFAULT_LANGUAGE,
    Language,
    NotInterestedError,
    latest_letter,
    save_edits,
    write_letter,
)
from app.llm import default_backend, letter_backend
from app.manual import ManualPostingError, add_posting, build_posting
from app.profile import load_profile, profile_for_llm
from app.scoring import latest_scores, score_posting
from app.sources.common import make_client

router = APIRouter(prefix="/api")

Status = Literal["new", "interested", "rejected", "applied"]
DecisionFilter = Literal["apply", "maybe", "skip", "unscored"]
SessionDep = Annotated[Session, Depends(get_session)]
Scorer = Callable[[Session, PostingRow], ScoreRow]
LetterWriter = Callable[[Session, PostingRow, Language], LetterRow]


def get_http_client() -> Iterator[httpx.Client]:
    with make_client() as client:
        yield client


def get_scorer() -> Scorer:
    """Scores one posting with your profile and the configured LLM (replaced in tests)."""

    def scorer(session: Session, posting: PostingRow) -> ScoreRow:
        return score_posting(session, posting, profile_for_llm(load_profile()), default_backend())

    return scorer


def get_letter_writer() -> LetterWriter:
    """Drafts a letter with your profile and the configured LLM (replaced in tests)."""

    def writer(session: Session, posting: PostingRow, language: Language) -> LetterRow:
        return write_letter(session, posting, load_profile(), letter_backend(), language=language)

    return writer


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


class ManualPosting(BaseModel):
    """Pasted text (title, company, description), or only the URL of a supported job board."""

    url: str | None = None
    title: str | None = None
    company: str | None = None
    location: str | None = None
    description: str | None = None
    score: bool = True


class ManualResult(BaseModel):
    posting: PostingSummary
    created: bool
    # Set when scoring was asked for but failed: the posting is saved anyway.
    score_error: str | None = None


class RunSummary(BaseModel):
    started_at: datetime
    finished_at: datetime | None
    new: int
    updated: int
    scored: int
    failures: int
    unscored_left: int
    problem: str | None


class Stats(BaseModel):
    postings: int
    by_decision: dict[str, int]
    by_status: dict[str, int]
    last_run: RunSummary | None = None  # the latest automatic collection


class Letter(BaseModel):
    id: str
    posting_id: str
    body: str  # your edited version if you saved one, else the draft
    draft: str  # the draft as written
    edited: bool
    language: str
    track: str | None
    issues: list[str]
    claims: list[dict[str, str]]
    prompt_version: str
    model: str
    created_at: datetime
    updated_at: datetime | None
    posting_changed: bool  # the posting was edited after the letter was drafted


class LetterEdit(BaseModel):
    body: str


class LetterRequest(BaseModel):
    language: Language = DEFAULT_LANGUAGE


def to_letter(letter: LetterRow, posting: PostingRow) -> Letter:
    return Letter(
        id=letter.id,
        posting_id=letter.posting_id,
        body=letter.edited_body if letter.edited_body is not None else letter.body,
        draft=letter.body,
        edited=letter.edited_body is not None,
        language=letter.language,
        track=letter.track,
        issues=letter.issues,
        claims=letter.claims,
        prompt_version=letter.prompt_version,
        model=letter.model,
        created_at=letter.created_at,
        updated_at=letter.updated_at,
        posting_changed=letter.content_hash != posting.content_hash,
    )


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
    since: Annotated[
        datetime | None, Query(description="Only postings first seen at or after this time")
    ] = None,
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
    if since:
        query = query.where(PostingRow.first_seen_at >= as_utc(since))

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


def as_utc(moment: datetime) -> datetime:
    """A time without a time zone is taken as UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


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


@router.post("/postings/manual")
def add_manual_posting(
    body: ManualPosting,
    response: Response,
    session: SessionDep,
    client: Annotated[httpx.Client, Depends(get_http_client)],
    scorer: Annotated[Scorer, Depends(get_scorer)],
) -> ManualResult:
    """Add a posting found elsewhere: pasted text, or a Greenhouse, Lever or Ashby job URL."""
    try:
        posting = build_posting(
            client,
            url=body.url,
            title=body.title,
            company=body.company,
            location=body.location,
            description=body.description,
        )
    except ManualPostingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"The job board answered {exc.response.status_code}: is the link still open?",
        ) from exc
    except httpx.HTTPError as exc:
        detail = f"Could not reach the job board: {exc}"
        raise HTTPException(status_code=502, detail=detail) from exc

    row, created = add_posting(session, posting)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    score_error = None
    if body.score:
        try:
            scorer(session, row)
        except Exception as exc:  # the posting stays saved; the error is shown to you
            session.rollback()
            score_error = f"{type(exc).__name__}: {exc}"
    return ManualResult(
        posting=to_summary(row, latest_score_of(session, row.id)),
        created=created,
        score_error=score_error,
    )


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


@router.get("/postings/{posting_id}/letter")
def read_letter(posting_id: str, session: SessionDep) -> Letter:
    posting = get_posting(session, posting_id)
    letter = latest_letter(session, posting_id)
    if letter is None:
        raise HTTPException(status_code=404, detail="No letter for this posting yet")
    return to_letter(letter, posting)


@router.post("/postings/{posting_id}/letter", status_code=status.HTTP_201_CREATED)
def draft_letter(
    posting_id: str,
    session: SessionDep,
    writer: Annotated[LetterWriter, Depends(get_letter_writer)],
    request: LetterRequest | None = None,
) -> Letter:
    """Draft a new letter (one LLM call), in French unless `{"language": "en"}`.

    Only for postings you marked interested.
    """
    posting = get_posting(session, posting_id)
    language = request.language if request else DEFAULT_LANGUAGE
    try:
        letter = writer(session, posting, language)
    except NotInterestedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:  # the failed call is logged in llm_calls
        session.rollback()
        raise HTTPException(
            status_code=502, detail=f"Drafting failed: {type(exc).__name__}: {exc}"
        ) from exc
    return to_letter(letter, posting)


@router.put("/postings/{posting_id}/letter")
def edit_letter(posting_id: str, edit: LetterEdit, session: SessionDep) -> Letter:
    """Save your edits on the latest draft (the draft itself is kept)."""
    posting = get_posting(session, posting_id)
    letter = latest_letter(session, posting_id)
    if letter is None:
        raise HTTPException(status_code=404, detail="No letter for this posting yet")
    return to_letter(save_edits(session, letter, edit.body), posting)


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
    run = session.scalars(select(RunRow).order_by(RunRow.started_at.desc()).limit(1)).first()
    return Stats(
        postings=total,
        by_decision=by_decision,
        by_status=by_status,
        last_run=RunSummary.model_validate(run, from_attributes=True) if run else None,
    )
