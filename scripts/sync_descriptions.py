#!/usr/bin/env python3
"""Rewrite the Strava descriptions of already-analysed activities.

Use it after changing the block format, or after enabling description writing
on an account whose history was analysed with it switched off. Detection is not
re-run: the logbook already in the database is the source of truth.

Costs two Strava calls per activity that actually changes (one read, one write)
and nothing at all for the others.

    docker compose exec worker python scripts/sync_descriptions.py --dry-run
    docker compose exec worker python scripts/sync_descriptions.py
"""
from __future__ import annotations

import argparse
import logging
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import db, tasks  # noqa: E402
from app.detection import description as desc_mod  # noqa: E402
from app.strava import client as strava  # noqa: E402
from app.strava import ratelimit  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("sync-descriptions")


def targets(athlete_id: int | None) -> list[dict]:
    """Activities that carry a logbook entry, or a block we previously wrote."""
    sql = """
        select a.id, a.athlete_id, a.name, a.description_block
        from activities a
        where a.status = 'done'
          and (a.description_block is not null
               or exists (select 1 from ascents s
                          where s.activity_id = a.id
                            and s.verdict <> 'rejected'
                            and (s.confidence = 'confirmed' or s.verdict = 'accepted')))
    """
    params: tuple = ()
    if athlete_id:
        sql += " and a.athlete_id = %s"
        params = (athlete_id,)
    sql += " order by a.start_date desc"
    with db.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--athlete", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    rows = targets(args.athlete)
    if args.limit:
        rows = rows[:args.limit]
    log.info("%d activities to check", len(rows))

    clients: dict[int, strava.Client] = {}
    changed = skipped = failed = 0

    for row in rows:
        athlete_id = row["athlete_id"]
        if athlete_id not in clients:
            user = strava.get_user(athlete_id)
            if not user or user["deauthorized_at"] or not user["write_descriptions"]:
                log.warning("athlete %s: not connected or description writing off", athlete_id)
                clients[athlete_id] = None
            else:
                clients[athlete_id] = strava.Client(user, priority="backfill")
        cl = clients[athlete_id]
        if cl is None:
            skipped += 1
            continue

        block = desc_mod.render_block(tasks._logbook_rows(row["id"]))
        try:
            activity = cl.get_activity(row["id"])
        except strava.NotFound:
            log.info("activity %s gone, skipped", row["id"])
            skipped += 1
            continue
        except (ratelimit.BudgetExhausted, strava.Deauthorized) as exc:
            log.error("stopping: %s", exc)
            failed += 1
            break

        current = activity.get("description") or ""
        updated = desc_mod.splice(current, block, row["description_block"])
        if updated == current:
            skipped += 1
            continue

        log.info("activity %s (%s):\n  %r\n  -> %r",
                 row["id"], row["name"], current[-120:], updated[-120:])
        if args.dry_run:
            changed += 1
            continue

        try:
            cl.update_description(row["id"], updated)
        except Exception as exc:
            log.error("activity %s failed: %s", row["id"], exc)
            failed += 1
            continue

        with db.cursor() as cur:
            cur.execute("update activities set description_block = %s where id = %s",
                        (block or None, row["id"]))
        changed += 1

    log.info("%s: %d changed, %d unchanged, %d failed",
             "dry run" if args.dry_run else "done", changed, skipped, failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
