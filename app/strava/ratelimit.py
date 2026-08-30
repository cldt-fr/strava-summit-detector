"""Application-wide Strava API budget.

Strava's limits are per *application*, not per athlete, so every worker shares
one counter in Redis. Backfill jobs are additionally capped at a fraction of
the daily budget: a new athlete's history can never starve the real-time
webhook path.
"""
from __future__ import annotations

import logging
import time

from app import config, redisq

log = logging.getLogger(__name__)


class BudgetExhausted(Exception):
    """Raised when no call may be made right now. Carries a retry delay."""

    def __init__(self, retry_after_s: float, scope: str):
        super().__init__(f"strava budget exhausted ({scope}), retry in {retry_after_s:.0f}s")
        self.retry_after_s = retry_after_s
        self.scope = scope


def _keys() -> tuple[str, str]:
    now = int(time.time())
    return (f"summit:rl:15m:{now // 900}", f"summit:rl:day:{now // 86400}")


def usage() -> dict[str, int]:
    short_key, day_key = _keys()
    r = redisq.client()
    short, day = r.mget(short_key, day_key)
    return {"short": int(short or 0), "daily": int(day or 0),
            "short_limit": config.STRAVA_15MIN_BUDGET, "daily_limit": config.STRAVA_DAILY_BUDGET}


def reserve(n: int = 1, priority: str = "realtime") -> None:
    """Reserve n calls or raise BudgetExhausted."""
    short_key, day_key = _keys()
    r = redisq.client()
    short = int(r.get(short_key) or 0)
    day = int(r.get(day_key) or 0)

    daily_cap = config.STRAVA_DAILY_BUDGET
    short_cap = config.STRAVA_15MIN_BUDGET
    if priority == "backfill":
        daily_cap = int(daily_cap * config.BACKFILL_BUDGET_RATIO)
        short_cap = int(short_cap * config.BACKFILL_BUDGET_RATIO)

    now = time.time()
    if short + n > short_cap:
        raise BudgetExhausted(900 - (now % 900) + 1, "15min")
    if day + n > daily_cap:
        raise BudgetExhausted(86400 - (now % 86400) + 1, "daily")

    pipe = r.pipeline()
    pipe.incrby(short_key, n)
    pipe.expire(short_key, 1000)
    pipe.incrby(day_key, n)
    pipe.expire(day_key, 90000)
    pipe.execute()


def sync_from_headers(headers) -> None:
    """Trust Strava's own counters over ours.

    `X-RateLimit-Usage: <15min>,<daily>` reflects calls made by every instance
    of the app, including any made outside this process.
    """
    raw = headers.get("X-RateLimit-Usage")
    if not raw:
        return
    try:
        short_used, day_used = (int(x) for x in raw.split(",")[:2])
    except ValueError:
        return
    short_key, day_key = _keys()
    r = redisq.client()
    # Only ever ratchet upwards: our own counter may include in-flight calls.
    for key, value, ttl in ((short_key, short_used, 1000), (day_key, day_used, 90000)):
        if value > int(r.get(key) or 0):
            r.set(key, value, ex=ttl)
