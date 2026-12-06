"""Parsing of ATS and France Travail responses, on fake responses (no network)."""

import html
from typing import Any

import httpx
import pytest

from app.models import Source
from app.sources import ashby, france_travail, greenhouse, lever
from app.sources.common import html_to_text, make_posting

GREENHOUSE_JOB = {
    "id": 123,
    "title": "Backend Engineer",
    "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/123",
    "location": {"name": "Paris, France"},
    # Greenhouse sends escaped HTML.
    "content": html.escape("<p>Build <strong>APIs</strong></p><ul><li>Python</li></ul>"),
    "first_published": "2026-11-20T10:00:00-05:00",
}
LEVER_JOB = {
    "id": "abc-1",
    "text": "AI Engineer",
    "hostedUrl": "https://jobs.lever.co/acme/abc-1",
    "categories": {"location": "Paris", "allLocations": ["Paris"], "commitment": "CDI"},
    "workplaceType": "hybrid",
    "createdAt": 1764000000000,
    "descriptionPlain": "We build LLM agents.",
    "lists": [{"text": "Requirements", "content": "<li>Python</li><li>RAG</li>"}],
    "additionalPlain": "Salary: 45-55k",
}
ASHBY_JOB = {
    "id": "x-9",
    "title": "Fullstack Engineer",
    "jobUrl": "https://jobs.ashbyhq.com/acme/x-9",
    "location": "Remote - Europe",
    "secondaryLocations": [{"location": "Paris"}],
    "isRemote": True,
    "isListed": True,
    "employmentType": "FullTime",
    "workplaceType": "Remote",
    "compensation": {"compensationTierSummary": "€50K - €65K"},
    "descriptionPlain": "TypeScript and Python.",
    "publishedAt": "2026-11-30T08:00:00.000+00:00",
}
FT_OFFER = {
    "id": "201ABCD",
    "intitule": "Développeur Python H/F",
    "description": "Développement d'API FastAPI.",
    "dateCreation": "2026-12-01T09:00:00.000Z",
    "lieuTravail": {"libelle": "75 - PARIS 09"},
    "entreprise": {"nom": "ACME"},
    "typeContrat": "CDI",
    "salaire": {"libelle": "Annuel de 42000 Euros à 48000 Euros"},
    "experienceLibelle": "2 An(s)",
}


def mock_client(routes: dict[str, Any]) -> httpx.Client:
    """HTTP client answering from a {path suffix: JSON} dictionary."""

    def handler(request: httpx.Request) -> httpx.Response:
        for path, body in routes.items():
            if request.url.path.endswith(path):
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": "not found"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_greenhouse() -> None:
    client = mock_client({"/boards/acme/jobs": {"jobs": [GREENHOUSE_JOB]}})
    [posting] = greenhouse.fetch(client, "acme", "Acme")
    assert posting.source is Source.GREENHOUSE
    assert posting.source_id == "acme/123"
    assert posting.location == "Paris, France"
    assert posting.description == "Build APIs\n\n- Python"
    assert posting.published_at is not None


def test_lever() -> None:
    client = mock_client({"/postings/acme": [LEVER_JOB]})
    [posting] = lever.fetch(client, "acme", "Acme")
    assert posting.title == "AI Engineer"
    assert posting.remote is False
    assert "Contract / workplace: CDI | hybrid" in posting.description
    assert "- RAG" in posting.description
    assert "Salary: 45-55k" in posting.description


def test_ashby_skips_unlisted_and_keeps_salary() -> None:
    hidden = {**ASHBY_JOB, "id": "hidden", "isListed": False}
    client = mock_client({"/job-board/acme": {"jobs": [ASHBY_JOB, hidden]}})
    [posting] = ashby.fetch(client, "acme", "Acme")
    assert posting.location == "Remote - Europe, Paris"
    assert posting.remote is True
    assert "Salary: €50K - €65K" in posting.description


def test_france_travail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(france_travail, "get_token", lambda client: "token")
    client = mock_client({"/offres/search": {"resultats": [FT_OFFER, FT_OFFER]}})
    [posting] = france_travail.fetch(client, ["python", "llm"])  # duplicate merged
    assert posting.company == "ACME"
    assert str(posting.url).endswith("/detail/201ABCD")
    assert "Salary: Annuel de 42000 Euros à 48000 Euros" in posting.description


def test_france_travail_no_results(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(france_travail, "get_token", lambda client: "token")
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(204)))
    assert france_travail.fetch(client, ["nothing"]) == []


def test_ids_and_hash_are_stable() -> None:
    def build(description: str) -> tuple[str, str]:
        p = make_posting(
            source=Source.LEVER, source_id="a/1", title="T", company="C", description=description
        )
        return p.id, p.content_hash

    assert build("x") == build("x")
    assert build("x")[0] == build("y")[0]  # same posting, same id
    assert build("x")[1] != build("y")[1]  # content changed, different fingerprint


def test_html_to_text_handles_empty() -> None:
    assert html_to_text(None) == ""


def test_france_travail_requires_keywords() -> None:
    with pytest.raises(france_travail.FranceTravailError):
        france_travail.fetch(httpx.Client(), [])
