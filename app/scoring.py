"""Score postings against your profile with an LLM, and store the result in the `scores` table.

Usage:
    uv run python -m app.scoring --dry-run            # how many would be scored, no LLM call
    uv run python -m app.scoring --limit 20           # score 20 unscored postings (the default)
    uv run python -m app.scoring --company Stripe     # only one company's postings
    uv run python -m app.scoring --all                # every unscored posting
    uv run python -m app.scoring --all --delay 4      # wait 4 s between calls (rate limits)
"""

import argparse
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import yaml
from pydantic import ValidationError
from sqlalchemy import Select, exists, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings, safe_console
from app.db import PostingRow, ScoreRow, get_engine
from app.decision import Assessment, PostingFacts, decide
from app.llm import LLMBackend, call_llm, default_backend
from app.profile import load_profile, profile_for_llm
from app.user_config import MissingConfigError

# Bump this whenever SYSTEM_PROMPT or build_prompt changes: postings are re-scored per version,
# and evaluation results stay comparable.
PROMPT_VERSION = "v5"

# Long descriptions are cut to bound the size of one call (about 4 characters per token).
MAX_DESCRIPTION_CHARS = 12_000


SYSTEM_PROMPT = """\
You read one job posting for one candidate, described by their profile, and report facts about \
the posting. You do not decide whether the candidate should apply: code makes that decision from \
your facts, so each fact must be accurate and literal.

How to fill each field:
- best_track: the key of the profile track whose target roles are closest to this job.
- role_match: "exact" if the job is one of that track's target roles (or the same job under \
another title); "adjacent" if it is a neighbouring hands-on engineering role (for example data \
or platform engineering for a backend profile, fullstack for a backend profile); "other" for a \
different function (sales, account management, consulting, strategy, support, quality or \
delivery specialist, recruiting, design, marketing), even when the posting mentions AI or the \
candidate's tools. The profile's preferences say which neighbouring roles the candidate accepts: \
follow them.
- title_level: from the words of the "Title:" line only, never from the text: a description \
asking for "a senior profile" or "experienced engineers" does not change it. "senior" for \
senior; "lead" for staff, lead, principal; "manager" for head of, manager, director; "mid" \
for confirmed, experienced, intermediate; "junior" for junior, graduate, entry level; "intern" \
for intern, stagiaire, alternant; "unspecified" when the title states no level.
- years_required: the minimum years of experience the text asks for (for "3-5 years", 3). 0 if \
not stated.
- contract: the contract type of the job; "unspecified" if not stated. A CDI is permanent, a CDD \
is fixed_term, an alternance is apprenticeship.
- location_ok: "yes" if the job location or remote policy fits the candidate's accepted \
locations and remote preference, "no" if it clearly does not, "unclear" if not stated.
- salary_max_eur: the top of the stated yearly gross salary in EUR, 0 if not stated.
- missing_languages: languages the posting requires (not "a plus") that the candidate does not \
speak at the required level.
- missing_must_haves: skills the posting requires (not nice-to-haves) that are absent from the \
candidate's profile. Close equivalents count as present (PostgreSQL for SQL). Short names.
- summary: 2 or 3 short factual points about the role (team, product, stack), in English.
Never invent facts: if the posting does not say, use the "not stated" value.

Answer with a single JSON object and nothing else:
{"best_track": str, "role_match": "exact" | "adjacent" | "other", "title_level": str, \
"years_required": int, "contract": str, "location_ok": "yes" | "no" | "unclear", \
"salary_max_eur": int, "missing_languages": [str], "missing_must_haves": [str], \
"summary": [str]}"""


class ScoringError(RuntimeError):
    pass


