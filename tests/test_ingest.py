"""Storing postings: insert, deduplicate, update; running a collection end to end."""

from pathlib import Path

import httpx
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app import ingest
from app.db import Base, PostingRow
from app.models import Posting, Source
from app.sources.common import make_posting
from app.user_config import Company, LocationFilter, SearchConfig

ROOT = Path(__file__).resolve().parent.parent


def posting(source_id: str, description: str = "desc") -> Posting:
    return make_posting(
        source=Source.LEVER,
        source_id=source_id,
        title="AI Engineer",
        company="Acme",
        location="Paris",
        description=description,
        url="https://jobs.lever.co/acme/1",
    )


def test_store_postings_dedup_and_update(session: Session) -> None:
    stats = ingest.IngestStats()
    ingest.store_postings(session, [posting("a/1"), posting("a/2")], stats)
    assert (stats.new, stats.updated, stats.unchanged) == (2, 0, 0)

    stats = ingest.IngestStats()
    ingest.store_postings(session, [posting("a/1"), posting("a/2", "new version")], stats)
    assert (stats.new, stats.updated, stats.unchanged) == (0, 1, 1)

    assert session.scalar(select(func.count()).select_from(PostingRow)) == 2
    row = session.scalars(select(PostingRow).where(PostingRow.source_id == "a/2")).one()
    assert row.description == "new version"
    assert row.url == "https://jobs.lever.co/acme/1"


def test_run_filters_and_reports_errors(session: Session) -> None:
    companies = [
        Company(name="Acme", ats="lever", token="acme"),
        Company(name="Broken", ats="lever", token="broken"),
    ]
    search = SearchConfig(locations=LocationFilter(include=["Paris"]))
    jobs = [
        {"id": "1", "text": "Paris job", "categories": {"location": "Paris"}},
        {"id": "2", "text": "NYC job", "categories": {"location": "New York"}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/acme"):
            return httpx.Response(200, json=jobs)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    stats = ingest.run(session, client, companies=companies, search=search)

    # France Travail is disabled by default, so only the two Lever boards are read.
    assert (stats.fetched, stats.kept, stats.new) == (2, 1, 1)
    assert len(stats.errors) == 1 and "Broken" in stats.errors[0]


def test_migrations_match_models(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'migrations.db'}"
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")

    engine = create_engine(url)
    with engine.connect() as connection:
        diff = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    engine.dispose()
    assert diff == [], f"Missing migration: {diff}"
