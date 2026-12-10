"""Gold set loading, the frozen split, and evaluation metrics (fake data, no LLM)."""

import json
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import evaluate, gold
from app.db import LLMCall
from app.llm import LLMResponse

HEADER = "id,decision,fit,main_reason,red_flags,hesitated\n"


def label(item_id: str, decision: str, fit: str = "medium", hesitated: bool = False) -> gold.Label:
    return gold.Label(item_id, decision, fit, "", "", hesitated)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("decision", "fit", "expected"),
    [
        ("apply", "high", ("apply", "high")),
        ("maybe_apply", "medium", ("maybe", "medium")),
        ("Skip", "12", ("skip", "low")),
        ("maybe", "85", ("maybe", "high")),
    ],
)
def test_parse_label_accepts_variants(decision: str, fit: str, expected: tuple[str, str]) -> None:
    parsed = gold.parse_label({"id": "001", "decision": decision, "fit": fit, "hesitated": "true"})
    assert (parsed.decision, parsed.fit) == expected
    assert parsed.hesitated is True


@pytest.mark.parametrize(
    ("decision", "fit"), [("yes", "high"), ("apply", "great"), ("skip", "150")]
)
def test_parse_label_rejects_invalid(decision: str, fit: str) -> None:
    with pytest.raises(gold.GoldError):
        gold.parse_label({"id": "001", "decision": decision, "fit": fit})


def test_load_labels_handles_semicolons(tmp_path: Path) -> None:
    (tmp_path / "labels.csv").write_text(
        HEADER.replace(",", ";") + "001;skip;low;Sales;;false\n", encoding="utf-8"
    )
    assert gold.load_labels(tmp_path)["001"].decision == "skip"


def test_load_posting_reads_headers_and_body(tmp_path: Path) -> None:
    path = tmp_path / "007.txt"
    path.write_text(
        "https://example.com/job\n\nTitre : Backend Engineer\nEntreprise : acme\n"
        "Lieu : Paris\nSource : lever\n\nWe build APIs.\nWith Python: FastAPI.\n",
        encoding="utf-8",
    )
    posting = gold.load_posting(path)
    assert (posting.id, posting.title, posting.company, posting.location) == (
        "007",
        "Backend Engineer",
        "acme",
        "Paris",
    )
    assert posting.description == "We build APIs.\nWith Python: FastAPI."


def test_split_is_stratified_deterministic_and_frozen(tmp_path: Path) -> None:
    decisions = ["skip"] * 16 + ["apply"] * 6 + ["maybe"] * 8
    rows = "".join(f"{i:03d},{d},low,,,false\n" for i, d in enumerate(decisions, 1))
    (tmp_path / "labels.csv").write_text(HEADER + rows, encoding="utf-8")
    labels = gold.load_labels(tmp_path)

    test = gold.make_split(labels)
    assert test == gold.make_split(labels)
    per_decision = {
        d: sum(labels[i].decision == d for i in test) for d in ("skip", "apply", "maybe")
    }
    assert per_decision == {"skip": 5, "apply": 2, "maybe": 3}

    gold.write_split(tmp_path)
    assert list(gold.load_split(tmp_path).values()).count("test") == 10
    with pytest.raises(gold.GoldError):
        gold.write_split(tmp_path)


def test_compute_metrics() -> None:
    labels = {
        "1": label("1", "apply", "high"),
        "2": label("2", "apply", "high", hesitated=True),
        "3": label("3", "skip", "low"),
        "4": label("4", "maybe", "medium"),
    }
    predictions = [
        evaluate.Prediction("1", "a", decision="apply", score=90, cost_usd=0.002, latency_ms=100),
        evaluate.Prediction("2", "b", decision="skip", score=30, cost_usd=0.002, latency_ms=300),
        evaluate.Prediction("3", "c", decision="apply", score=60, cost_usd=0.002, latency_ms=200),
        evaluate.Prediction("4", "d", error="invalid model output"),
    ]
    m = evaluate.compute_metrics(labels, predictions)

    assert m["accuracy"] == 0.25
    assert (m["accuracy_confident"], m["accuracy_hesitated"]) == (1 / 3, 0.0)
    assert m["errors"] == 1
    assert m["confusion"]["apply"] == {"apply": 1, "maybe": 0, "skip": 1, "error": 0}
    assert m["confusion"]["maybe"]["error"] == 1
    assert (m["missed_apply"], m["false_apply"]) == (["2"], ["3"])
    assert m["fit_band_accuracy"] == pytest.approx(
        1 / 3
    )  # high/high ok, low vs high, medium vs low
    assert m["fit_band_bias"] == pytest.approx((0 - 2 + 1) / 3)
    assert m["cost_total_usd"] == pytest.approx(0.006)
    assert m["latency_p50_ms"] == 200
    assert [d["id"] for d in evaluate.disagreements(labels, predictions)] == ["2", "3", "4"]
    assert "Missed 'apply'" in evaluate.format_summary(
        m, evaluate.disagreements(labels, predictions)
    )


class FakeBackend:
    def __init__(self, text: str) -> None:
        self.text = text

    def generate(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None,
        max_tokens: int,
        response_schema: type[BaseModel] | None,
    ) -> LLMResponse:
        return LLMResponse(self.text, "gemini-3.5-flash-lite", "STOP", 2000, 300)


GOLD = gold.GoldPosting("001", "https://x", "Backend Engineer", "acme", "Paris", "Python APIs")


def test_predict_success_is_logged(session: Session) -> None:
    output = {
        "best_track": "backend",
        "fit": 81,
        "decision": "apply",
        "reasons": ["ok"],
        "red_flags": [],
    }
    p = evaluate.predict(session, GOLD, "tracks: {}\n", "dev", FakeBackend(json.dumps(output)))
    assert (p.decision, p.score, p.error) == ("apply", 81, None)
    assert p.cost_usd is not None
    assert session.scalars(select(LLMCall)).one().purpose.startswith("eval:")  # type: ignore[union-attr]


def test_predict_invalid_output_is_an_error(session: Session) -> None:
    p = evaluate.predict(session, GOLD, "tracks: {}\n", "dev", FakeBackend("nope"))
    assert p.decision is None and p.error is not None


def test_predict_stops_the_run_on_quota_errors(session: Session) -> None:
    from tests.test_scoring import FailingBackend, QuotaError

    with pytest.raises(QuotaError):
        evaluate.predict(
            session, GOLD, "tracks: {}\n", "dev", FailingBackend([QuotaError("quota")])
        )
