#!/usr/bin/env python3
"""Import summits and passes from OpenStreetMap into PostGIS.

Regions are processed one at a time — downloaded, parsed, deleted — so peak
disk usage is the size of the largest single extract, not their sum. That makes
the same script usable on a small VPS and on a laptop.

    docker compose run --rm importer
    docker compose run --rm importer python scripts/import_osm.py --regions europe/italy

Set OSM_REGIONS=planet to ingest the whole world (~80 GB transient, hours).
"""
from __future__ import annotations

import argparse
import logging
import os
import pathlib
import re
import sys
import time

import osmium
import psycopg
import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import config  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s")
log = logging.getLogger("import-osm")

GEOFABRIK = "https://download.geofabrik.de/{region}-latest.osm.pbf"
PLANET = "https://planet.openstreetmap.org/pbf/planet-latest.osm.pbf"

# A number, optionally with a unit. Anything else (ranges, prose, feet) is
# rejected: a wrong elevation is worse than a missing summit.
ELE_RE = re.compile(r"^\s*([+-]?\d+(?:[.,]\d+)?)\s*(m|metres|meters)?\s*$", re.I)

BATCH = 2000


def parse_ele(raw: str | None) -> float | None:
    if not raw:
        return None
    m = ELE_RE.match(raw)
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    # Below sea level is legitimate (Dead Sea); above Everest is a typo.
    return value if -450 <= value <= 8900 else None


def classify(tags) -> str | None:
    natural = tags.get("natural")
    if natural == "peak":
        return "peak"
    if natural == "saddle":
        return "pass"
    if tags.get("mountain_pass") == "yes":
        return "pass"
    return None


def download(url: str, dest: pathlib.Path, attempts: int = 4) -> pathlib.Path:
    """Fetch an extract, retrying: Geofabrik hands out transient 502s."""
    if dest.exists() and dest.stat().st_size > 0:
        log.info("reusing existing %s (%.1f GB)", dest.name, dest.stat().st_size / 1e9)
        return dest

    for attempt in range(1, attempts + 1):
        try:
            return _download_once(url, dest)
        except (requests.RequestException, OSError) as exc:
            if attempt == attempts:
                raise
            delay = 15 * attempt
            log.warning("download failed (%s), retry %d/%d in %ds", exc, attempt, attempts - 1, delay)
            time.sleep(delay)
    raise RuntimeError("unreachable")


def _download_once(url: str, dest: pathlib.Path) -> pathlib.Path:
    log.info("downloading %s", url)
    tmp = dest.with_suffix(".part")
    started = time.time()
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        written = 0
        next_log = 100 * 1024 * 1024
        with open(tmp, "wb") as fh:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                fh.write(chunk)
                written += len(chunk)
                if written >= next_log:
                    pct = f" ({100 * written / total:.0f}%)" if total else ""
                    log.info("  %.1f GB%s", written / 1e9, pct)
                    next_log += 100 * 1024 * 1024
    tmp.rename(dest)
    log.info("downloaded %.1f GB in %.0f s", dest.stat().st_size / 1e9, time.time() - started)
    return dest


def extract_pois(path: pathlib.Path):
    """Yield (osm_id, kind, name, ele, lat, lon) for every usable node.

    The key filter runs inside libosmium, in C++: a continental extract holds
    hundreds of millions of nodes and touching each one from Python turns a
    two-minute pass into a twenty-minute one.
    """
    processor = osmium.FileProcessor(str(path), osmium.osm.NODE) \
        .with_filter(osmium.filter.KeyFilter("natural", "mountain_pass"))

    seen = kept = 0
    for obj in processor:
        tags = obj.tags
        kind = classify(tags)
        if kind is None:
            continue

        seen += 1
        if seen % 25000 == 0:
            log.info("  scanned %d candidates, kept %d", seen, kept)

        # Both filters matter: an unnamed point cannot appear in a logbook, and
        # without an elevation the altitude rule — the one that separates a
        # summit from the trail below it — cannot run at all.
        name = tags.get("name")
        if not name:
            continue
        ele = parse_ele(tags.get("ele"))
        if ele is None:
            continue
        if not obj.location.valid():
            continue

        kept += 1
        yield (obj.id, kind, name.strip()[:200], ele, obj.location.lat, obj.location.lon)

    log.info("  %d candidates, %d usable", seen, kept)


