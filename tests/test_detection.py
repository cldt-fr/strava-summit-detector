"""Unit tests for the parts that need no database.

    python -m pytest tests -q     (or: python tests/test_detection.py)
"""
from __future__ import annotations

import math
import pathlib
import sys

import numpy as np

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from app.detection import description as desc  # noqa: E402
from app.detection import geo  # noqa: E402


def test_polyline_roundtrip():
    # Reference string from Google's polyline documentation.
    pts = geo.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
    assert len(pts) == 3
    assert abs(pts[0][0] - 38.5) < 1e-6 and abs(pts[0][1] + 120.2) < 1e-6
    assert abs(pts[2][0] - 43.252) < 1e-6


def test_segment_distance_beats_vertex_distance():
    """A summit crossed between two samples must still be found.

    Two points 200 m apart straddling the summit: the nearest *vertex* is 100 m
    away, the nearest *segment* passes right over it.
    """
    to_xy = geo.local_frame(45.0, 6.0)
    lats = np.array([45.0, 45.0])
    lons = np.array([6.0 - 0.00127, 6.0 + 0.00127])  # ~100 m either side
    xs, ys = to_xy(lats, lons)

    vertex_dist = float(np.min(np.hypot(xs, ys)))
    segment_dist = float(np.min(geo.point_to_segments_distance(xs, ys)))

    assert vertex_dist > 90, vertex_dist
    assert segment_dist < 1, segment_dist


def test_local_frame_is_metric():
    to_xy = geo.local_frame(45.0, 6.0)
    x, y = to_xy(np.array([45.001]), np.array([6.0]))
    assert abs(float(y[0]) - 111.19) < 0.5   # 0.001 degree of latitude
    assert abs(float(x[0])) < 1e-6


def test_description_splice_preserves_user_text():
    original = "Belle sortie avec Marie.\nGros vent au sommet."
    block = "⛰️ Grand Veymont 2341 m"
    once = desc.splice(original, block)

    # A single newline between the athlete's text and ours, nothing visible.
    assert once == f"{original}\n{desc.MARKER}{block}"

    # A second run must replace, never stack.
    twice = desc.splice(once, "⛰️ Grand Veymont 2341 m · Pas de la Ville 1925 m")
    assert twice.count(desc.MARKER) == 1
    assert twice.startswith(original)

    # An athlete editing their own text keeps that edit.
    edited = twice.replace("Belle sortie", "Superbe sortie")
    again = desc.splice(edited, block)
    assert again.startswith("Superbe sortie avec Marie.")
    assert again.count(desc.MARKER) == 1


def test_description_replaces_legacy_separator_block():
    """Descriptions written before the invisible marker must be migrated."""
    legacy = f"Sortie du dimanche\n\n{desc.LEGACY_SEPARATOR}\n⛰ Vieux Bloc 1000 m"
    out = desc.splice(legacy, "⛰️ Nouveau Bloc 1000 m")
    assert desc.LEGACY_SEPARATOR not in out
    assert out == f"Sortie du dimanche\n{desc.MARKER}⛰️ Nouveau Bloc 1000 m"


def test_description_falls_back_to_previous_block():
    """If the marker is ever stripped, the stored block still locates ours."""
    block = "⛰️ Grand Veymont 2341 m"
    stripped = f"Ma sortie\n{block}"          # marker gone
    out = desc.splice(stripped, "⛰️ Autre 900 m", previous=block)
    assert out == f"Ma sortie\n{desc.MARKER}⛰️ Autre 900 m"


def test_description_removal_when_nothing_found():
    with_block = desc.splice("Sortie du dimanche", "⛰️ X 1000 m")
    assert desc.splice(with_block, "") == "Sortie du dimanche"


def test_description_on_empty_description():
    out = desc.splice("", "⛰️ X 1000 m")
    assert out == f"{desc.MARKER}⛰️ X 1000 m"
    assert desc.extract(out) == "⛰️ X 1000 m"


def test_render_block_is_one_line_in_order():
    rows = [
        {"name": "Grand Veymont", "ele": 2341.0, "kind": "peak"},
        {"name": "Pas de la Ville", "ele": 1925.0, "kind": "pass"},
    ]
    block = desc.render_block(rows)
    assert block == f"{desc.ICON} Grand Veymont 2341 m · Pas de la Ville 1925 m"
    assert "\n" not in block
    assert desc.render_block([]) == ""


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok   {name}")
            except AssertionError as exc:
                failures += 1
                print(f"  FAIL {name}: {exc}")
    print("all good" if not failures else f"{failures} failure(s)")
    sys.exit(1 if failures else 0)
