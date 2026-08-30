"""Summit and pass detection.

The rule, deliberately strict: a summit counts when the track passes close
enough, tops out high enough, and stays there. Near misses are still recorded
with confidence='review' — they are the only way to tell a threshold that is
too tight from one that is too loose, and they never enter the logbook or the
Strava description.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np

from app import config, db
from app.detection import geo

log = logging.getLogger(__name__)

T = config.THRESHOLDS


@dataclass
class Track:
    lat: np.ndarray
    lon: np.ndarray
    ele: np.ndarray | None
    t: np.ndarray

    def __len__(self) -> int:
        return len(self.lat)

    @property
    def has_altitude(self) -> bool:
        return self.ele is not None

    def wkt(self) -> str:
        ele = self.ele if self.ele is not None else np.zeros(len(self))
        pts = ",".join(
            f"{lon:.6f} {lat:.6f} {z:.1f}" for lat, lon, z in zip(self.lat, self.lon, ele)
        )
        # PostGIS infers 3D from the third ordinate.
        return f"LINESTRING({pts})"

    def latlon_wkt(self) -> str:
        pts = ",".join(f"{lon:.6f} {lat:.6f}" for lat, lon in zip(self.lat, self.lon))
        return f"LINESTRING({pts})"


@dataclass
class Detection:
    poi_id: int
    poi_name: str
    poi_kind: str
    poi_ele: float
    min_distance_m: float
    alt_delta_m: float | None
    dwell_s: float
    offset_s: int
    confidence: str          # confirmed | review
    reason: str              # why it is not confirmed, empty when it is


def track_from_streams(streams: dict) -> Track | None:
    """Build a Track from Strava's stream payload, or None when unusable."""
    latlng = (streams.get("latlng") or {}).get("data")
    if not latlng or len(latlng) < 2:
        return None

    arr = np.asarray(latlng, dtype=float)
    lat, lon = arr[:, 0], arr[:, 1]
    n = len(lat)

    ele_data = (streams.get("altitude") or {}).get("data")
    ele = np.asarray(ele_data, dtype=float) if ele_data and len(ele_data) == n else None

    t_data = (streams.get("time") or {}).get("data")
    t = np.asarray(t_data, dtype=float) if t_data and len(t_data) == n else np.arange(n, dtype=float)

    return Track(lat=lat, lon=lon, ele=ele, t=t)


def candidate_pois(track: Track, radius_m: float | None = None) -> list[dict]:
    """POIs whose distance to the track is within the widest matching radius.

    Selection runs in PostGIS against the GiST index; the precise per-point
    work then happens in numpy on this short list.
    """
    radius = radius_m if radius_m is not None else T.max_radius_m
    with db.cursor() as cur:
        cur.execute(
            """
            select id, name, kind, ele,
                   st_y(geog::geometry) as lat, st_x(geog::geometry) as lon
            from pois
            where is_active
              and st_dwithin(geog, st_geogfromtext(%s), %s)
            """,
            (f"SRID=4326;{track.latlon_wkt()}", radius),
        )
        return cur.fetchall()


def any_poi_near(points: list[tuple[float, float]], radius_m: float) -> bool:
    """Cheap pre-filter on Strava's summary polyline.

    A flat city run never comes near a summit; answering that from the database
    costs nothing and saves the two API calls the full analysis would need.
    """
    if len(points) < 2:
        return False
    wkt = "LINESTRING(" + ",".join(f"{lon:.5f} {lat:.5f}" for lat, lon in points) + ")"
    with db.cursor() as cur:
        cur.execute(
            "select exists(select 1 from pois where is_active"
            " and st_dwithin(geog, st_geogfromtext(%s), %s))",
            (f"SRID=4326;{wkt}", radius_m),
        )
        return bool(cur.fetchone()["exists"])


def _analyse(track: Track, poi: dict) -> Detection | None:
    to_xy = geo.local_frame(poi["lat"], poi["lon"])
    xs, ys = to_xy(track.lat, track.lon)

    d_points = np.hypot(xs, ys)
    min_dist = float(np.min(geo.point_to_segments_distance(xs, ys)))
    nearest = int(np.argmin(d_points))

    is_peak = poi["kind"] == "peak"
    radius = T.peak_radius_m if is_peak else T.pass_radius_m
    review_radius = radius * T.review_radius_factor

    if min_dist > review_radius:
        return None

    # Time spent inside the radius. Each sample carries the interval that
    # follows it, so a single sample on a fast traverse contributes ~0 s.
    inside = d_points <= radius
    dwell = 0.0
    if inside.any() and len(track) > 1:
        dt = np.diff(track.t, append=track.t[-1])
        dwell = float(np.sum(dt[inside]))

    alt_delta: float | None = None
    if track.has_altitude:
        if is_peak:
            # The track's high point near the summit, not the altitude at the
            # closest sample: GPS wander means the two rarely coincide.
            window = d_points <= max(radius, 30.0)
            alt_ref = float(np.max(track.ele[window])) if window.any() else float(track.ele[nearest])
        else:
            alt_ref = float(track.ele[nearest])
        alt_delta = alt_ref - poi["ele"]

    reasons = []
    if min_dist > radius:
        reasons.append(f"{min_dist:.0f} m du point")
    if alt_delta is None:
        reasons.append("pas de donnee d'altitude")
    elif is_peak:
        if alt_delta < -T.peak_alt_tolerance_m:
            reasons.append(f"{-alt_delta:.0f} m sous le sommet")
        elif alt_delta > T.peak_alt_ceiling_m:
            reasons.append(f"{alt_delta:.0f} m au-dessus du sommet")
    else:
        if abs(alt_delta) > T.pass_alt_tolerance_m:
            reasons.append(f"{abs(alt_delta):.0f} m d'ecart d'altitude")
    # A pass is crossed, not summited: requiring a stop there would reject
    # every legitimate crossing.
    if is_peak and dwell < T.peak_min_dwell_s:
        reasons.append(f"{dwell:.0f} s sur place")

    confidence = "confirmed" if not reasons else "review"
    if confidence == "review":
        # Keep only near misses worth looking at.
        alt_ok = alt_delta is None or abs(alt_delta) <= (
            (T.peak_alt_tolerance_m if is_peak else T.pass_alt_tolerance_m) * T.review_alt_factor
        )
        if not alt_ok:
            return None

    return Detection(
        poi_id=poi["id"],
        poi_name=poi["name"],
        poi_kind=poi["kind"],
        poi_ele=poi["ele"],
        min_distance_m=min_dist,
        alt_delta_m=alt_delta,
        dwell_s=dwell,
        offset_s=int(track.t[nearest]),
        confidence=confidence,
        reason=", ".join(reasons),
    )


def detect(track: Track) -> list[Detection]:
    found: list[Detection] = []
    for poi in candidate_pois(track):
        det = _analyse(track, poi)
        if det is not None:
            found.append(det)
    found.sort(key=lambda d: d.offset_s)
    return found


def reached_at(start: datetime | None, offset_s: int) -> datetime | None:
    return start + timedelta(seconds=offset_s) if start else None
