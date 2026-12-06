"""Split your gold set into dev (20) and test (10), stratified by decision.

Run it ONCE, after filling in data/gold/labels.csv:
    uv run python scripts/split_gold.py

Writes data/gold/split.csv (columns: id, split). Refuses to overwrite an existing split:
the test set must stay frozen to be meaningful.
"""

import csv
import random
import sys
from collections import defaultdict
from pathlib import Path

GOLD = Path(__file__).resolve().parent.parent / "data" / "gold"
LABELS = GOLD / "labels.csv"
SPLIT = GOLD / "split.csv"
DECISIONS = {"apply", "maybe", "skip"}
TEST_SIZE = 10
SEED = 20261206


def main() -> int:
    if SPLIT.exists():
        print(f"{SPLIT} already exists: the split is frozen. Delete it by hand to redo it.")
        return 1

    with LABELS.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    bad = [r["id"] for r in rows if r["decision"].strip() not in DECISIONS]
    if bad:
        print(f"Missing or invalid decision (expected apply/maybe/skip) for: {', '.join(bad)}")
        return 1

    by_decision = defaultdict(list)
    for r in rows:
        by_decision[r["decision"].strip()].append(r["id"])

    # Test size per decision, proportional to its share (largest remainder method).
    rng = random.Random(SEED)
    quotas = {d: TEST_SIZE * len(ids) / len(rows) for d, ids in by_decision.items()}
    counts = {d: int(q) for d, q in quotas.items()}
    for d in sorted(quotas, key=lambda d: quotas[d] - counts[d], reverse=True)[
        : TEST_SIZE - sum(counts.values())
    ]:
        counts[d] += 1

    test = set()
    for d, ids in by_decision.items():
        test.update(rng.sample(sorted(ids), counts[d]))

    with SPLIT.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "split"])
        for r in rows:
            w.writerow([r["id"], "test" if r["id"] in test else "dev"])

    print(f"dev={len(rows) - len(test)}  test={len(test)}  (test per decision: {counts})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