def build_prompt(profile_yaml: str, posting: PostingRow) -> str:
    description = posting.description
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[:MAX_DESCRIPTION_CHARS] + "\n[... truncated]"
    remote = {True: "yes", False: "no", None: "not stated"}[posting.remote]
    return (
        "<candidate_profile>\n"
        f"{profile_yaml}"
        "</candidate_profile>\n\n"
        "<job_posting>\n"
        f"Title: {posting.title}\n"
        f"Company: {posting.company}\n"
        f"Location: {posting.location or 'not stated'}\n"
        f"Remote: {remote}\n\n"
        f"{description}\n"
        "</job_posting>"
    )


def parse_output(text: str) -> PostingFacts:
    """Validate the model's JSON. Tolerates a ```json fence around it."""
    cleaned = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        return PostingFacts.model_validate_json(cleaned)
    except ValidationError as exc:
        raise ScoringError(f"invalid model output: {exc.errors()[0]['msg']}") from exc


def assess(text: str, profile_yaml: str) -> tuple[PostingFacts, Assessment]:
    """The model's facts, and the decision the rules of app/decision.py make from them."""
    facts = parse_output(text)
    profile = yaml.safe_load(profile_yaml) or {}
    return facts, decide(facts, profile if isinstance(profile, dict) else {})


def score_posting(
    session: Session, posting: PostingRow, profile_yaml: str, backend: LLMBackend | None = None
) -> ScoreRow:
    """Score one posting. The LLM call is logged even if its output turns out to be invalid."""
    call = call_llm(
        session,
        build_prompt(profile_yaml, posting),
        system=SYSTEM_PROMPT,
        purpose=f"score:{PROMPT_VERSION}",
        response_schema=PostingFacts,
        backend=backend,
    )
    facts, result = assess(call.response or "", profile_yaml)
    row = ScoreRow(
        posting_id=posting.id,
        content_hash=posting.content_hash,
        prompt_version=PROMPT_VERSION,
        model=call.model,
        score=result.fit,
        decision=result.decision,
        track=facts.best_track,
        reasons=result.reasons,
        red_flags=result.red_flags,
        facts={**facts.model_dump(), "rules": result.rules},
        llm_call_id=call.id,
    )
    session.add(row)
    session.commit()
    return row


def latest_scores() -> Select[ScoreRow]:
    """The most recent score of each posting (so a new prompt version replaces older scores)."""
    ranked = select(
        ScoreRow.id,
        func.row_number()
        .over(partition_by=ScoreRow.posting_id, order_by=ScoreRow.created_at.desc())
        .label("rank"),
    ).subquery()
    return select(ScoreRow).join(ranked, ranked.c.id == ScoreRow.id).where(ranked.c.rank == 1)


def unscored_postings(
    session: Session,
    *,
    company: str | None = None,
    limit: int | None = None,
    since: datetime | None = None,
) -> list[PostingRow]:
    """Postings with no score for the current prompt version and their current content.

    `since`: only postings first seen at or after this time (the daily run's new postings).
    """
    already_scored = exists().where(
        ScoreRow.posting_id == PostingRow.id,
        ScoreRow.prompt_version == PROMPT_VERSION,
        ScoreRow.content_hash == PostingRow.content_hash,
    )
    query = select(PostingRow).where(~already_scored).order_by(PostingRow.first_seen_at.desc())
    if company:
        query = query.where(func.lower(PostingRow.company) == company.lower())
    if since is not None:
        query = query.where(PostingRow.first_seen_at >= since)
    if limit is not None:
        query = query.limit(limit)
    return list(session.scalars(query))


MAX_CONSECUTIVE_FAILURES = 3


def is_quota_error(exc: BaseException) -> bool:
    """A rate limit or an exhausted quota (HTTP 429), after the SDK's own retries."""
    for attribute in ("code", "status_code"):
        if getattr(exc, attribute, None) == 429:
            return True
    return "RESOURCE_EXHAUSTED" in str(exc)


@dataclass
class RunResult:
    done: int = 0
    failures: int = 0
    stopped: str | None = None  # why the run stopped early, if it did


