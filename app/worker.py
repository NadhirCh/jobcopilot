"""The worker: collects and scores postings on a schedule, so nothing has to be run by hand.

Every COLLECT_EVERY_HOURS (6 by default) it collects new postings, scores what is pending (newest
first, at most SCORE_LIMIT_PER_RUN), records the run in the `runs` table and saves the daily list
to data/daily/<date>.md. Each run is visible on the review page ("Last collection").

It runs as the `worker` service of docker compose:
    docker compose up -d                 # app, database and worker
    docker compose logs -f worker        # what it does

or by hand:
    uv run python -m app.worker          # loop forever
    uv run python -m app.worker --once   # one run now, then exit
"""

import argparse
import logging
import signal
import sys
import threading
import traceback
from datetime import UTC, date, datetime, timedelta
from types import FrameType

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings, safe_console
from app.daily import daily_list, run_once, save
from app.db import RunRow, get_engine

# After an unexpected error (database down, network), wait this long before trying again.
RETRY_SECONDS = 300
LIST_TOP = 10

stop = threading.Event()


def log(message: str) -> None:
    print(f"[{datetime.now().astimezone():%Y-%m-%d %H:%M}] {message}", flush=True)


def last_run_start(session: Session) -> datetime | None:
    started = session.scalar(
        select(RunRow.started_at)
        .where(RunRow.finished_at.is_not(None))
        .order_by(RunRow.started_at.desc())
        .limit(1)
    )
    if started is not None and started.tzinfo is None:  # SQLite returns naive UTC times
        started = started.replace(tzinfo=UTC)
    return started


def seconds_until_next(last: datetime | None, now: datetime, every_hours: float) -> float:
    """0 if a run is due now: never run yet, or the last one started `every_hours` ago or more."""
    if last is None:
        return 0.0
    return max(0.0, (last + timedelta(hours=every_hours) - now).total_seconds())


def run_and_save_list(session: Session) -> RunRow:
    run = run_once(session, report=log)
    today = date.today()
    text = daily_list(session, datetime.now(UTC) - timedelta(hours=24), LIST_TOP, today)
    path = save(text, today)
    log(
        f"Run done: {run.new} new, {run.updated} updated, {run.scored} scored, "
        f"{run.unscored_left} waiting. List: {path.name}"
    )
    if run.problem:
        log(f"Problem: {run.problem}")
    return run


def loop() -> None:
    every = get_settings().collect_every_hours
    log(f"Worker started: a collection every {every:g} h.")
    while not stop.is_set():
        try:
            with sessionmaker(get_engine())() as session:
                wait = seconds_until_next(last_run_start(session), datetime.now(UTC), every)
                if wait == 0:
                    run_and_save_list(session)
                    continue
            log(f"Next collection in {wait / 3600:.1f} h.")
            stop.wait(wait)
        except Exception:
            log(f"Run failed, retrying in {RETRY_SECONDS // 60} min:\n{traceback.format_exc()}")
            stop.wait(RETRY_SECONDS)
    log("Worker stopped.")


def handle_stop(signum: int, frame: FrameType | None) -> None:
    log("Stop requested: finishing.")
    stop.set()


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Collect and score postings on a schedule.")
    parser.add_argument("--once", action="store_true", help="One run now, then exit.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    # docker stop sends SIGTERM: stop between runs instead of being killed in the middle of one.
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)
    if args.once:
        with sessionmaker(get_engine())() as session:
            run = run_and_save_list(session)
        return 1 if run.problem else 0
    loop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
