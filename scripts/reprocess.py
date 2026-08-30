#!/usr/bin/env python3
"""Re-run detection over every stored track, without any Strava API call.

This is the pay-off of keeping the full GPS traces: change a threshold in .env,
run this, and compare — instead of burning a day of API budget re-downloading
streams you already have.

    docker compose exec worker python scripts/reprocess.py --dry-run
    docker compose exec worker python scripts/reprocess.py
"""
from __future__ import annotations

import argparse
import logging
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import db, redisq, tasks  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("reprocess")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--athlete", type=int, help="limit to one athlete id")
    ap.add_argument("--queue", action="store_true",
                    help="enqueue for the worker instead of running inline")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    sql = ("select a.id from activities a join activity_tracks t on t.activity_id = a.id"
           + (" where a.athlete_id = %s" if args.athlete else "")
           + " order by a.start_date desc")
    with db.cursor() as cur:
        cur.execute(sql, (args.athlete,) if args.athlete else ())
        ids = [r["id"] for r in cur.fetchall()]

    log.info("%d activities with a stored track", len(ids))
    if args.dry_run:
        return 0

    for i, activity_id in enumerate(ids, 1):
        if args.queue:
            redisq.enqueue("reprocess", "backfill",
                           dedupe_key=f"reprocess:{activity_id}", activity_id=activity_id)
        else:
            tasks.handle_reprocess(activity_id)
        if i % 100 == 0:
            log.info("  %d/%d", i, len(ids))

    log.info("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
