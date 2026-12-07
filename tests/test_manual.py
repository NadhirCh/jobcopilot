"""Manual fallback: pasted postings and supported job-board URLs (no network, no LLM)."""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import manual
from app.api import get_http_client, get_scorer
from app.db import PostingRow, ScoreRow
from app.ingest import IngestStats, store_postings
from app.main import app
from app.manual import (
    JobRef,
    ManualPostingError,
    add_posting,
    company_for,
    fetch_job,
    parse_job_url,
    pasted_posting,
)
from app.models import Source
from app.profile import profile_for_llm
from app.scoring import score_posting
from app.sources import ashby, greenhouse, lever
from app.user_config import Company
from tests.test_scoring import GOOD_OUTPUT, FakeBackend
from tests.test_sources import ASHBY_JOB, GREENHOUSE_JOB, LEVER_JOB

PASTED = {
    "title": "Backend Engineer",
    "company": "Acme",
    "location": "Paris",
    "description": "Build APIs in Python.\nFastAPI, PostgreSQL.",
}


def board_client(routes: dict[str, Any]) -> httpx.Client:
    """Answers from a {path: JSON} dictionary (exact path match), 404 otherwise."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in routes:
            return httpx.Response(200, json=routes[request.url.path])
        return httpx.Response(404, json={"error": "not found"})

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def no_companies_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests must not read your real config/companies.yaml."""
    monkeypatch.setattr(manual, "load_companies", lambda: [])


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://job-boards.greenhouse.io/acme/jobs/123", JobRef("greenhouse", "acme", "123")),
        ("https://boards.greenhouse.io/acme/jobs/7?gh_src=x", JobRef("greenhouse", "acme", "7")),
        ("https://job-boards.eu.greenhouse.io/acme/jobs/9", JobRef("greenhouse", "acme", "9")),
        (
            "https://boards.greenhouse.io/embed/job_app?for=acme&token=55",
            JobRef("greenhouse", "acme", "55"),
        ),
        ("https://jobs.lever.co/acme/abc-1", JobRef("lever", "acme", "abc-1")),
        ("https://jobs.lever.co/acme/abc-1/apply", JobRef("lever", "acme", "abc-1")),
        ("https://jobs.eu.lever.co/acme/abc-1", JobRef("lever", "acme", "abc-1", eu=True)),
        ("https://jobs.ashbyhq.com/acme/x-9", JobRef("ashby", "acme", "x-9")),
        ("https://jobs.ashbyhq.com/acme/x-9/application", JobRef("ashby", "acme", "x-9")),
    ],
)
def test_parse_job_url(url: str, expected: JobRef) -> None:
    assert parse_job_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/jobs/view/123",
        "https://careers.acme.com/jobs/123",
        "https://job-boards.greenhouse.io/acme",  # a board, not a job
        "https://jobs.lever.co/acme",
        "not a url",
    ],
)
def test_unsupported_urls(url: str) -> None:
    assert parse_job_url(url) is None


def test_company_for() -> None:
    ref = JobRef("lever", "acme", "1")
    companies = [Company(name="Acme Corp", ats="lever", token="ACME")]
    assert company_for(ref, companies) == "Acme Corp"
    assert company_for(ref, companies, typed="Typed") == "Typed"
    assert company_for(ref, []) == "acme"


def test_fetch_greenhouse_job_matches_collection() -> None:
    client = board_client({"/v1/boards/acme/jobs/123": GREENHOUSE_JOB})
    posting = fetch_job(client, JobRef("greenhouse", "acme", "123"), "Acme")
    assert posting == greenhouse.parse(GREENHOUSE_JOB, "acme", "Acme").model_copy(
        update={"fetched_at": posting.fetched_at}
    )


def test_fetch_lever_job_eu() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url.host))
        return httpx.Response(200, json=LEVER_JOB)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    posting = fetch_job(client, JobRef("lever", "acme", "abc-1", eu=True), "Acme")
    assert posting.source is Source.LEVER and posting.source_id == "acme/abc-1"
    assert seen == ["api.eu.lever.co"]


