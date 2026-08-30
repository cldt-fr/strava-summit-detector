"""Configuration, read once from the environment at import time."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    return int(os.getenv(name, default))


def _float(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _ids(name: str) -> set[int]:
    raw = os.getenv(name, "")
    return {int(p) for p in (x.strip() for x in raw.split(",")) if p}


@dataclass(frozen=True)
class Thresholds:
    peak_radius_m: float
    peak_alt_tolerance_m: float
    peak_alt_ceiling_m: float
    peak_min_dwell_s: float
    pass_radius_m: float
    pass_alt_tolerance_m: float
    review_radius_factor: float
    review_alt_factor: float

    @property
    def max_radius_m(self) -> float:
        """Widest distance any rule can match, used for candidate selection."""
        return max(self.peak_radius_m, self.pass_radius_m) * self.review_radius_factor


PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8080").rstrip("/")

STRAVA_CLIENT_ID = os.getenv("STRAVA_CLIENT_ID", "")
STRAVA_CLIENT_SECRET = os.getenv("STRAVA_CLIENT_SECRET", "")
STRAVA_WEBHOOK_VERIFY_TOKEN = os.getenv("STRAVA_WEBHOOK_VERIFY_TOKEN", "change-me")
STRAVA_SCOPES = "read,activity:read_all,activity:write"

ALLOWED_ATHLETE_IDS = _ids("ALLOWED_ATHLETE_IDS")
SESSION_SECRET = os.getenv("SESSION_SECRET", "change-me")

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://summit:summit@db:5432/summit")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

THRESHOLDS = Thresholds(
    peak_radius_m=_float("PEAK_RADIUS_M", 50),
    peak_alt_tolerance_m=_float("PEAK_ALT_TOLERANCE_M", 20),
    peak_alt_ceiling_m=_float("PEAK_ALT_CEILING_M", 80),
    peak_min_dwell_s=_float("PEAK_MIN_DWELL_S", 30),
    pass_radius_m=_float("PASS_RADIUS_M", 40),
    pass_alt_tolerance_m=_float("PASS_ALT_TOLERANCE_M", 30),
    review_radius_factor=_float("REVIEW_RADIUS_FACTOR", 2.0),
    review_alt_factor=_float("REVIEW_ALT_FACTOR", 2.5),
)

# Distance from the *summary* polyline below which an activity is worth
# fetching detailed streams for. Generous: the summary is heavily simplified.
PREFILTER_RADIUS_M = _float("PREFILTER_RADIUS_M", 600)

STRAVA_15MIN_BUDGET = _int("STRAVA_15MIN_BUDGET", 180)
STRAVA_DAILY_BUDGET = _int("STRAVA_DAILY_BUDGET", 1800)
BACKFILL_BUDGET_RATIO = _float("BACKFILL_BUDGET_RATIO", 0.7)

WRITE_DESCRIPTIONS_DEFAULT = _bool("WRITE_DESCRIPTIONS_DEFAULT", True)
CATCHUP_INTERVAL_MIN = _int("CATCHUP_INTERVAL_MIN", 60)
CATCHUP_LOOKBACK_DAYS = _int("CATCHUP_LOOKBACK_DAYS", 7)

OSM_REGIONS = [r.strip() for r in os.getenv("OSM_REGIONS", "europe/alps").split(",") if r.strip()]
OSM_WORK_DIR = os.getenv("OSM_WORK_DIR", "/data")

# Sports where summit detection makes no sense; skipped without spending calls.
IGNORED_SPORT_TYPES = {
    "Swim", "VirtualRide", "VirtualRun", "VirtualRow", "Workout", "WeightTraining",
    "Yoga", "Elliptical", "StairStepper", "Crossfit", "Pilates", "Rowing",
}
