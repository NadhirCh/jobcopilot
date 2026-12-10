"""Scoring: prompt building, output validation, storage, and which postings still need a score."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import scoring
from app.db import LLMCall, PostingRow, ScoreRow
from app.ingest import IngestStats, store_postings
from app.llm import LLMResponse
from app.models import Source
from app.profile import load_profile, profile_for_llm
from app.sources.common import make_posting

EXAMPLE_PROFILE = Path(__file__).resolve().parent.parent / "config" / "profile.example.yaml"
# Facts of a posting that fits: with no rule firing, the decision is "apply" and the fit 100.
GOOD_OUTPUT = {
    "best_track": "backend",
    "role_match": "exact",
    "title_level": "unspecified",
    "years_required": 0,
    "contract": "permanent",
    "location_ok": "yes",
    "salary_max_eur": 0,
    "missing_languages": [],
    "missing_must_haves": [],
    "summary": ["Python and FastAPI APIs"],
}


class FakeBackend:
    def __init__(self, text: str) -> None:
        self.text = text
        self.prompts: list[str] = []

    def generate(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None,
        max_tokens: int,
        response_schema: type[BaseModel] | None,
    ) -> LLMResponse:
        self.prompts.append(prompt)
        return LLMResponse(self.text, "gemini-3.5-flash-lite", "STOP", 2000, 300)


def add_posting(
    session: Session, source_id: str = "acme/1", description: str = "Python"
) -> PostingRow:
    posting = make_posting(
        source=Source.LEVER,
        source_id=source_id,
        title="Backend Engineer",
        company="Acme",
        location="Paris",
        description=description,
    )
    store_postings(session, [posting], IngestStats())
    return session.scalars(select(PostingRow).where(PostingRow.source_id == source_id)).one()


def test_profile_for_llm_removes_contact_details() -> None:
    profile = {
        "identity": {"name": "Jane Doe", "email": "j@x.com", "phone": "1", "location": "Paris"},
        "tracks": {"backend": {"headline": "Backend"}},
    }
    shared = yaml.safe_load(profile_for_llm(profile))
    assert shared["identity"] == {"location": "Paris"}
    assert shared["tracks"] == profile["tracks"]


def test_example_profile_loads() -> None:
    assert load_profile(EXAMPLE_PROFILE)["tracks"]


def test_build_prompt_truncates_long_descriptions(session: Session) -> None:
    posting = add_posting(session, description="x" * (scoring.MAX_DESCRIPTION_CHARS + 500))
    prompt = scoring.build_prompt("tracks: {}\n", posting)
    assert "[... truncated]" in prompt
    assert "Title: Backend Engineer" in prompt


@pytest.mark.parametrize(
    "text",
    [json.dumps(GOOD_OUTPUT), "```json\n" + json.dumps(GOOD_OUTPUT) + "\n```"],
)
def test_parse_output_accepts_json(text: str) -> None:
    assert scoring.parse_output(text).best_track == "backend"


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        json.dumps({**GOOD_OUTPUT, "years_required": -1}),
        json.dumps({**GOOD_OUTPUT, "role_match": "yes"}),
    ],
)
def test_parse_output_rejects_invalid(text: str) -> None:
    with pytest.raises(scoring.ScoringError):
        scoring.parse_output(text)


def test_score_posting_stores_score_and_links_the_call(session: Session) -> None:
    posting = add_posting(session)
    row = scoring.score_posting(
        session, posting, "tracks: {}\n", FakeBackend(json.dumps(GOOD_OUTPUT))
    )

    stored = session.scalars(select(ScoreRow)).one()
    assert (stored.score, stored.decision, stored.track) == (100, "apply", "backend")
    assert stored.facts is not None and stored.facts["rules"] == []
    assert stored.prompt_version == scoring.PROMPT_VERSION
    assert stored.content_hash == posting.content_hash
    call = session.get(LLMCall, row.llm_call_id)
    assert call is not None and call.purpose == f"score:{scoring.PROMPT_VERSION}"


def test_invalid_output_is_logged_but_not_stored(session: Session) -> None:
    posting = add_posting(session)
    with pytest.raises(scoring.ScoringError):
        scoring.score_posting(session, posting, "tracks: {}\n", FakeBackend("oops"))
    assert session.scalars(select(ScoreRow)).first() is None
    assert session.scalars(select(LLMCall)).one().response == "oops"


def test_unscored_postings_tracks_content_changes(session: Session) -> None:
    first = add_posting(session, "acme/1")
    add_posting(session, "acme/2")
    scoring.score_posting(session, first, "tracks: {}\n", FakeBackend(json.dumps(GOOD_OUTPUT)))
    assert [p.source_id for p in scoring.unscored_postings(session)] == ["acme/2"]

    # The first posting is edited: it needs a new score.
    add_posting(session, "acme/1", description="Python, now with Kubernetes")
    assert {p.source_id for p in scoring.unscored_postings(session)} == {"acme/1", "acme/2"}
    assert len(scoring.unscored_postings(session, limit=1)) == 1


# ---------- Scoring runs ----------


class QuotaError(Exception):
    code = 429


class FailingBackend(FakeBackend):
    """Raises the given errors, one per call, then answers normally."""

    def __init__(self, errors: list[Exception]) -> None:
        super().__init__(json.dumps(GOOD_OUTPUT))
        self.errors = errors

    def generate(self, **kwargs: Any) -> LLMResponse:
        if self.errors:
            self.prompts.append(kwargs["prompt"])
            raise self.errors.pop(0)
        return super().generate(**kwargs)


def postings_for_run(session: Session, count: int) -> list[PostingRow]:
    return [add_posting(session, f"acme/{n}") for n in range(count)]


def test_score_many_waits_between_calls(session: Session) -> None:
    waits: list[float] = []
    result = scoring.score_many(
        session,
        postings_for_run(session, 3),
        "tracks: {}\n",
        FakeBackend(json.dumps(GOOD_OUTPUT)),
        delay=2.5,
        sleep=waits.append,
        report=lambda _: None,
    )
    assert (result.done, result.failures, result.stopped) == (3, 0, None)
    assert waits == [2.5, 2.5]  # not before the first call


def test_score_many_stops_at_once_on_quota(session: Session) -> None:
    backend = FailingBackend([QuotaError("429 RESOURCE_EXHAUSTED")])
    result = scoring.score_many(
        session, postings_for_run(session, 3), "tracks: {}\n", backend, report=lambda _: None
    )
    assert (result.done, result.failures) == (0, 1)
    assert result.stopped is not None and "Quota" in result.stopped
    assert len(backend.prompts) == 1  # no more paid calls after the quota error
    assert session.scalars(select(LLMCall)).one().error  # the failure is still logged


def test_score_many_skips_one_failure_and_stops_after_three(session: Session) -> None:
    one_failure = FailingBackend([ValueError("boom")])
    result = scoring.score_many(
        session, postings_for_run(session, 3), "tracks: {}\n", one_failure, report=lambda _: None
    )
    assert (result.done, result.failures, result.stopped) == (2, 1, None)

    errors: list[Exception] = [ValueError("boom") for _ in range(5)]
    three_in_a_row = FailingBackend(errors)
    result = scoring.score_many(
        session,
        postings_for_run(session, 6)[3:],
        "tracks: {}\n",
        three_in_a_row,
        report=lambda _: None,
    )
    assert (result.done, result.failures) == (0, 3)
    assert result.stopped is not None and "3 failures" in result.stopped


@pytest.mark.parametrize(
    ("exc", "expected"),
    [(QuotaError(), True), (ValueError("429 RESOURCE_EXHAUSTED"), True), (ValueError("x"), False)],
)
def test_is_quota_error(exc: Exception, expected: bool) -> None:
    assert scoring.is_quota_error(exc) is expected
