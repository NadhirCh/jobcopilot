"""Cover letters: only for interested postings, grounded in the profile, contact kept local."""

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import letters
from app.api import get_letter_writer
from app.db import LetterRow, LLMCall, PostingRow
from app.letters import Language, LetterOutput, NotInterestedError, write_letter
from app.main import app
from tests.test_api import add_posting, add_score
from tests.test_scoring import FakeBackend

PROFILE: dict[str, Any] = {
    "identity": {
        "name": "Jane Doe",
        "email": "jane@example.com",
        "phone": "+33 6 00 00 00 00",
        "location": "Paris",
    },
    "experience_years": 2,
    "tracks": {"backend": {"headline": "Backend Engineer - Python", "must_have": ["Python"]}},
    "experience": [
        {
            "title": "Software Engineer",
            "company": "Initech",
            "highlights": ["Cut API latency by 40% with caching", "Built a FastAPI service"],
        }
    ],
}

GOOD_LETTER: dict[str, Any] = {
    "language": "en",
    "greeting": "Dear Hiring Team,",
    "paragraphs": [
        "Your backend team builds APIs in Python, which is what I do every day.",
        "At Initech I cut API latency by 40% with caching and built a FastAPI service.",
        "I would be glad to discuss the role in an interview.",
    ],
    "closing": "Kind regards,",
    "claims": [
        {"statement": "Cut latency by 40%", "profile_quote": "Cut API latency by 40% with caching"},
        {"statement": "Works at Initech", "profile_quote": "Initech"},
        {"statement": "Knows Python and FastAPI", "profile_quote": "Python, FastAPI service"},
    ],
}


def interested(session: Session, pid: str = "p1") -> PostingRow:
    posting = add_posting(session, pid, "Backend Engineer")
    posting.status = "interested"
    session.commit()
    return posting


def output(**changes: Any) -> LetterOutput:
    return LetterOutput.model_validate({**GOOD_LETTER, **changes})


def test_letter_needs_an_interested_posting(session: Session) -> None:
    posting = add_posting(session, "p1", "Backend Engineer")
    backend = FakeBackend(json.dumps(GOOD_LETTER))
    with pytest.raises(NotInterestedError):
        write_letter(session, posting, PROFILE, backend)
    assert backend.prompts == []  # no LLM call, nothing paid


def test_letter_is_stored_signed_locally_and_grounded(session: Session) -> None:
    posting = interested(session)
    add_score(session, posting, 85, "apply")
    backend = FakeBackend(json.dumps(GOOD_LETTER))
    letter = write_letter(session, posting, PROFILE, backend, language="en")

    assert letter.issues == []
    assert letter.body.startswith("Dear Hiring Team,")
    assert letter.body.endswith("Jane Doe\njane@example.com · +33 6 00 00 00 00")
    call = session.get(LLMCall, letter.llm_call_id)
    assert call is not None and call.purpose == f"letter:{letters.PROMPT_VERSION}"

    prompt = backend.prompts[0]
    for private in ("Jane Doe", "jane@example.com", "+33 6"):
        assert private not in prompt  # contact details never reach the model
    assert "Paris" in prompt  # the rest of the identity is still used


def test_track_comes_from_the_latest_score(session: Session) -> None:
    posting = interested(session)
    add_score(session, posting, 85, "apply")
    backend = FakeBackend(json.dumps(GOOD_LETTER))
    letter = write_letter(session, posting, PROFILE, backend)
    assert letter.track is not None
    assert f"profile track: {letter.track}" in backend.prompts[0]


def test_letter_in_the_wrong_language_is_flagged(session: Session) -> None:
    posting = interested(session)
    backend = FakeBackend(json.dumps(GOOD_LETTER))  # an English letter
    letter = write_letter(session, posting, PROFILE, backend, language="fr")
    assert backend.prompts[0].endswith("Write the letter in French.")
    assert letter.issues[0].startswith("Asked for French")


