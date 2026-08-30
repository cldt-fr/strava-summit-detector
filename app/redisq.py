"""A small two-priority, restart-safe Redis queue.

Real-time webhook jobs must never wait behind a multi-hour backfill, so the
worker drains the real-time list first and only then the backfill list.

Jobs are *moved* to a processing list rather than popped: a worker killed
mid-job (a deploy, a reboot, an OOM) would otherwise lose that job silently —
which is exactly how a backfill stops halfway with an empty queue and no error
anywhere. `recover()` puts orphans back at startup.

One processing list is shared by the whole deployment, which assumes a single
worker. Running several would need one list per worker, keyed by hostname.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

import redis

from app import config

log = logging.getLogger(__name__)

REALTIME = "summit:q:realtime"
BACKFILL = "summit:q:backfill"
# Dedupe markers are individual keys with a TTL rather than members of a set:
# a worker killed mid-job would otherwise leak its marker forever and that
# activity could never be queued again. Handlers are idempotent, so a marker
# expiring early only costs a redundant run.
DEDUPE_PREFIX = "summit:q:dedupe:"
DEDUPE_TTL_S = 3600
PROCESSING = "summit:q:processing"

_client: redis.Redis | None = None


def client() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(config.REDIS_URL, decode_responses=True)
    return _client


def enqueue(kind: str, priority: str = "realtime", *, dedupe_key: str | None = None, **payload: Any) -> bool:
    """Push a job. Returns False when an identical job is already queued."""
    key = dedupe_key or f"{kind}:{json.dumps(payload, sort_keys=True)}"
    r = client()
    if not r.set(DEDUPE_PREFIX + key, "1", nx=True, ex=DEDUPE_TTL_S):
        return False
    # The priority is serialised with the job so a recovered orphan goes back
    # to the list it came from instead of being demoted.
    job = {"id": uuid.uuid4().hex, "kind": kind, "dedupe": key, "payload": payload,
           "priority": priority, "enqueued_at": time.time()}
    r.rpush(REALTIME if priority == "realtime" else BACKFILL, json.dumps(job))
    return True


def _claim(raw: str, priority: str) -> dict:
    job = json.loads(raw)
    job.setdefault("priority", priority)
    # Kept so done()/requeue() can remove this exact entry from PROCESSING.
    job["_raw"] = raw
    return job


def pop(timeout_s: int = 5) -> dict | None:
    r = client()
    for key, priority in ((REALTIME, "realtime"), (BACKFILL, "backfill")):
        raw = r.lmove(key, PROCESSING, "LEFT", "RIGHT")
        if raw is not None:
            return _claim(raw, priority)

    # Nothing waiting: block on the real-time list so a webhook is picked up
    # immediately. A backfill job queued meanwhile waits at most timeout_s.
    raw = r.blmove(REALTIME, PROCESSING, timeout_s, "LEFT", "RIGHT")
    return _claim(raw, "realtime") if raw is not None else None


def done(job: dict) -> None:
    r = client()
    r.lrem(PROCESSING, 1, job["_raw"])
    r.delete(DEDUPE_PREFIX + job["dedupe"])


def requeue(job: dict, delay_s: float = 0.0) -> None:
    """Put a job back, keeping its priority. Used when the API budget is spent."""
    if delay_s:
        time.sleep(min(delay_s, 60))
    key = REALTIME if job.get("priority") == "realtime" else BACKFILL
    r = client()
    r.lrem(PROCESSING, 1, job["_raw"])
    # Keep the marker alive for as long as the job stays queued.
    r.expire(DEDUPE_PREFIX + job["dedupe"], DEDUPE_TTL_S)
    r.rpush(key, job["_raw"])


def recover() -> int:
    """Return jobs abandoned by a killed worker to their queue. Call at startup."""
    r = client()
    moved = 0
    while True:
        raw = r.lpop(PROCESSING)
        if raw is None:
            return moved
        try:
            priority = json.loads(raw).get("priority", "backfill")
        except ValueError:
            priority = "backfill"
        r.rpush(REALTIME if priority == "realtime" else BACKFILL, raw)
        moved += 1


def depths() -> dict[str, int]:
    r = client()
    return {"realtime": r.llen(REALTIME), "backfill": r.llen(BACKFILL),
            "processing": r.llen(PROCESSING)}


def take_lock(name: str, ttl_s: int) -> bool:
    """Best-effort single-run lock, so a periodic task fires once per interval."""
    return bool(client().set(f"summit:lock:{name}", "1", nx=True, ex=ttl_s))
