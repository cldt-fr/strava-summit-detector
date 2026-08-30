"""Postgres access: a process-wide pool, plus the migration runner."""
from __future__ import annotations

import logging
import pathlib
import time
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app import config

log = logging.getLogger(__name__)

_pool: ConnectionPool | None = None

MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parent.parent / "migrations"


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            config.DATABASE_URL,
            min_size=1,
            max_size=8,
            kwargs={"row_factory": dict_row},
            open=True,
        )
    return _pool


@contextmanager
def conn():
    """A pooled connection; the transaction commits on clean exit."""
    with pool().connection() as c:
        yield c


@contextmanager
def cursor():
    with conn() as c, c.cursor() as cur:
        yield cur


def wait_for_db(timeout_s: int = 60) -> None:
    deadline = time.time() + timeout_s
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with psycopg.connect(config.DATABASE_URL, connect_timeout=3) as c:
                c.execute("select 1")
            return
        except Exception as exc:  # pragma: no cover - startup path
            last = exc
            time.sleep(1)
    raise RuntimeError(f"database unreachable after {timeout_s}s: {last}")


def migrate() -> None:
    """Apply every unapplied migrations/*.sql, in filename order.

    Deliberately simpler than Alembic: the schema is small and every change is
    a reviewable SQL file.
    """
    wait_for_db()
    with psycopg.connect(config.DATABASE_URL, autocommit=True) as c:
        c.execute(
            "create table if not exists schema_migrations ("
            " filename text primary key, applied_at timestamptz not null default now())"
        )
        applied = {r[0] for r in c.execute("select filename from schema_migrations").fetchall()}

        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in applied:
                continue
            log.info("applying migration %s", path.name)
            sql = path.read_text()
            with c.transaction():
                c.execute(sql)
                c.execute("insert into schema_migrations (filename) values (%s)", (path.name,))


def sync_allowlist() -> None:
    """Mirror ALLOWED_ATHLETE_IDS into the table (additive, never removes)."""
    if not config.ALLOWED_ATHLETE_IDS:
        return
    with cursor() as cur:
        cur.executemany(
            "insert into allowed_athletes (athlete_id, note) values (%s, 'from env')"
            " on conflict (athlete_id) do nothing",
            [(i,) for i in config.ALLOWED_ATHLETE_IDS],
        )


def is_allowed(athlete_id: int) -> bool:
    with cursor() as cur:
        cur.execute("select 1 from allowed_athletes where athlete_id = %s", (athlete_id,))
        return cur.fetchone() is not None