def test_invented_quote_and_number_are_flagged(session: Session) -> None:
    posting = interested(session)
    invented = output(
        paragraphs=["I led a team of 12 engineers at Google."],
        claims=[{"statement": "Led a team", "profile_quote": "Led a team of 12 engineers"}],
    )
    issues = letters.check_grounding(invented, PROFILE, posting)
    assert any("Led a team of 12 engineers" in issue for issue in issues)
    assert "Number not in your profile or the posting: 12" in issues


def test_grounding_accepts_typography_and_lists(session: Session) -> None:
    posting = interested(session)
    curly = output(
        claims=[
            # A thin space and a final dot, as models write them.
            {"statement": "x", "profile_quote": "Cut API latency by 40%\u2009with caching."},
            {"statement": "y", "profile_quote": "  initech  "},
        ]
    )
    assert letters.check_grounding(curly, PROFILE, posting) == []


def test_contact_details_cannot_ground_a_claim(session: Session) -> None:
    posting = interested(session)
    sneaky = output(claims=[{"statement": "Name", "profile_quote": "Jane Doe"}])
    assert letters.check_grounding(sneaky, PROFILE, posting)


def test_invalid_output_is_logged_but_not_stored(session: Session) -> None:
    posting = interested(session)
    with pytest.raises(letters.LetterError):
        write_letter(session, posting, PROFILE, FakeBackend("not json"))
    assert session.scalars(select(LetterRow)).all() == []
    assert session.scalars(select(LLMCall)).one().purpose == f"letter:{letters.PROMPT_VERSION}"


def test_postings_without_letter(session: Session) -> None:
    first = interested(session, "p1")
    interested(session, "p2")
    add_posting(session, "p3", "Not interested")
    write_letter(session, first, PROFILE, FakeBackend(json.dumps(GOOD_LETTER)))
    assert [p.id for p in letters.postings_without_letter(session)] == ["p2"]


# ---------- API ----------


@pytest.fixture
def client(session: Session) -> Iterator[TestClient]:
    backend = FakeBackend(json.dumps(GOOD_LETTER))

    def writer(s: Session, posting: PostingRow, language: Language) -> LetterRow:
        return write_letter(s, posting, PROFILE, backend, language=language)

    app.dependency_overrides[get_letter_writer] = lambda: writer
    with TestClient(app) as test_client:
        test_client.backend = backend  # type: ignore[attr-defined]
        yield test_client
    app.dependency_overrides.clear()


def test_api_language_defaults_to_french(client: TestClient, session: Session) -> None:
    interested(session)
    client.post("/api/postings/p1/letter")
    client.post("/api/postings/p1/letter", json={"language": "en"})
    prompts = client.backend.prompts  # type: ignore[attr-defined]
    assert prompts[0].endswith("Write the letter in French.")
    assert prompts[1].endswith("Write the letter in English.")
    assert client.post("/api/postings/p1/letter", json={"language": "de"}).status_code == 422


def test_api_letter_lifecycle(client: TestClient, session: Session) -> None:
    interested(session)
    assert client.get("/api/postings/p1/letter").status_code == 404

    drafted = client.post("/api/postings/p1/letter", json={"language": "en"})
    assert drafted.status_code == 201
    assert drafted.json()["edited"] is False
    assert drafted.json()["issues"] == []

    edited = client.put("/api/postings/p1/letter", json={"body": "My own version"})
    assert edited.json()["body"] == "My own version"
    assert edited.json()["draft"].startswith("Dear Hiring Team,")

    again = client.get("/api/postings/p1/letter").json()
    assert (again["body"], again["edited"], again["posting_changed"]) == (
        "My own version",
        True,
        False,
    )


def test_api_refuses_postings_not_interested(client: TestClient, session: Session) -> None:
    add_posting(session, "p1", "Backend Engineer")
    assert client.post("/api/postings/p1/letter").status_code == 409
    assert client.post("/api/postings/missing/letter").status_code == 404
    assert client.put("/api/postings/p1/letter", json={"body": "x"}).status_code == 404