def score_many(
    session: Session,
    postings: list[PostingRow],
    profile_yaml: str,
    backend: LLMBackend,
    *,
    delay: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    report: Callable[[str], None] = print,
) -> RunResult:
    """Score postings one by one. Each score is saved at once, so a stopped run can resume."""
    result = RunResult()
    consecutive_failures = 0
    for index, posting in enumerate(postings):
        if index and delay:
            sleep(delay)
        try:
            row = score_posting(session, posting, profile_yaml, backend)
        except Exception as exc:
            session.rollback()
            result.failures += 1
            consecutive_failures += 1
            report(f"  FAILED  {posting.company} | {posting.title}: {exc}")
            if is_quota_error(exc):
                result.stopped = "Quota or rate limit reached: rerun later, or use --delay."
                break
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                result.stopped = (
                    f"Stopping after {MAX_CONSECUTIVE_FAILURES} failures in a row "
                    "(check the key, model or quota)."
                )
                break
            continue
        consecutive_failures = 0
        result.done += 1
        report(f"  {row.score:3d} {row.decision:5s}  {posting.company} | {posting.title}")
    return result


@dataclass
class PendingResult:
    run: RunResult
    left: int  # unscored postings still waiting after this run
    problem: str | None = None  # why scoring stopped early or did not start


def score_pending(
    session: Session,
    *,
    limit: int,
    delay: float = 0.0,
    backend: LLMBackend | None = None,
    profile_yaml: str | None = None,
    report: Callable[[str], None] = print,
) -> PendingResult:
    """Score unscored postings, newest first, at most `limit`: what runs after each collection.

    New postings come first; the older backlog is scored a little at each run.
    """
    postings = unscored_postings(session)
    if not postings:
        return PendingResult(RunResult(), 0)
    try:
        profile_yaml = profile_yaml or profile_for_llm(load_profile())
        backend = backend or default_backend(get_settings())
    except (MissingConfigError, ValueError, RuntimeError) as exc:
        report(f"Scoring skipped: {exc}")
        return PendingResult(RunResult(), len(postings), f"Scoring skipped: {exc}")
    batch = postings[:limit]
    report(f"Scoring {len(batch)} of {len(postings)} unscored posting(s)...")
    result = score_many(session, batch, profile_yaml, backend, delay=delay, report=report)
    return PendingResult(result, len(postings) - result.done, result.stopped)


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Score collected postings against your profile.")
    parser.add_argument("--limit", type=int, default=20, help="Postings to score (default 20).")
    parser.add_argument("--all", action="store_true", help="Score every unscored posting.")
    parser.add_argument("--company", help="Only this company's postings (name as stored).")
    parser.add_argument("--dry-run", action="store_true", help="Count only, no LLM call.")
    parser.add_argument(
        "--delay", type=float, default=0.0, help="Seconds to wait between calls (rate limits)."
    )
    args = parser.parse_args()

    try:
        profile_yaml = profile_for_llm(load_profile())
    except (MissingConfigError, ValueError) as exc:
        print(f"Profile problem: {exc}")
        return 1

    settings = get_settings()
    with sessionmaker(get_engine())() as session:
        try:
            postings = unscored_postings(
                session, company=args.company, limit=None if args.all else args.limit
            )
        except OperationalError:
            print("Cannot reach the database: start it with `docker compose up -d db`.")
            return 1
        print(
            f"{len(postings)} posting(s) to score with {settings.llm_provider}/{settings.llm_model}"
        )
        if args.dry_run or not postings:
            return 0

        try:
            backend = default_backend(settings)
        except RuntimeError as exc:
            print(f"LLM setup problem: {exc}")
            return 1

        result = score_many(session, postings, profile_yaml, backend, delay=args.delay)

    if result.stopped:
        print(result.stopped)
    print(f"\nScored: {result.done} | failed: {result.failures}")
    return 1 if result.stopped else 0


if __name__ == "__main__":
    sys.exit(main())