def test_fetch_ashby_job_found_and_missing() -> None:
    client = board_client({"/posting-api/job-board/acme": {"jobs": [ASHBY_JOB]}})
    posting = fetch_job(client, JobRef("ashby", "acme", "x-9"), "Acme")
    assert posting.id == ashby.parse(ASHBY_JOB, "acme", "Acme").id
    with pytest.raises(ManualPostingError, match="not found"):
        fetch_job(client, JobRef("ashby", "acme", "closed"), "Acme")


def test_pasted_posting_needs_title_company_and_text() -> None:
    with pytest.raises(ManualPostingError):
        pasted_posting(title="", company="Acme", description="text")


def test_same_text_pasted_twice_is_one_posting(session: Session) -> None:
    first, created = add_posting(session, pasted_posting(**PASTED))
    # Different spacing and case: still the same posting.
    again = {**PASTED, "description": "Build APIs in  Python.\nFastAPI, PostgreSQL.  "}
    second, created_again = add_posting(session, pasted_posting(**again))
    assert (created, created_again) == (True, False)
    assert first.id == second.id
    assert first.source == "manual"
    assert session.scalar(select(func.count()).select_from(PostingRow)) == 1


def test_url_posting_is_the_same_row_as_the_collected_one(session: Session) -> None:
    collected = lever.parse(LEVER_JOB, "acme", "Acme")
    store_postings(session, [collected], IngestStats())
    client = board_client({"/v0/postings/acme/abc-1": LEVER_JOB})
    row, created = add_posting(session, fetch_job(client, JobRef("lever", "acme", "abc-1"), "Acme"))
    assert not created
    assert row.id == collected.id


# ---------- API ----------


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(json.dumps(GOOD_OUTPUT))


@pytest.fixture
def client(session: Session, backend: FakeBackend) -> Iterator[TestClient]:
    def scorer(s: Session, posting: PostingRow) -> ScoreRow:
        return score_posting(s, posting, profile_for_llm({"tracks": {"backend": {}}}), backend)

    app.dependency_overrides[get_scorer] = lambda: scorer
    app.dependency_overrides[get_http_client] = lambda: board_client(
        {"/v1/boards/acme/jobs/123": GREENHOUSE_JOB}
    )
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_api_pasted_posting_is_created_and_scored(client: TestClient) -> None:
    response = client.post("/api/postings/manual", json=PASTED)
    assert response.status_code == 201
    body = response.json()
    assert body["created"] is True and body["score_error"] is None
    assert body["posting"]["source"] == "manual"
    assert body["posting"]["decision"] == GOOD_OUTPUT["decision"]

    again = client.post("/api/postings/manual", json={**PASTED, "score": False})
    assert again.status_code == 200
    assert again.json()["created"] is False


def test_api_url_posting(client: TestClient, backend: FakeBackend) -> None:
    response = client.post(
        "/api/postings/manual",
        json={"url": "https://job-boards.greenhouse.io/acme/jobs/123", "score": False},
    )
    assert response.status_code == 201
    posting = response.json()["posting"]
    assert (posting["source"], posting["company"], posting["score"]) == ("greenhouse", "acme", None)
    assert backend.prompts == []  # score: false means no LLM call


@pytest.mark.parametrize(
    "body",
    [
        {"url": "https://www.linkedin.com/jobs/view/1"},  # unsupported, no text
        {"company": "Acme", "description": "text"},  # no title
        {},
    ],
)
def test_api_rejects_incomplete_input(client: TestClient, body: dict[str, str]) -> None:
    response = client.post("/api/postings/manual", json=body)
    assert response.status_code == 422


def test_api_closed_posting_is_a_502(client: TestClient) -> None:
    response = client.post(
        "/api/postings/manual", json={"url": "https://job-boards.greenhouse.io/acme/jobs/404"}
    )
    assert response.status_code == 502


def test_api_scoring_failure_keeps_the_posting(
    client: TestClient, backend: FakeBackend, session: Session
) -> None:
    backend.text = "not json"
    response = client.post("/api/postings/manual", json=PASTED)
    assert response.status_code == 201
    assert response.json()["score_error"]
    assert response.json()["posting"]["score"] is None
    assert session.scalar(select(func.count()).select_from(PostingRow)) == 1