def load_region(conn: psycopg.Connection, path: pathlib.Path) -> int:
    total = 0
    batch: list[tuple] = []

    def flush():
        nonlocal total
        if not batch:
            return
        with conn.cursor() as cur:
            cur.executemany(
                """
                insert into pois (osm_type, osm_id, kind, name, ele, geog)
                values ('node', %s, %s, %s, %s, st_setsrid(st_makepoint(%s, %s), 4326)::geography)
                on conflict (osm_type, osm_id) do update set
                    kind = excluded.kind, name = excluded.name,
                    ele = excluded.ele, geog = excluded.geog,
                    imported_at = now()
                """,
                batch,
            )
        conn.commit()
        total += len(batch)
        batch.clear()

    for osm_id, kind, name, ele, lat, lon in extract_pois(path):
        batch.append((osm_id, kind, name, ele, lon, lat))
        if len(batch) >= BATCH:
            flush()
    flush()
    return total


DEDUPE_SQL = """
-- Reset the flags so re-imports converge instead of accumulating.
update pois set is_active = true, inactive_reason = null;

-- OSM often carries the same summit twice: an old node and its remap, or a
-- peak plus its cross/cairn. Same name within 150 m, keep the highest.
with dupes as (
    select b.id
    from pois a
    join pois b
      on a.id <> b.id
     and a.kind = b.kind
     and lower(a.name) = lower(b.name)
     and st_dwithin(a.geog, b.geog, 150)
     and (a.ele > b.ele or (a.ele = b.ele and a.id < b.id))
)
update pois set is_active = false, inactive_reason = 'duplicate'
where id in (select id from dupes);
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--regions", default=",".join(config.OSM_REGIONS),
                    help="comma-separated Geofabrik paths, or 'planet'")
    ap.add_argument("--work-dir", default=config.OSM_WORK_DIR)
    ap.add_argument("--keep", action="store_true", help="do not delete the .pbf afterwards")
    args = ap.parse_args()

    work = pathlib.Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    regions = [r.strip() for r in args.regions.split(",") if r.strip()]

    with psycopg.connect(config.DATABASE_URL) as conn:
        conn.execute("select 1 from pois limit 1")  # fails loudly if unmigrated

        failed: list[str] = []
        for region in regions:
            url = PLANET if region == "planet" else GEOFABRIK.format(region=region)
            dest = work / f"{region.replace('/', '-')}.osm.pbf"
            log.info("=== %s ===", region)
            try:
                path = download(url, dest)
                count = load_region(conn, path)
                log.info("%s: %d POIs loaded", region, count)
            except Exception as exc:
                # One unreachable extract must not throw away the regions that
                # did load, nor skip the deduplication pass below.
                log.error("%s failed: %s", region, exc)
                failed.append(region)
            finally:
                if not args.keep and dest.exists():
                    size = dest.stat().st_size
                    dest.unlink()
                    log.info("removed %s (%.1f GB freed)", dest.name, size / 1e9)

        log.info("deduplicating")
        conn.execute(DEDUPE_SQL)
        conn.commit()

        with conn.cursor() as cur:
            cur.execute("select kind, count(*) from pois where is_active group by kind")
            for kind, n in cur.fetchall():
                log.info("active %s: %d", "summits" if kind == "peak" else "passes", n)
            cur.execute("select count(*) from pois where not is_active")
            log.info("filtered out as duplicates: %d", cur.fetchone()[0])

    log.info("next step: activities previously set aside as 'no POI near track' are "
             "not revisited automatically. Run:")
    log.info("  docker compose exec worker python scripts/rescan.py")

    if failed:
        log.error("regions that failed: %s — rerun with --regions %s",
                  ", ".join(failed), ",".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
