"""Collect job postings and store them in the `postings` table.

Reads config/companies.yaml (which job boards) and config/search.yaml (which locations and titles).

Usage:
    uv run python -m app.ingest                      # every source
    uv run python -m app.ingest --source lever       # one source
    uv run python -m app.ingest --company stripe     # one company (its ATS token)
    uv run python -m app.ingest --dry-run            # collect without writing to the database
    uv run python -m app.ingest --no-score           # collect only, no LLM call

New and updated postings are scored right after collection (newest first, at most
SCORE_LIMIT_PER_RUN per run; the rest waits for the next run).
"""

import argparse
import logging
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings, safe_console
from app.db import PostingRow, get_engine
from app.models import Posting, Source
from app.scoring import score_pending
from app.sources import ATS_FETCHERS, france_travail
from app.sources.common import make_client
from app.user_config import (
    Company,
    MissingConfigError,
    SearchConfig,
    load_companies,
    load_search,
)

log = logging.getLogger("jobcopilot.ingest")


@dataclass
class IngestStats:
    fetched: int = 0
    kept: int = 0
    new: int = 0
    updated: int = 0
    unchanged: int = 0
    errors: list[str] = field(default_factory=list)


def store_postings(session: Session, postings: Iterable[Posting], stats: IngestStats) -> None:
    """Insert new postings, update the ones whose content changed."""
    for posting in postings:
        row = session.scalars(
            select(PostingRow).where(
                PostingRow.source == posting.source, PostingRow.source_id == posting.source_id
            )
        ).one_or_none()
        if row is None:
            session.add(
                PostingRow(
                    **posting.model_dump(exclude={"url"}),
                    url=str(posting.url) if posting.url else None,
                    first_seen_at=posting.fetched_at,
                )
            )
            stats.new += 1
            continue
        row.fetched_at = posting.fetched_at
        if row.content_hash == posting.content_hash:
            stats.unchanged += 1
            continue
        for name in ("title", "company", "location", "remote", "description", "content_hash"):
            setattr(row, name, getattr(posting, name))
        row.url = str(posting.url) if posting.url else None
        row.published_at = posting.published_at
        stats.updated += 1
    session.commit()


def collect_boards(
    client: httpx.Client, companies: list[Company], search: SearchConfig, stats: IngestStats
) -> list[Posting]:
    kept: list[Posting] = []
    for company in companies:
        try:
            postings = ATS_FETCHERS[company.ats](client, company.token, company.name)
        except httpx.HTTPError as exc:
            stats.errors.append(f"{company.name} ({company.ats}/{company.token}): {exc}")
            continue
        relevant = [p for p in postings if search.keeps(p)]
        stats.fetched += len(postings)
        log.info("%-25s %4d postings, %4d kept", company.name, len(postings), len(relevant))
        kept.extend(relevant)
    return kept


def collect_france_travail(
    client: httpx.Client, search: SearchConfig, stats: IngestStats
) -> list[Posting]:
    settings = search.france_travail
    try:
        postings = france_travail.fetch(client, settings.keywords, settings.region)
    except (httpx.HTTPError, france_travail.FranceTravailError) as exc:
        stats.errors.append(f"France Travail: {exc}")
        return []
    relevant = [p for p in postings if search.keeps(p)]
    stats.fetched += len(postings)
    log.info("%-25s %4d postings, %4d kept", "France Travail", len(postings), len(relevant))
    return relevant


def run(
    session: Session,
    client: httpx.Client,
    *,
    companies: list[Company],
    search: SearchConfig,
    sources: set[Source] | None = None,
    company_token: str | None = None,
    dry_run: bool = False,
) -> IngestStats:
    stats = IngestStats()
    selected = [
        c
        for c in companies
        if (sources is None or Source(c.ats) in sources)
        and (company_token is None or c.token == company_token)
    ]
    postings = collect_boards(client, selected, search, stats)
    wants_france_travail = sources is None or Source.FRANCE_TRAVAIL in sources
    if search.france_travail.enabled and company_token is None and wants_france_travail:
        postings += collect_france_travail(client, search, stats)
    stats.kept = len(postings)
    if not dry_run:
        store_postings(session, postings, stats)
    return stats


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Collect job postings.")
    parser.add_argument(
        "--source",
        action="append",
        choices=[s.value for s in Source if s is not Source.MANUAL],
        help="Source to collect (repeatable). Default: all.",
    )
    parser.add_argument("--company", help="ATS token of a single company (e.g. stripe).")
    parser.add_argument("--dry-run", action="store_true", help="Do not write to the database.")
    parser.add_argument("--no-score", action="store_true", help="Do not score after collecting.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    try:
        companies, search = load_companies(), load_search()
    except MissingConfigError as exc:
        print(f"Configuration missing: {exc}")
        return 1

    sources = {Source(s) for s in args.source} if args.source else None
    with make_client() as client, sessionmaker(get_engine())() as session:
        stats = run(
            session,
            client,
            companies=companies,
            search=search,
            sources=sources,
            company_token=args.company,
            dry_run=args.dry_run,
        )
        print(
            f"\nFetched: {stats.fetched} | kept: {stats.kept} | new: {stats.new} | "
            f"updated: {stats.updated} | unchanged: {stats.unchanged}"
        )
        for error in stats.errors:
            print(f"ERROR {error}")
        if args.dry_run or args.no_score:
            return 0
        settings = get_settings()
        pending = score_pending(
            session, limit=settings.score_limit_per_run, delay=settings.score_delay
        )
        if pending.left:
            print(f"{pending.left} posting(s) still unscored: the next collection continues.")
    return 1 if pending.problem else 0


if __name__ == "__main__":
    sys.exit(main())
