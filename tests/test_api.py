from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db import LLMCall, PostingRow, ScoreRow
from app.main import app

NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def client(session: Session) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


def add_posting(session: Session, pid: str, title: str, company: str = "Acme") -> PostingRow:
    posting = PostingRow(
        id=pid,
        source="greenhouse",
        source_id=pid,
        url=f"https://example.com/{pid}",
        title=title,
        company=company,
        location="Paris",
        remote=None,
        description=f"Description of {title}",
        first_seen_at=NOW,
        fetched_at=NOW,
        content_hash=f"hash-{pid}",
    )
    session.add(posting)
    session.commit()
    return posting


def add_score(
    session: Session,
    posting: PostingRow,
    score: int,
    decision: str,
    version: str = "v4",
    *,
    at: datetime = NOW,
    content_hash: str | None = None,
) -> None:
    call = LLMCall(
        purpose="score:test", model="m", prompt="p", response="{}", timestamp=at, latency_ms=1
    )
    session.add(call)
    session.flush()
    session.add(
        ScoreRow(
            posting_id=posting.id,
            content_hash=content_hash or posting.content_hash,
            prompt_version=version,
            model="m",
            score=score,
            decision=decision,
            track="backend",
            reasons=[f"reason {posting.id}"],
            red_flags=[],
            llm_call_id=call.id,
            created_at=at,
        )
    )
    session.commit()


@pytest.fixture
def postings(session: Session) -> None:
    a = add_posting(session, "a", "Backend Engineer")
    b = add_posting(session, "b", "Data Engineer", company="Beta")
    c = add_posting(session, "c", "Senior Staff Engineer")
    add_posting(session, "d", "Python Developer")  # never scored
    add_score(session, a, 85, "apply")
    add_score(session, b, 60, "maybe")
    add_score(session, c, 20, "skip")


def ids(response_json: dict[str, object]) -> list[str]:
    items = response_json["items"]
    assert isinstance(items, list)
    return [item["id"] for item in items]


def test_page_is_served(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "JobCopilot" in response.text


@pytest.mark.usefixtures("postings")
def test_list_is_sorted_by_score_with_unscored_last(client: TestClient) -> None:
    body = client.get("/api/postings").json()
    assert body["total"] == 4
    assert ids(body) == ["a", "b", "c", "d"]
    assert body["items"][3]["decision"] is None


@pytest.mark.usefixtures("postings")
def test_filters(client: TestClient) -> None:
    assert ids(client.get("/api/postings?decision=apply&decision=maybe").json()) == ["a", "b"]
    assert ids(client.get("/api/postings?decision=unscored").json()) == ["d"]
    assert ids(client.get("/api/postings?decision=skip&decision=unscored").json()) == ["c", "d"]
    assert ids(client.get("/api/postings?min_score=50").json()) == ["a", "b"]
    assert ids(client.get("/api/postings?company=beta").json()) == ["b"]
    assert ids(client.get("/api/postings?q=engineer").json()) == ["a", "b", "c"]
    page = client.get("/api/postings?limit=2&offset=2").json()
    assert page["total"] == 4
    assert ids(page) == ["c", "d"]


def test_the_latest_score_wins(client: TestClient, session: Session) -> None:
    posting = add_posting(session, "a", "Backend Engineer")
    add_score(session, posting, 40, "skip", "v3", at=NOW)
    add_score(session, posting, 82, "apply", "v4", at=NOW + timedelta(hours=1))
    item = client.get("/api/postings").json()["items"][0]
    assert (item["score"], item["decision"], item["prompt_version"]) == (82, "apply", "v4")
    assert client.get("/api/stats").json()["by_decision"] == {"apply": 1}


def test_outdated_score_is_flagged(client: TestClient, session: Session) -> None:
    posting = add_posting(session, "a", "Backend Engineer")
    add_score(session, posting, 80, "apply", content_hash="an-older-version")
    assert client.get("/api/postings/a").json()["score_outdated"] is True


@pytest.mark.usefixtures("postings")
def test_detail(client: TestClient) -> None:
    body = client.get("/api/postings/a").json()
    assert body["description"] == "Description of Backend Engineer"
    assert body["reasons"] == ["reason a"]
    assert body["status"] == "new"
    assert client.get("/api/postings/missing").status_code == 404


@pytest.mark.usefixtures("postings")
def test_status_update(client: TestClient, session: Session) -> None:
    response = client.post("/api/postings/a/status", json={"status": "interested"})
    assert response.status_code == 200
    assert response.json()["status"] == "interested"
    session.expire_all()
    posting = session.get(PostingRow, "a")
    assert posting is not None and posting.status == "interested"
    assert posting.status_updated_at is not None

    assert ids(client.get("/api/postings?status=new").json()) == ["b", "c", "d"]
    assert ids(client.get("/api/postings?status=interested").json()) == ["a"]
    assert client.post("/api/postings/a/status", json={"status": "hired"}).status_code == 422
    assert client.post("/api/postings/x/status", json={"status": "applied"}).status_code == 404


@pytest.mark.usefixtures("postings")
def test_stats(client: TestClient) -> None:
    client.post("/api/postings/b/status", json={"status": "rejected"})
    body = client.get("/api/stats").json()
    assert body["postings"] == 4
    assert body["by_decision"] == {"apply": 1, "maybe": 1, "skip": 1, "unscored": 1}
    assert body["by_status"] == {"new": 3, "rejected": 1}


def test_api_since_filter(client: TestClient, session: Session) -> None:
    add_posting(session, "old", "Old").first_seen_at = NOW - timedelta(days=7)
    add_posting(session, "new", "New")
    session.commit()

    def ids(params: dict[str, str]) -> list[str]:
        items = client.get("/api/postings", params=params).json()["items"]
        return [p["id"] for p in items]

    assert ids({"since": (NOW - timedelta(days=1)).isoformat()}) == ["new"]
    assert sorted(ids({})) == ["new", "old"]
    assert ids({"since": "2026-11-30"}) == ["new"]  # a plain date means its midnight, UTC
