"""Measure scoring quality against your hand-labeled gold set.

Usage:
    uv run python -m app.evaluate --split dev --dry-run      # count and estimated cost
    uv run python -m app.evaluate --split dev                # iterate on the prompt with this one
    uv run python -m app.evaluate --split test --milestone   # only at milestones: the held-out set

Each run writes a JSON report to data/eval/runs/. Rules: improve the prompt by looking at dev
results only, and never change a label after seeing what the model said.
"""

import argparse
import json
import statistics
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.config import PROJECT_ROOT, get_settings, safe_console
from app.db import PostingRow, get_engine
from app.gold import GOLD_DIR as DEFAULT_GOLD_DIR
from app.gold import (
    GoldError,
    GoldPosting,
    Label,
    fit_band,
    load_labels,
    load_posting,
    load_split,
)
from app.llm import LLMBackend, call_llm, cost_usd, default_backend
from app.profile import load_profile, profile_for_llm
from app.scoring import (
    ESTIMATED_OUTPUT_TOKENS,
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    ScoreOutput,
    ScoringError,
    build_prompt,
    is_quota_error,
    parse_output,
)
from app.user_config import MissingConfigError

RUNS_DIR = PROJECT_ROOT / "data" / "eval" / "runs"
DECISIONS = ("apply", "maybe", "skip")
BANDS = ("low", "medium", "high")


@dataclass
class Prediction:
    id: str
    title: str
    decision: str | None = None  # None when the call failed or the output was invalid
    score: int | None = None
    track: str | None = None
    reasons: list[str] = field(default_factory=list)
    red_flags: list[str] = field(default_factory=list)
    error: str | None = None
    cost_usd: float | None = None
    latency_ms: int | None = None


def as_posting(gold: GoldPosting) -> PostingRow:
    """A transient PostingRow (never saved) so the gold posting goes through the real prompt."""
    return PostingRow(
        id=f"gold-{gold.id}",
        title=gold.title,
        company=gold.company,
        location=gold.location,
        remote=None,
        description=gold.description,
    )


def predict(
    session: Session,
    gold: GoldPosting,
    profile_yaml: str,
    split: str,
    backend: LLMBackend | None = None,
) -> Prediction:
    prediction = Prediction(id=gold.id, title=gold.title)
    try:
        call = call_llm(
            session,
            build_prompt(profile_yaml, as_posting(gold)),
            system=SYSTEM_PROMPT,
            purpose=f"eval:{PROMPT_VERSION}:{split}",
            response_schema=ScoreOutput,
            backend=backend,
        )
    except Exception as exc:
        session.rollback()
        if is_quota_error(exc):
            raise  # every later call would fail too: stop the run instead of scoring errors
        prediction.error = f"{type(exc).__name__}: {exc}"
        return prediction
    prediction.cost_usd = float(call.cost_usd) if call.cost_usd is not None else None
    prediction.latency_ms = call.latency_ms
    try:
        output = parse_output(call.response or "")
    except ScoringError as exc:
        prediction.error = str(exc)
        return prediction
    prediction.decision = output.decision
    prediction.score = output.fit
    prediction.track = output.best_track
    prediction.reasons = output.reasons
    prediction.red_flags = output.red_flags
    return prediction


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return ordered[index]


def compute_metrics(labels: dict[str, Label], predictions: list[Prediction]) -> dict[str, Any]:
    """Every metric of the report. A failed or invalid prediction counts as wrong."""

    def accuracy(preds: list[Prediction]) -> float | None:
        if not preds:
            return None
        return sum(p.decision == labels[p.id].decision for p in preds) / len(preds)

    confusion = {truth: dict.fromkeys((*DECISIONS, "error"), 0) for truth in DECISIONS}
    for p in predictions:
        confusion[labels[p.id].decision][p.decision or "error"] += 1

    scored = [p for p in predictions if p.score is not None]
    band_index = {band: i for i, band in enumerate(BANDS)}
    band_diffs = [
        band_index[fit_band(p.score)] - band_index[labels[p.id].fit]
        for p in scored
        if p.score is not None
    ]
    costs = [p.cost_usd for p in predictions if p.cost_usd is not None]
    latencies = [float(p.latency_ms) for p in predictions if p.latency_ms is not None]

    return {
        "n": len(predictions),
        "errors": sum(p.decision is None for p in predictions),
        "accuracy": accuracy(predictions),
        "accuracy_confident": accuracy([p for p in predictions if not labels[p.id].hesitated]),
        "accuracy_hesitated": accuracy([p for p in predictions if labels[p.id].hesitated]),
        # rows = your label, columns = the model's decision
        "confusion": confusion,
        # The two costly mistakes: missing a good job, and wasting time on a bad one.
        "missed_apply": [
            p.id for p in predictions if labels[p.id].decision == "apply" and p.decision == "skip"
        ],
        "false_apply": [
            p.id for p in predictions if labels[p.id].decision == "skip" and p.decision == "apply"
        ],
        "fit_band_accuracy": (
            sum(d == 0 for d in band_diffs) / len(band_diffs) if band_diffs else None
        ),
        # > 0: the model rates fit higher than you do, in bands (low=0, medium=1, high=2).
        "fit_band_bias": statistics.mean(band_diffs) if band_diffs else None,
        "cost_total_usd": sum(costs) if costs else None,
        "cost_mean_usd": statistics.mean(costs) if costs else None,
        "latency_mean_ms": statistics.mean(latencies) if latencies else None,
        "latency_p50_ms": percentile(latencies, 50),
        "latency_p95_ms": percentile(latencies, 95),
    }


