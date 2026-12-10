"""The daily list: collect new postings, score them, and show the best ones of the day.

Usage:
    uv run python -m app.daily                     # collect, score the new postings, top 10
    uv run python -m app.daily --top 5             # a shorter list
    uv run python -m app.daily --since 2026-12-01  # postings first seen since that day
    uv run python -m app.daily --no-ingest         # skip collection (score and list only)

"New" means first seen in the last 24 hours by default, so one run each morning covers everything
collected since the previous morning. Scoring takes the newest unscored postings first, at most
SCORE_LIMIT_PER_RUN (50) per run, so the older backlog is also scored a little at each run.
The list is printed and saved to data/daily/<date>.md (git-ignored), so past days can be read
again. The worker (app/worker.py) runs the same steps on a schedule.
"""

import argparse
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app import ingest
from app.config import PROJECT_ROOT, get_settings, safe_console
from app.db import PostingRow, RunRow, ScoreRow, get_engine
from app.llm import LLMBackend
from app.scoring import latest_scores, score_pending, unscored_postings
from app.sources.common import make_client
from app.user_config import MissingConfigError, load_companies, load_search

DAILY_DIR = PROJECT_ROOT / "data" / "daily"
REVIEW_URL = "http://localhost:8000/"


@dataclass
class DailyEntry:
    posting: PostingRow
    score: ScoreRow


def start_of(day: date) -> datetime:
    """Local midnight of `day`, as a UTC time."""
    return datetime.combine(day, time.min).astimezone().astimezone(UTC)


def new_postings_count(session: Session, since: datetime) -> int:
    return len(
        session.scalars(select(PostingRow.id).where(PostingRow.first_seen_at >= since)).all()
    )


def daily_top(session: Session, since: datetime, top: int) -> list[DailyEntry]:
    """The best `apply` and `maybe` postings first seen since `since`, best score first.

    Postings you already rejected are left out.
    """
    scored = latest_scores().subquery()
    rows = session.execute(
        select(PostingRow, scored.c.id)
        .join(scored, scored.c.posting_id == PostingRow.id)
        .where(
            PostingRow.first_seen_at >= since,
            scored.c.decision.in_(["apply", "maybe"]),
            PostingRow.status != "rejected",
        )
        .order_by(scored.c.score.desc(), PostingRow.first_seen_at.desc(), PostingRow.id)
        .limit(top)
    ).all()
    entries = []
    for posting, score_id in rows:
        score = session.get(ScoreRow, score_id)
        if score is not None:
            entries.append(DailyEntry(posting, score))
    return entries


def render(
    entries: list[DailyEntry], *, day: date, since: datetime, new_count: int, unscored: int = 0
) -> str:
    """The daily list as Markdown (also readable as plain text in a terminal)."""
    since_text = since.astimezone().strftime("%Y-%m-%d %H:%M")
    lines = [
        f"# JobCopilot: {day.isoformat()}",
        "",
        f"{new_count} new posting(s) since {since_text}"
        + (f", {unscored} not scored yet" if unscored else "")
        + ". "
        + (
            f"Top {len(entries)} worth a look:"
            if entries
            else "None scored `apply` or `maybe` yet."
            if unscored
            else "None scored `apply` or `maybe`: nothing to read today."
        ),
    ]
    for rank, entry in enumerate(entries, start=1):
        p, s = entry.posting, entry.score
        lines += [
            "",
            f"## {rank}. {s.score} · {s.decision} · {p.title}",
            "",
            f"{p.company} · {p.location or 'location not stated'}"
            + (f" · status: {p.status}" if p.status != "new" else ""),
            "",
        ]
        lines += [f"- {reason}" for reason in s.reasons[:3]]
        if s.red_flags:
            lines.append(f"- Red flags: {'; '.join(s.red_flags)}")
        lines.append("")
        lines.append(
            f"Review: {REVIEW_URL}?posting={p.id}" + (f" · Posting: {p.url}" if p.url else "")
        )
    return "\n".join(lines) + "\n"


