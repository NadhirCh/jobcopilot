"""Score postings against your profile with an LLM, and store the result in the `scores` table.

Usage:
    uv run python -m app.scoring --dry-run            # what would be scored, and its estimated cost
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
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import exists, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings, safe_console
from app.db import LLMCall, PostingRow, ScoreRow, get_engine
from app.llm import LLMBackend, call_llm, cost_usd, default_backend
from app.profile import load_profile, profile_for_llm
from app.user_config import MissingConfigError

# Bump this whenever SYSTEM_PROMPT or build_prompt changes: postings are re-scored per version,
# and evaluation results stay comparable.
PROMPT_VERSION = "v4"

# Long descriptions are cut to bound the cost of one call (about 4 characters per token).
MAX_DESCRIPTION_CHARS = 12_000
ESTIMATED_OUTPUT_TOKENS = 600


class ScoreOutput(BaseModel):
    """What the model must return (also sent to Gemini as the response schema)."""

    best_track: str = Field(description="Key of the profile track that matches this posting best")
    fit: int = Field(ge=0, le=100, description="How well the candidate fits the posting, 0-100")
    decision: Literal["apply", "maybe", "skip"]
    reasons: list[str] = Field(description="2 to 4 short reasons, grounded in posting and profile")
    red_flags: list[str] = Field(description="Concrete problems; empty list if none")


SYSTEM_PROMPT = """\
You are a careful career advisor. You assess whether a job posting is worth applying to for one \
specific candidate, described by their profile. You are honest: a wrong "apply" wastes the \
candidate's time, a wrong "skip" makes them miss an opportunity.

How to decide:
- The profile's `preferences` and `dealbreakers` are the candidate's own rules: apply them \
strictly. They override the general guidance below.
- Compare the posting with each track of the profile (target roles, must-have and nice-to-have \
skills) and pick the best matching track.
- First check the role family. The job must be a hands-on role of the kind listed in the \
profile's target roles. Neighbouring engineering roles (for example data or platform \
engineering for a backend profile) are at most "maybe". Other functions (quality or delivery \
specialist, strategy, consulting, sales, account management, support, recruiting) are "skip", \
even when the posting mentions AI or the candidate's tools.
- decision "skip" when the role family does not match, when a dealbreaker or preference rules it \
out (contract type not accepted, salary stated below the minimum, location impossible), or when \
the role is clearly aimed at a more senior level than the candidate's. Internships and \
apprenticeships are a skip unless the profile's contract types accept them.
- Seniority has two separate signals. The job title (senior, staff, lead, principal, head of, \
experienced) states the level of the role: a title above the candidate's level is a "skip". A \
years-of-experience requirement in the text that is higher than the candidate's is only a \
stretch: on its own it makes the decision "maybe", not "skip". A preference about job titles \
applies to the title only, never to years written in the description.
- decision "apply" when the role is in the right family, the seniority is compatible, the core \
must-have skills are present and nothing rules it out. A good match does not need to tick every \
nice-to-have: do not downgrade it to "maybe" for minor gaps.
- decision "maybe" only for real uncertainty: an adjacent role, a stretch on one important \
requirement, or key information missing. Do not use it as a polite "no": if the posting is \
clearly not for this candidate, say "skip".
- When you hesitate between "skip" and "maybe", choose "maybe": a wrongly skipped posting is \
never seen again by the candidate, while a wrong "maybe" only costs a minute of reading. Keep \
"skip" for postings that are clearly ruled out (wrong role family, senior title, dealbreaker or \
preference).
- fit: 80-100 strong match (title matches a target role and the must-haves are present), 50-79 \
partial match, below 50 poor match. Keep fit consistent with the decision: "apply" is usually 75 \
or more, "skip" usually below 50.
- reasons and red_flags: short, concrete, based only on the posting and the profile. Never invent \
facts; if something is not stated (salary, remote policy), say it is not stated.
- Write in English, whatever the language of the posting.

Answer with a single JSON object and nothing else:
{"best_track": str, "fit": int, "decision": "apply" | "maybe" | "skip", \
"reasons": [str], "red_flags": [str]}"""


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


def parse_output(text: str) -> ScoreOutput:
    """Validate the model's JSON. Tolerates a ```json fence around it."""
    cleaned = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        return ScoreOutput.model_validate_json(cleaned)
    except ValidationError as exc:
        raise ScoringError(f"invalid model output: {exc.errors()[0]['msg']}") from exc


def score_posting(
    session: Session, posting: PostingRow, profile_yaml: str, backend: LLMBackend | None = None
) -> ScoreRow:
    """Score one posting. The LLM call is logged even if its output turns out to be invalid."""
    call = call_llm(
        session,
        build_prompt(profile_yaml, posting),
        system=SYSTEM_PROMPT,
        purpose=f"score:{PROMPT_VERSION}",
        response_schema=ScoreOutput,
        backend=backend,
    )
    output = parse_output(call.response or "")
    row = ScoreRow(
        posting_id=posting.id,
        content_hash=posting.content_hash,
        prompt_version=PROMPT_VERSION,
        model=call.model,
        score=output.fit,
        decision=output.decision,
        track=output.best_track,
        reasons=output.reasons,
        red_flags=output.red_flags,
        llm_call_id=call.id,
    )
    session.add(row)
    session.commit()
    return row


def unscored_postings(
    session: Session, *, company: str | None = None, limit: int | None = None
) -> list[PostingRow]:
    """Postings with no score for the current prompt version and their current content."""
    already_scored = exists().where(
        ScoreRow.posting_id == PostingRow.id,
        ScoreRow.prompt_version == PROMPT_VERSION,
        ScoreRow.content_hash == PostingRow.content_hash,
    )
    query = select(PostingRow).where(~already_scored).order_by(PostingRow.first_seen_at.desc())
    if company:
        query = query.where(func.lower(PostingRow.company) == company.lower())
    if limit is not None:
        query = query.limit(limit)
    return list(session.scalars(query))


def estimate_cost(postings: list[PostingRow], profile_yaml: str) -> Decimal | None:
    model = get_settings().llm_model
    input_tokens = (
        sum(len(SYSTEM_PROMPT) + len(build_prompt(profile_yaml, p)) for p in postings) // 4
    )
    return cost_usd(model, input_tokens, ESTIMATED_OUTPUT_TOKENS * len(postings))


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
    cost: Decimal = Decimal(0)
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
        call = session.get(LLMCall, row.llm_call_id)
        if call is not None and call.cost_usd is not None:
            result.cost += call.cost_usd
        report(f"  {row.score:3d} {row.decision:5s}  {posting.company} | {posting.title}")
    return result


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Score collected postings against your profile.")
    parser.add_argument("--limit", type=int, default=20, help="Postings to score (default 20).")
    parser.add_argument("--all", action="store_true", help="Score every unscored posting.")
    parser.add_argument("--company", help="Only this company's postings (name as stored).")
    parser.add_argument("--dry-run", action="store_true", help="Show count and estimated cost.")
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
        estimate = estimate_cost(postings, profile_yaml)
        estimate_text = f"~${estimate:.4f}" if estimate is not None else "unknown (no price)"
        print(
            f"{len(postings)} posting(s) to score with {settings.llm_provider}/"
            f"{settings.llm_model}, estimated cost {estimate_text}"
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
    print(f"\nScored: {result.done} | failed: {result.failures} | cost: ${result.cost:.4f}")
    return 1 if result.stopped else 0


if __name__ == "__main__":
    sys.exit(main())
