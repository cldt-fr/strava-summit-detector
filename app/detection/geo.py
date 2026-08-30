"""Geometry helpers.

Everything happens inside a few hundred metres of a summit, so a local
equirectangular projection centred on the point of interest is accurate to
well under a metre — far below GPS noise — and lets us do the whole scan in
vectorised numpy instead of per-point geodesic calls.
"""
from __future__ import annotations

import math

import numpy as np

EARTH_R = 6371008.8


def decode_polyline(encoded: str, precision: int = 5) -> list[tuple[float, float]]:
    """Decode a Google/Strava encoded polyline into [(lat, lon), ...]."""
    coords: list[tuple[float, float]] = []
    index = lat = lon = 0
    factor = 10 ** precision
    length = len(encoded)

    while index < length:
        for is_lat in (True, False):
            result = shift = 0
            while True:
                if index >= length:
                    return coords
                b = ord(encoded[index]) - 63
                index += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            delta = ~(result >> 1) if result & 1 else (result >> 1)
            if is_lat:
                lat += delta
            else:
                lon += delta
        coords.append((lat / factor, lon / factor))
    return coords


def local_frame(lat0: float, lon0: float):
    """Return a function mapping (lat, lon) arrays to metric x/y around a point."""
    mx = EARTH_R * math.cos(math.radians(lat0)) * math.pi / 180.0
    my = EARTH_R * math.pi / 180.0

    def to_xy(lats: np.ndarray, lons: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return (lons - lon0) * mx, (lats - lat0) * my

    return to_xy


def point_to_segments_distance(xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Distance from the origin to each segment of the polyline (xs, ys).

    Distance to *segments*, not vertices: at 1 Hz a fast descent leaves ~15 m
    between samples, and a ridge traverse can cross a summit with no sample
    close enough to it. Returns an array of length len(xs) - 1.
    """
    if len(xs) < 2:
        return np.hypot(xs, ys)

    ax, ay = xs[:-1], ys[:-1]
    bx, by = xs[1:], ys[1:]
    dx, dy = bx - ax, by - ay
    seg_len2 = dx * dx + dy * dy

    # Projection of the origin onto each segment, clamped to [0, 1].
    with np.errstate(divide="ignore", invalid="ignore"):
        t = np.where(seg_len2 > 0, -(ax * dx + ay * dy) / seg_len2, 0.0)
    t = np.clip(np.nan_to_num(t), 0.0, 1.0)

    return np.hypot(ax + t * dx, ay + t * dy)


def bbox(points: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    return min(lats), min(lons), max(lats), max(lons)
