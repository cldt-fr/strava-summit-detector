#!/usr/bin/env python3
"""Add or list athletes on the access allowlist.

    docker compose exec api python scripts/allow.py list
    docker compose exec api python scripts/allow.py add 1234567 --note "un ami"
    docker compose exec api python scripts/allow.py remove 1234567
"""
from __future__ import annotations

import argparse
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import db  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("list")
    add = sub.add_parser("add")
    add.add_argument("athlete_id", type=int)
    add.add_argument("--note", default="")
    rm = sub.add_parser("remove")
    rm.add_argument("athlete_id", type=int)
    args = ap.parse_args()

    with db.cursor() as cur:
        if args.action == "list":
            cur.execute(
                "select a.athlete_id, a.note, u.firstname, u.lastname,"
                " u.deauthorized_at is null as connected"
                " from allowed_athletes a left join users u using (athlete_id)"
                " order by a.added_at")
            for r in cur.fetchall():
                who = f"{r['firstname'] or ''} {r['lastname'] or ''}".strip() or "(pas encore connecté)"
                print(f"{r['athlete_id']:>12}  {who}  {r['note'] or ''}")
        elif args.action == "add":
            cur.execute("insert into allowed_athletes (athlete_id, note) values (%s, %s)"
                        " on conflict (athlete_id) do update set note = excluded.note",
                        (args.athlete_id, args.note))
            print(f"{args.athlete_id} allowed")
        else:
            # Removing the allowance does not delete data: use the dashboard's
            # delete-account button for that.
            cur.execute("delete from allowed_athletes where athlete_id = %s", (args.athlete_id,))
            print(f"{args.athlete_id} removed from the allowlist")
    return 0


if __name__ == "__main__":
    sys.exit(main())
