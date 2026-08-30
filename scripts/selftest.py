#!/usr/bin/env python3
"""End-to-end check of the detection path, without touching Strava.

Inserts a synthetic summit and a synthetic track, runs the real engine against
the real database, then cleans up. Run it after deploying, and after any
change to the thresholds or the SQL.

    docker compose exec api python scripts/selftest.py
"""
from __future__ import annotations

import pathlib
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import db  # noqa: E402
from app.detection import engine  # noqa: E402

# Negative OSM ids never collide with real imported data.
SENTINEL = [-9001, -9002]
PEAK = (44.83000, 5.53000, 2341.0)   # somewhere in the Vercors, arbitrary
PASS_ = (44.84000, 5.54000, 1925.0)


def seed() -> None:
    with db.cursor() as cur:
        cur.execute("delete from pois where osm_id = any(%s)", (SENTINEL,))
        cur.execute(
            "insert into pois (osm_type, osm_id, kind, name, ele, geog) values"
            " ('node', %s, 'peak', 'Selftest Peak', %s,"
            "  st_setsrid(st_makepoint(%s, %s), 4326)::geography),"
            " ('node', %s, 'pass', 'Selftest Pass', %s,"
            "  st_setsrid(st_makepoint(%s, %s), 4326)::geography)",
            (SENTINEL[0], PEAK[2], PEAK[1], PEAK[0],
             SENTINEL[1], PASS_[2], PASS_[1], PASS_[0]),
        )


def cleanup() -> None:
    with db.cursor() as cur:
        cur.execute("delete from pois where osm_id = any(%s)", (SENTINEL,))


def make_track(*, over_summit: bool, dwell_s: int, n: int = 120) -> engine.Track:
    """A straight line running over the summit and on through the pass.

    Altitude is derived from the distance to each feature, so the profile tops
    out exactly where the feature is — the way a real ascent does.
    """
    lat = np.linspace(PEAK[0] - 0.004, PASS_[0] + 0.002, n)
    lon = np.linspace(PEAK[1] - 0.004, PASS_[1] + 0.002, n)

    def metres_to(target) -> np.ndarray:
        return np.hypot((lat - target[0]) * 111_320.0,
                        (lon - target[1]) * 111_320.0 * np.cos(np.radians(target[0])))

    slope = 0.35
    peak_top = PEAK[2] - (0.0 if over_summit else 120.0)
    ele = np.maximum(peak_top - slope * metres_to(PEAK),
                     PASS_[2] - slope * metres_to(PASS_))
    ele = np.maximum(ele, 1300.0)

    if dwell_s:
        # Repeat the sample nearest the summit: standing still on the top.
        idx = int(np.argmin(metres_to(PEAK)))
        extra = max(1, dwell_s // 5)
        lat = np.insert(lat, idx, [lat[idx]] * extra)
        lon = np.insert(lon, idx, [lon[idx]] * extra)
        ele = np.insert(ele, idx, [ele[idx]] * extra)

    t = np.arange(len(lat), dtype=float) * 5.0
    return engine.Track(lat=lat, lon=lon, ele=ele, t=t)


def check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{(' — ' + detail) if detail else ''}")
    return ok


def main() -> int:
    print("PostGIS / detection self-test")
    seed()
    failures = 0
    try:
        # 1. A proper ascent: on the summit, high enough, long enough.
        found = {d.poi_name: d for d in engine.detect(make_track(over_summit=True, dwell_s=60))}
        peak = found.get("Selftest Peak")
        failures += not check("summit reached is confirmed",
                              peak is not None and peak.confidence == "confirmed",
                              peak.reason if peak else "not detected at all")
        failures += not check("pass crossed is confirmed",
                              "Selftest Pass" in found
                              and found["Selftest Pass"].confidence == "confirmed",
                              found["Selftest Pass"].reason if "Selftest Pass" in found else "not detected")

        # 2. Passing 120 m below the summit must not count.
        below = {d.poi_name: d for d in engine.detect(make_track(over_summit=False, dwell_s=60))}
        peak_below = below.get("Selftest Peak")
        failures += not check("passing below the summit is not confirmed",
                              peak_below is None or peak_below.confidence == "review",
                              "counted as an ascent" if peak_below and peak_below.confidence == "confirmed" else "")

        # 3. On the summit but never stopping: near miss, not an ascent.
        rushed = {d.poi_name: d for d in engine.detect(make_track(over_summit=True, dwell_s=0, n=40))}
        peak_rushed = rushed.get("Selftest Peak")
        failures += not check("crossing without stopping needs review",
                              peak_rushed is not None and peak_rushed.confidence == "review",
                              peak_rushed.reason if peak_rushed else "not detected")

        # 4. The cheap pre-filter must agree with the full analysis.
        near = engine.any_poi_near([(PEAK[0], PEAK[1]), (PASS_[0], PASS_[1])], 600)
        far = engine.any_poi_near([(48.85, 2.35), (48.86, 2.36)], 600)  # Paris
        failures += not check("pre-filter finds a nearby POI", near)
        failures += not check("pre-filter rejects a flat city run", not far)

        with db.cursor() as cur:
            cur.execute("select count(*) as n from pois where is_active")
            n = cur.fetchone()["n"]
        print(f"\n  {n} active POIs in the database"
              + ("  ← run the importer, detection cannot work without them" if n <= 2 else ""))
    finally:
        cleanup()

    print("\nall good" if not failures else f"\n{failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
