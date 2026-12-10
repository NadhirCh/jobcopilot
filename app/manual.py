"""Add a posting by hand: paste its text, or give the URL of a Greenhouse, Lever or Ashby job page.

This is the fallback for postings found elsewhere (word of mouth, a company's own careers page).
Only those three job boards are fetched, through their public APIs: no other site is scraped.
Manually added postings skip the location and title filters: you chose them on purpose.

Usage:
    uv run python -m app.manual --url https://jobs.lever.co/acme/1234-abcd --score
    uv run python -m app.manual --title "Backend Engineer" --company Acme --file posting.txt
"""

import argparse
import hashlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import safe_console
from app.db import PostingRow, get_engine
from app.ingest import IngestStats, store_postings
from app.llm import default_backend
from app.models import Posting, Source
from app.profile import load_profile, profile_for_llm
from app.scoring import score_posting
from app.sources import ashby, greenhouse, lever
from app.sources.common import make_client, make_posting
from app.user_config import Company, MissingConfigError, load_companies

UNSUPPORTED_URL = (
    "Only Greenhouse, Lever and Ashby job links can be fetched: paste the posting text instead."
)


class ManualPostingError(ValueError):
    pass


@dataclass(frozen=True)
class JobRef:
    """A job on one of the supported job boards."""

    ats: Literal["greenhouse", "lever", "ashby"]
    token: str
    job_id: str
    eu: bool = False


def parse_job_url(url: str) -> JobRef | None:
    """Recognize a Greenhouse, Lever or Ashby job page. Anything else gives None."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    parts = [unquote(p) for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io", "job-boards.eu.greenhouse.io"):
        # Embedded form: boards.greenhouse.io/embed/job_app?for=acme&token=123
        if parts[:1] == ["embed"] and query.get("for") and query.get("token"):
            return JobRef("greenhouse", query["for"][0], query["token"][0])
        if len(parts) >= 3 and parts[1] == "jobs" and parts[2].isdigit():
            return JobRef("greenhouse", parts[0], parts[2])
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and len(parts) >= 2:
        return JobRef("lever", parts[0], parts[1], eu=host == "jobs.eu.lever.co")
    if host == "jobs.ashbyhq.com" and len(parts) >= 2:
        return JobRef("ashby", parts[0], parts[1])
    return None


def company_for(ref: JobRef, companies: list[Company], typed: str | None = None) -> str:
    """The name you typed, else the name from companies.yaml, else the board token."""
    if typed and typed.strip():
        return typed.strip()
    for company in companies:
        if company.ats == ref.ats and company.token.lower() == ref.token.lower():
            return company.name
    return ref.token


def fetch_job(client: httpx.Client, ref: JobRef, company: str) -> Posting:
    """Fetch one job with the same parsers as the collection, so ids match: no duplicates."""
    if ref.ats == "greenhouse":
        response = client.get(
            f"{greenhouse.URL.format(token=ref.token)}/{ref.job_id}", params={"content": "true"}
        )
        response.raise_for_status()
        return greenhouse.parse(response.json(), ref.token, company)
    if ref.ats == "lever":
        base = lever.URL.format(token=ref.token)
        if ref.eu:
            base = base.replace("api.lever.co", "api.eu.lever.co")
        response = client.get(f"{base}/{ref.job_id}", params={"mode": "json"})
        response.raise_for_status()
        return lever.parse(response.json(), ref.token, company)
    # Ashby has no public endpoint for a single job: read the board and pick it.
    for posting in ashby.fetch(client, ref.token, company):
        if posting.source_id == f"{ref.token}/{ref.job_id}":
            return posting
    raise ManualPostingError("Posting not found on that Ashby board (it may be closed).")


def pasted_posting(
    *, title: str, company: str, description: str, url: str | None = None, location: str = ""
) -> Posting:
    """A posting from pasted text. The same text pasted twice gives the same id."""
    if not (title.strip() and company.strip() and description.strip()):
        raise ManualPostingError("A pasted posting needs a title, a company and its text.")
    fingerprint = "\n".join(
        re.sub(r"\s+", " ", part).strip().lower() for part in (company, title, description)
    )
    return make_posting(
        source=Source.MANUAL,
        source_id=hashlib.sha256(fingerprint.encode()).hexdigest()[:16],
        title=title,
        company=company,
        description=description.strip(),
        url=url or None,
        location=location,
    )


def add_posting(session: Session, posting: Posting) -> tuple[PostingRow, bool]:
    """Save the posting (insert, or update if it changed). Returns the row and whether it is new."""
    stats = IngestStats()
    store_postings(session, [posting], stats)
    row = session.scalars(
        select(PostingRow).where(
            PostingRow.source == posting.source, PostingRow.source_id == posting.source_id
        )
    ).one()
    return row, stats.new == 1


def build_posting(
    client: httpx.Client,
    *,
    url: str | None,
    title: str | None,
    company: str | None,
    location: str | None,
    description: str | None,
) -> Posting:
    """Pasted text wins; otherwise the URL must be a supported job board."""
    if description and description.strip():
        return pasted_posting(
            title=title or "",
            company=company or "",
            description=description,
            url=url,
            location=location or "",
        )
    if not url:
        raise ManualPostingError("Give the posting text, or a Greenhouse, Lever or Ashby URL.")
    ref = parse_job_url(url)
    if ref is None:
        raise ManualPostingError(UNSUPPORTED_URL)
    try:
        companies = load_companies()
    except MissingConfigError:
        companies = []
    return fetch_job(client, ref, company_for(ref, companies, company))


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Add a posting by hand.")
    parser.add_argument("--url", help="Greenhouse, Lever or Ashby job URL (or the original link).")
    parser.add_argument("--title")
    parser.add_argument("--company")
    parser.add_argument("--location", default="")
    parser.add_argument("--file", type=Path, help="Text file with the pasted posting.")
    parser.add_argument("--score", action="store_true", help="Score it right away (one LLM call).")
    args = parser.parse_args()

    description = args.file.read_text(encoding="utf-8") if args.file else None
    try:
        with make_client() as client:
            posting = build_posting(
                client,
                url=args.url,
                title=args.title,
                company=args.company,
                location=args.location,
                description=description,
            )
    except ManualPostingError as exc:
        print(exc)
        return 1
    except httpx.HTTPError as exc:
        print(f"Could not fetch the posting: {exc}")
        return 1

    with sessionmaker(get_engine())() as session:
        row, created = add_posting(session, posting)
        label = "Added" if created else "Already known"
        print(f"{label}: {row.company} | {row.title}  (id {row.id})")
        if args.score:
            try:
                profile_yaml = profile_for_llm(load_profile())
                score = score_posting(session, row, profile_yaml, default_backend())
            except Exception as exc:
                session.rollback()
                print(f"Saved, but scoring failed: {exc}")
                return 1
            print(f"Score: {score.score} {score.decision} ({score.track})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
