"""Automatic collection: each run collects, scores what is pending and is logged in `runs`."""

import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import worker
from app.daily import run_once
from app.db import RunRow
from app.ingest import IngestStats
from app.scoring import unscored_postings
from tests.test_api import NOW, add_posting
from tests.test_scoring import GOOD_OUTPUT, FailingBackend, FakeBackend, QuotaError

PROFILE = "tracks: {}\n"


def collector(new: int = 2, errors: list[str] | None = None):  # type: ignore[no-untyped-def]
    def collect(session: Session) -> IngestStats:
        for i in range(new):
            add_posting(session, f"p{i}", f"Posting {i}")
        return IngestStats(new=new, updated=1, errors=errors or [])

    return collect


def test_a_run_collects_scores_and_is_logged(session: Session) -> None:
    backend = FakeBackend(json.dumps(GOOD_OUTPUT))
    run = run_once(
        session, collector=collector(2), backend=backend, profile_yaml=PROFILE, report=print
    )
    assert (run.new, run.updated, run.scored, run.unscored_left, run.problem) == (2, 1, 2, 0, None)
    assert run.finished_at is not None
    assert unscored_postings(session) == []
    assert session.scalars(select(RunRow)).one().id == run.id


def test_the_limit_leaves_the_rest_for_the_next_run(session: Session) -> None:
    backend = FakeBackend(json.dumps(GOOD_OUTPUT))
    run = run_once(session, collector=collector(3), limit=1, backend=backend, profile_yaml=PROFILE)
    assert (run.scored, run.unscored_left) == (1, 2)
    again = run_once(
        session, collector=collector(0), limit=5, backend=backend, profile_yaml=PROFILE
    )
    assert (again.scored, again.unscored_left) == (2, 0)


def test_problems_are_recorded(session: Session) -> None:
    run = run_once(
        session,
        collector=collector(2, errors=["France Travail: token refused"]),
        backend=FailingBackend([QuotaError("quota")]),
        profile_yaml=PROFILE,
    )
    assert run.problem is not None
    assert "France Travail" in run.problem and "Quota" in run.problem
    assert (run.scored, run.failures, run.unscored_left) == (0, 1, 2)


def test_when_the_next_run_is_due() -> None:
    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    assert worker.seconds_until_next(None, now, 6) == 0
    assert worker.seconds_until_next(now - timedelta(hours=7), now, 6) == 0
    assert worker.seconds_until_next(now - timedelta(hours=5), now, 6) == 3600


def test_last_run_start_ignores_unfinished_runs(session: Session) -> None:
    assert worker.last_run_start(session) is None
    session.add(RunRow(started_at=NOW, finished_at=NOW + timedelta(minutes=2)))
    session.add(RunRow(started_at=NOW + timedelta(hours=1)))  # crashed: never finished
    session.commit()
    assert worker.last_run_start(session) == NOW


def test_stats_show_the_last_run(session: Session) -> None:
    from app.main import app

    with TestClient(app) as client:
        assert client.get("/api/stats").json()["last_run"] is None
        session.add(RunRow(started_at=NOW, finished_at=NOW, new=4, scored=3, unscored_left=1))
        session.commit()
        last = client.get("/api/stats").json()["last_run"]
    assert (last["new"], last["scored"], last["unscored_left"], last["problem"]) == (4, 3, 1, None)
