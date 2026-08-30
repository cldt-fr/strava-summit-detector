#!/usr/bin/env python3
"""Re-run the pre-filter on activities that were set aside as "no POI nearby".

Those activities never had their streams downloaded, so they have no stored
track and `reprocess.py` cannot see them. After importing a new region they
must be re-examined against the larger POI table — from the summary polyline
Strava already gave us, which costs nothing.

Only the activities that now have a candidate POI are queued for full
analysis, at two Strava calls each.

    docker compose exec worker python scripts/rescan.py --dry-run
    docker compose exec worker python scripts/rescan.py
"""
from __future__ import annotations

import argparse
import logging
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import config, db, tasks  # noqa: E402
from app.detection import engine, geo  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("rescan")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--athlete", type=int)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    sql = """
        select a.id, a.athlete_id, a.name, a.start_date, a.polyline
        from activities a
        left join activity_tracks t on t.activity_id = a.id
        where a.polyline is not null
          and t.activity_id is null      -- never analysed in depth
          and a.status = 'done'          -- set aside by the pre-filter, not an error
    """
    params: tuple = ()
    if args.athlete:
        sql += " and a.athlete_id = %s"
        params = (args.athlete,)
    sql += " order by a.start_date desc"

    with db.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()

    log.info("%d activities set aside by the pre-filter", len(rows))
    candidates = queued = 0

    for row in rows:
        points = geo.decode_polyline(row["polyline"])
        if not engine.any_poi_near(points, config.PREFILTER_RADIUS_M):
            continue
        candidates += 1
        log.info("now a candidate: %s (%s) %s",
                 row["id"], str(row["start_date"])[:10], row["name"])
        if not args.dry_run and tasks.enqueue_activity(row["athlete_id"], row["id"],
                                                       priority="backfill"):
            queued += 1

    if args.dry_run:
        log.info("dry run: %d activities would be queued for full analysis", candidates)
    else:
        log.info("done: %d candidates, %d queued (the rest were already queued)",
                 candidates, queued)
    return 0


if __name__ == "__main__":
    sys.exit(main())
