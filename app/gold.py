"""Your gold set: hand-labeled postings used to measure scoring quality.

Layout (git-ignored, in data/gold/):
    postings/NNN.txt   URL on line 1, "Key : value" header lines, a blank line, the posting text
    labels.csv         id,decision,fit,main_reason,red_flags,hesitated   (your labels)
    split.csv          id,split   (dev or test; written once by `python -m app.gold split`)

Labels accept a few spellings: decision "maybe_apply" means "maybe"; fit can be a number 0-100 or a
band (low, medium, high).
"""

import argparse
import csv
import random
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.config import PROJECT_ROOT, safe_console

GOLD_DIR = PROJECT_ROOT / "data" / "gold"
TEST_SIZE = 10
SEED = 20261206

Decision = Literal["apply", "maybe", "skip"]
FitBand = Literal["low", "medium", "high"]

DECISION_ALIASES: dict[str, Decision] = {
    "apply": "apply",
    "maybe": "maybe",
    "maybe_apply": "maybe",
    "skip": "skip",
}
TRUE_VALUES = {"true", "yes", "1", "y", "oui"}


class GoldError(ValueError):
    pass


def fit_band(score: int) -> FitBand:
    """Same thresholds as the scoring prompt: 80-100 strong, 50-79 partial, below 50 poor."""
    if score >= 80:
        return "high"
    if score >= 50:
        return "medium"
    return "low"


@dataclass(frozen=True)
class Label:
    id: str
    decision: Decision
    fit: FitBand
    main_reason: str
    red_flags: str
    hesitated: bool


@dataclass(frozen=True)
class GoldPosting:
    id: str
    url: str
    title: str
    company: str
    location: str
    description: str


def parse_label(row: dict[str, str]) -> Label:
    item_id = (row.get("id") or "").strip()
    decision = DECISION_ALIASES.get((row.get("decision") or "").strip().lower())
    if decision is None:
        raise GoldError(
            f"{item_id}: decision must be apply, maybe or skip, got {row.get('decision')!r}"
        )
    raw_fit = (row.get("fit") or "").strip().lower()
    fit: FitBand
    if raw_fit in ("low", "medium", "high"):
        fit = raw_fit  # type: ignore[assignment]
    elif raw_fit.isdigit() and 0 <= int(raw_fit) <= 100:
        fit = fit_band(int(raw_fit))
    else:
        raise GoldError(
            f"{item_id}: fit must be low, medium, high or 0-100, got {row.get('fit')!r}"
        )
    return Label(
        id=item_id,
        decision=decision,
        fit=fit,
        main_reason=(row.get("main_reason") or "").strip(),
        red_flags=(row.get("red_flags") or "").strip(),
        hesitated=(row.get("hesitated") or "").strip().lower() in TRUE_VALUES,
    )


def load_labels(gold_dir: Path = GOLD_DIR) -> dict[str, Label]:
    path = gold_dir / "labels.csv"
    text = path.read_text(encoding="utf-8-sig")
    header = text.splitlines()[0] if text else ""
    delimiter = ";" if header.count(";") > header.count(",") else ","  # Excel in French uses ;
    labels = [parse_label(row) for row in csv.DictReader(text.splitlines(), delimiter=delimiter)]
    return {label.id: label for label in labels}


def load_posting(path: Path) -> GoldPosting:
    lines = path.read_text(encoding="utf-8").splitlines()
    url = lines[0].strip() if lines else ""
    headers: dict[str, str] = {}
    body_start = len(lines)
    for i, line in enumerate(lines[1:], start=1):
        if not line.strip():
            if headers:  # first blank line after the headers ends them
                body_start = i + 1
                break
            continue
        key, sep, value = line.partition(":")
        if not sep:
            body_start = i
            break
        headers[key.strip().lower()] = value.strip()
    title = headers.get("titre") or headers.get("title") or ""
    company = headers.get("entreprise") or headers.get("company") or ""
    location = headers.get("lieu") or headers.get("location") or ""
    return GoldPosting(
        id=path.stem,
        url=url,
        title=title,
        company=company,
        location=location,
        description="\n".join(lines[body_start:]).strip(),
    )


def load_split(gold_dir: Path = GOLD_DIR) -> dict[str, str]:
    path = gold_dir / "split.csv"
    if not path.exists():
        raise GoldError(f"{path} not found: run `uv run python -m app.gold split` once")
    with path.open(encoding="utf-8", newline="") as f:
        return {row["id"]: row["split"] for row in csv.DictReader(f)}


def make_split(labels: dict[str, Label], test_size: int = TEST_SIZE, seed: int = SEED) -> set[str]:
    """Pick the test ids, stratified by decision (largest remainder method)."""
    by_decision: dict[str, list[str]] = defaultdict(list)
    for label in labels.values():
        by_decision[label.decision].append(label.id)
    quotas = {d: test_size * len(ids) / len(labels) for d, ids in by_decision.items()}
    counts = {d: int(q) for d, q in quotas.items()}
    for d in sorted(quotas, key=lambda d: quotas[d] - counts[d], reverse=True)[
        : test_size - sum(counts.values())
    ]:
        counts[d] += 1
    rng = random.Random(seed)
    test: set[str] = set()
    for d, ids in sorted(by_decision.items()):
        test.update(rng.sample(sorted(ids), counts[d]))
    return test


def write_split(gold_dir: Path = GOLD_DIR) -> str:
    path = gold_dir / "split.csv"
    if path.exists():
        raise GoldError(
            f"{path} already exists: the split is frozen. Delete it by hand to redo it."
        )
    labels = load_labels(gold_dir)
    test = make_split(labels)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "split"])
        for item_id in sorted(labels):
            writer.writerow([item_id, "test" if item_id in test else "dev"])
    per_decision: dict[str, int] = defaultdict(int)
    for item_id in test:
        per_decision[labels[item_id].decision] += 1
    dev = len(labels) - len(test)
    return f"dev={dev}  test={len(test)}  (test per decision: {dict(per_decision)})"


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Gold set tools.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="Validate labels.csv and the posting files.")
    sub.add_parser("split", help="Freeze the dev/test split (once).")
    args = parser.parse_args()
    try:
        labels = load_labels()
        missing = [i for i in labels if not (GOLD_DIR / "postings" / f"{i}.txt").exists()]
        if missing:
            raise GoldError(f"posting files missing for: {', '.join(missing)}")
        if args.command == "check":
            counts: dict[str, int] = defaultdict(int)
            for label in labels.values():
                counts[label.decision] += 1
            hesitated = sum(label.hesitated for label in labels.values())
            print(f"{len(labels)} labels OK: {dict(counts)}, hesitated on {hesitated}")
        else:
            print(write_split())
    except (GoldError, OSError) as exc:
        print(f"Gold set problem: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
