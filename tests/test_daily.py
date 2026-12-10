"""The daily list: the day's new postings, best first, saved as Markdown."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlalchemy.orm import Session

from app import daily
from app.db import PostingRow
from app.scoring import score_many, unscored_postings
from tests.test_api import NOW, add_posting, add_score
from tests.test_scoring import GOOD_OUTPUT, FakeBackend

YESTERDAY = NOW - timedelta(days=1)
LAST_WEEK = NOW - timedelta(days=7)


def posting(session: Session, pid: str, title: str, seen: datetime) -> PostingRow:
    row = add_posting(session, pid, title)
    row.first_seen_at = seen
    session.commit()
    return row


def test_daily_top_keeps_new_good_postings_best_first(session: Session) -> None:
    add_score(session, posting(session, "old", "Old but great", LAST_WEEK), 95, "apply")
    add_score(session, posting(session, "maybe", "New maybe", NOW), 70, "maybe")
    add_score(session, posting(session, "best", "New apply", NOW), 88, "apply")
    add_score(session, posting(session, "skip", "New skip", NOW), 20, "skip")
    rejected = posting(session, "rejected", "Already rejected", NOW)
    rejected.status = "rejected"
    add_score(session, rejected, 90, "apply")
    posting(session, "unscored", "Not scored yet", NOW)

    entries = daily.daily_top(session, YESTERDAY, top=10)
    assert [e.posting.id for e in entries] == ["best", "maybe"]
    assert daily.daily_top(session, YESTERDAY, top=1)[0].posting.id == "best"
    assert daily.new_postings_count(session, YESTERDAY) == 5


def test_daily_top_uses_the_latest_score(session: Session) -> None:
    row = posting(session, "p1", "Rescored", NOW)
    add_score(session, row, 90, "apply", "v3", at=NOW - timedelta(hours=2))
    add_score(session, row, 30, "skip", "v4", at=NOW)
    assert daily.daily_top(session, YESTERDAY, top=10) == []


def test_only_new_postings_are_scored(session: Session) -> None:
    posting(session, "old", "Old backlog posting", LAST_WEEK)
    posting(session, "new", "New posting", NOW)
    new = unscored_postings(session, since=YESTERDAY)
    assert [p.id for p in new] == ["new"]
    backend = FakeBackend(json.dumps(GOOD_OUTPUT))
    assert score_many(session, new, "tracks: {}\n", backend, report=lambda _: None).done == 1
    assert len(backend.prompts) == 1


def test_render_and_save(session: Session, tmp_path: Path) -> None:
    add_score(session, posting(session, "p1", "Backend Engineer", NOW), 88, "apply")
    entries = daily.daily_top(session, YESTERDAY, top=10)
    text = daily.render(entries, day=date(2026, 12, 1), since=YESTERDAY, new_count=1)

    assert text.startswith("# JobCopilot: 2026-12-01")
    assert "## 1. 88 · apply · Backend Engineer" in text
    assert "?posting=p1" in text
    path = daily.save(text, date(2026, 12, 1), tmp_path)
    assert path.name == "2026-12-01.md"
    assert path.read_text(encoding="utf-8") == text

    empty = daily.render([], day=date(2026, 12, 1), since=YESTERDAY, new_count=0)
    assert "nothing to read today" in empty
    waiting = daily.render([], day=date(2026, 12, 1), since=YESTERDAY, new_count=3, unscored=3)
    assert "3 not scored yet" in waiting and "nothing to read" not in waiting


def test_start_of_a_day_is_local_midnight_in_utc() -> None:
    start = daily.start_of(date(2026, 12, 1))
    assert start.tzinfo == UTC
    assert start.astimezone().replace(tzinfo=None) == datetime(2026, 12, 1)