def save(text: str, day: date, directory: Path = DAILY_DIR) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{day.isoformat()}.md"
    path.write_text(text, encoding="utf-8")
    return path


def collect(session: Session, report: Callable[[str], None] = print) -> ingest.IngestStats | None:
    try:
        companies, search = load_companies(), load_search()
    except MissingConfigError as exc:
        report(f"Collection skipped, configuration missing: {exc}")
        return None
    report("Collecting postings...")
    with make_client() as client:
        stats = ingest.run(session, client, companies=companies, search=search)
    report(f"  new: {stats.new} | updated: {stats.updated} | unchanged: {stats.unchanged}")
    for error in stats.errors:
        report(f"  ERROR {error}")
    return stats


def run_once(
    session: Session,
    *,
    collect_postings: bool = True,
    score: bool = True,
    limit: int | None = None,
    delay: float | None = None,
    collector: Callable[[Session], ingest.IngestStats | None] = collect,
    backend: LLMBackend | None = None,
    profile_yaml: str | None = None,
    report: Callable[[str], None] = print,
) -> RunRow:
    """Collect, then score what is pending (newest first, at most `limit`). Logged in `runs`."""
    settings = get_settings()
    run = RunRow(started_at=datetime.now(UTC))
    session.add(run)
    session.commit()
    problems: list[str] = []
    if collect_postings:
        stats = collector(session)
        if stats is None:
            problems.append("Collection skipped: configuration missing.")
        else:
            run.new, run.updated = stats.new, stats.updated
            problems += stats.errors
    if score:
        pending = score_pending(
            session,
            limit=settings.score_limit_per_run if limit is None else limit,
            delay=settings.score_delay if delay is None else delay,
            backend=backend,
            profile_yaml=profile_yaml,
            report=report,
        )
        run.scored, run.failures, run.unscored_left = (
            pending.run.done,
            pending.run.failures,
            pending.left,
        )
        if pending.problem:
            problems.append(pending.problem)
        if pending.left:
            report(f"{pending.left} posting(s) still unscored: the next run continues.")
    else:
        run.unscored_left = len(unscored_postings(session))
    run.problem = " | ".join(problems) or None
    run.finished_at = datetime.now(UTC)
    session.commit()
    return run


def daily_list(session: Session, since: datetime, top: int, day: date) -> str:
    entries = daily_top(session, since, top)
    new_count = new_postings_count(session, since)
    unscored = len(unscored_postings(session, since=since))
    return render(entries, day=day, since=since, new_count=new_count, unscored=unscored)


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Collect, score and list the day's best postings.")
    parser.add_argument("--top", type=int, default=10, help="Postings in the list (default 10).")
    parser.add_argument(
        "--since",
        type=date.fromisoformat,
        help="Postings first seen since this day (YYYY-MM-DD). Default: the last 24 hours.",
    )
    parser.add_argument("--no-ingest", action="store_true", help="Do not collect new postings.")
    parser.add_argument("--no-score", action="store_true", help="Do not score (no LLM call).")
    parser.add_argument(
        "--limit", type=int, help="Most postings to score (default: SCORE_LIMIT_PER_RUN, 50)."
    )
    parser.add_argument("--delay", type=float, help="Seconds to wait between LLM calls.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    today = date.today()
    since = start_of(args.since) if args.since else datetime.now(UTC) - timedelta(hours=24)

    with sessionmaker(get_engine())() as session:
        try:
            run_once(
                session,
                collect_postings=not args.no_ingest,
                score=not args.no_score,
                limit=args.limit,
                delay=args.delay,
            )
            text = daily_list(session, since, args.top, today)
        except OperationalError:
            print("Cannot reach the database: start it with `docker compose up -d db`.")
            return 1

    path = save(text, today)
    print("\n" + text)
    print(f"Saved to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