def disagreements(labels: dict[str, Label], predictions: list[Prediction]) -> list[dict[str, Any]]:
    return [
        {
            "id": p.id,
            "title": p.title,
            "label": labels[p.id].decision,
            "label_fit": labels[p.id].fit,
            "label_reason": labels[p.id].main_reason,
            "hesitated": labels[p.id].hesitated,
            "model": p.decision or "error",
            "model_score": p.score,
            "model_reasons": p.reasons,
            "model_red_flags": p.red_flags,
            "error": p.error,
        }
        for p in predictions
        if p.decision != labels[p.id].decision
    ]


def format_summary(metrics: dict[str, Any], diffs: list[dict[str, Any]]) -> str:
    def pct(value: float | None) -> str:
        return "n/a" if value is None else f"{value:.0%}"

    def num(value: float | None, fmt: str) -> str:
        return "n/a" if value is None else format(value, fmt)

    lines = [
        f"Decision accuracy: {pct(metrics['accuracy'])} on {metrics['n']} postings "
        f"({metrics['errors']} errors)",
        f"  when you were sure: {pct(metrics['accuracy_confident'])}   "
        f"when you hesitated: {pct(metrics['accuracy_hesitated'])}",
        "",
        "Confusion (rows = your label, columns = model):",
        f"  {'':8}" + "".join(f"{c:>8}" for c in (*DECISIONS, "error")),
    ]
    for truth, row in metrics["confusion"].items():
        lines.append(f"  {truth:8}" + "".join(f"{row[c]:>8}" for c in (*DECISIONS, "error")))
    lines += [
        "",
        f"Missed 'apply' (model said skip): {', '.join(metrics['missed_apply']) or 'none'}",
        f"False 'apply' (you said skip):    {', '.join(metrics['false_apply']) or 'none'}",
        f"Fit band agreement: {pct(metrics['fit_band_accuracy'])}   "
        f"bias: {num(metrics['fit_band_bias'], '+.2f')} band(s)",
        f"Cost: ${num(metrics['cost_total_usd'], '.4f')} total, "
        f"${num(metrics['cost_mean_usd'], '.5f')} per posting",
        f"Latency: mean {num(metrics['latency_mean_ms'], '.0f')} ms, "
        f"p50 {num(metrics['latency_p50_ms'], '.0f')} ms, "
        f"p95 {num(metrics['latency_p95_ms'], '.0f')} ms",
    ]
    if diffs:
        lines += ["", "Disagreements:"]
        for d in diffs:
            lines.append(f"  {d['id']}  you: {d['label']:5}  model: {d['model']:5}  {d['title']}")
            if d["error"]:
                lines.append(f"        error: {d['error']}")
            else:
                lines.append(f"        model: {'; '.join(d['model_reasons'])}")
            if d["label_reason"]:
                lines.append(f"        you:   {d['label_reason']}")
    return "\n".join(lines)


def write_report(
    split: str, model: str, metrics: dict[str, Any], predictions: list[Prediction], runs_dir: Path
) -> Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = runs_dir / f"{stamp}_{split}_{PROMPT_VERSION}.json"
    report = {
        "created_at": stamp,
        "split": split,
        "prompt_version": PROMPT_VERSION,
        "model": model,
        "metrics": metrics,
        "predictions": [asdict(p) for p in predictions],
    }
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Evaluate scoring against your gold set.")
    parser.add_argument("--split", choices=["dev", "test"], default="dev")
    parser.add_argument("--milestone", action="store_true", help="Required to use the test split.")
    parser.add_argument("--dry-run", action="store_true", help="Show count and estimated cost.")
    args = parser.parse_args()

    if args.split == "test" and not args.milestone:
        print("The test split is for milestones only: add --milestone if this is one.")
        return 1

    try:
        labels = load_labels(DEFAULT_GOLD_DIR)
        split = load_split(DEFAULT_GOLD_DIR)
        ids = sorted(i for i, s in split.items() if s == args.split)
        golds = [load_posting(DEFAULT_GOLD_DIR / "postings" / f"{i}.txt") for i in ids]
        profile_yaml = profile_for_llm(load_profile())
    except (GoldError, MissingConfigError, OSError, ValueError) as exc:
        print(f"Setup problem: {exc}")
        return 1

    settings = get_settings()
    input_tokens = sum(
        len(SYSTEM_PROMPT) + len(build_prompt(profile_yaml, as_posting(g))) for g in golds
    )
    estimate = cost_usd(
        settings.llm_model, input_tokens // 4, ESTIMATED_OUTPUT_TOKENS * len(golds), settings
    )
    estimate_text = f"~${estimate:.4f}" if estimate is not None else "unknown (no price)"
    print(
        f"{len(golds)} {args.split} postings, prompt {PROMPT_VERSION}, "
        f"{settings.llm_provider}/{settings.llm_model}, estimated cost {estimate_text}"
    )
    if args.dry_run:
        return 0

    try:
        backend = default_backend(settings)
    except RuntimeError as exc:
        print(f"LLM setup problem: {exc}")
        return 1

    predictions: list[Prediction] = []
    with sessionmaker(get_engine())() as session:
        for gold in golds:
            try:
                prediction = predict(session, gold, profile_yaml, args.split, backend)
            except Exception as exc:
                print(f"\nQuota or rate limit reached after {len(predictions)} postings: {exc}")
                print("No report written (it would be incomplete). Rerun later.")
                return 1
            predictions.append(prediction)
            shown = prediction.decision or f"ERROR ({prediction.error})"
            print(f"  {gold.id}  {shown}  {gold.title}")

    metrics = compute_metrics(labels, predictions)
    path = write_report(args.split, settings.llm_model, metrics, predictions, RUNS_DIR)
    print("\n" + format_summary(metrics, disagreements(labels, predictions)))
    print(f"\nReport: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
