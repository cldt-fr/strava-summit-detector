"""Job handlers. Every unit of work the worker can execute lives here."""
from __future__ import annotations

import datetime as dt
import logging

from app import config, db, redisq
from app.detection import description as desc_mod
from app.detection import engine, geo
from app.strava import client as strava
from app.strava import ratelimit

log = logging.getLogger(__name__)

# psycopg3 has no tuple adaptation for IN; a list with = any()/<> all() is the idiom.
MANUAL_VERDICTS = ["accepted", "rejected"]


# --------------------------------------------------------------------------
# enqueue helpers
# --------------------------------------------------------------------------
def enqueue_activity(athlete_id: int, activity_id: int, priority: str = "realtime",
                     aspect: str | None = None) -> bool:
    return redisq.enqueue(
        "activity", priority,
        dedupe_key=f"activity:{activity_id}",
        athlete_id=athlete_id, activity_id=activity_id, aspect=aspect,
    )


def backfill_job(athlete_id: int) -> dict:
    """Job spec for the next page of an athlete's history."""
    return {"kind": "backfill_page", "priority": "backfill",
            "dedupe_key": f"backfill:{athlete_id}", "payload": {"athlete_id": athlete_id}}


def enqueue_backfill(athlete_id: int) -> bool:
    job = backfill_job(athlete_id)
    return redisq.enqueue(job["kind"], job["priority"],
                          dedupe_key=job["dedupe_key"], **job["payload"])


# --------------------------------------------------------------------------
# activity processing
# --------------------------------------------------------------------------
def _parse_start(activity: dict) -> dt.datetime | None:
    raw = activity.get("start_date")
    if not raw:
        return None
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _record_activity(athlete_id: int, activity: dict, status: str, detail: str = "") -> None:
    with db.cursor() as cur:
        cur.execute(
            """
            insert into activities (id, athlete_id, name, sport_type, start_date,
                                    distance_m, elev_gain_m, polyline, status,
                                    status_detail, processed_at)
            values (%(id)s, %(athlete)s, %(name)s, %(sport)s, %(start)s, %(dist)s,
                    %(gain)s, %(poly)s, %(status)s, %(detail)s, now())
            on conflict (id) do update set
                name = excluded.name,
                sport_type = excluded.sport_type,
                start_date = excluded.start_date,
                distance_m = excluded.distance_m,
                elev_gain_m = excluded.elev_gain_m,
                polyline = coalesce(excluded.polyline, activities.polyline),
                status = excluded.status,
                status_detail = excluded.status_detail,
                processed_at = now()
            """,
            {
                "id": activity["id"],
                "athlete": athlete_id,
                "name": activity.get("name"),
                "sport": activity.get("sport_type") or activity.get("type"),
                "start": _parse_start(activity),
                "dist": activity.get("distance"),
                "gain": activity.get("total_elevation_gain"),
                "poly": (activity.get("map") or {}).get("summary_polyline"),
                "status": status,
                "detail": detail[:500],
            },
        )


def _store_track(activity_id: int, track: engine.Track) -> None:
    with db.cursor() as cur:
        cur.execute(
            """
            insert into activity_tracks (activity_id, geom, times, has_altitude)
            values (%s, st_geomfromtext(%s, 4326), %s, %s)
            on conflict (activity_id) do update set
                geom = excluded.geom, times = excluded.times,
                has_altitude = excluded.has_altitude
            """,
            (activity_id, track.wkt(), [int(x) for x in track.t], track.has_altitude),
        )


def _save_detections(athlete_id: int, activity_id: int, start: dt.datetime | None,
                     detections: list[engine.Detection]) -> None:
    """Replace the automatic rows for this activity; manual verdicts survive."""
    with db.cursor() as cur:
        cur.execute(
            "delete from ascents where activity_id = %s and verdict <> all(%s)",
            (activity_id, MANUAL_VERDICTS),
        )
        for d in detections:
            cur.execute(
                """
                insert into ascents (athlete_id, poi_id, activity_id, reached_at,
                                     min_distance_m, alt_delta_m, dwell_s, confidence)
                values (%s, %s, %s, %s, %s, %s, %s, %s)
                on conflict (activity_id, poi_id) do nothing
                """,
                (athlete_id, d.poi_id, activity_id, engine.reached_at(start, d.offset_s),
                 d.min_distance_m, d.alt_delta_m, d.dwell_s, d.confidence),
            )


def _logbook_rows(activity_id: int) -> list[dict]:
    """Ascents that count: confirmed and not manually rejected, or accepted."""
    with db.cursor() as cur:
        cur.execute(
            """
            select p.name, p.ele, p.kind
            from ascents a join pois p on p.id = a.poi_id
            where a.activity_id = %s
              and a.verdict <> 'rejected'
              and (a.confidence = 'confirmed' or a.verdict = 'accepted')
            order by a.reached_at nulls last, p.ele desc
            """,
            (activity_id,),
        )
        return cur.fetchall()


def _sync_description(cl: strava.Client, activity: dict, rows: list[dict]) -> None:
    block = desc_mod.render_block(rows)
    current = activity.get("description") or ""
    # The block we last wrote is the final fallback for locating our own text.
    with db.cursor() as cur:
        cur.execute("select description_block from activities where id = %s", (activity["id"],))
        row = cur.fetchone()
    previous = row["description_block"] if row else None
    updated = desc_mod.splice(current, block, previous)
    if updated == current:
        return
    cl.update_description(activity["id"], updated)
    with db.cursor() as cur:
        cur.execute(
            "update activities set description_block = %s where id = %s",
            (block or None, activity["id"]),
        )
    log.info("activity %s description updated (%d entries)", activity["id"], len(rows))


def _apply_mute_rule(cl: strava.Client, athlete_id: int, activity: dict) -> None:
    """Mute a freshly created activity when its sport type says so.

    Runs before the sport-type filter below, because the types worth muting —
    weight training, indoor rowing — are exactly the ones detection ignores.
    """
    sport = activity.get("sport_type") or activity.get("type") or ""
    if not sport:
        return

    with db.cursor() as cur:
        cur.execute("select 1 from mute_rules where athlete_id = %s and sport_type = %s",
                    (athlete_id, sport))
        if cur.fetchone() is None:
            return
        cur.execute("select muted_at from activities where id = %s", (activity["id"],))
        row = cur.fetchone()

    # Applied once and only once: re-muting would silently reverse a manual
    # unmute, and the athlete would have no idea what kept changing it back.
    if row and row["muted_at"] is not None:
        return
    if activity.get("hide_from_home"):
        already = True
    else:
        cl.mute(activity["id"])
        already = False

    with db.cursor() as cur:
        cur.execute("update activities set muted_at = now() where id = %s", (activity["id"],))
    log.info("activity %s (%s) %s", activity["id"], sport,
             "was already muted" if already else "muted by rule")


def handle_activity(athlete_id: int, activity_id: int, priority: str = "realtime",
                    aspect: str | None = None) -> None:
    user = strava.get_user(athlete_id)
    if not user or user["deauthorized_at"]:
        log.info("skipping activity %s: athlete %s not connected", activity_id, athlete_id)
        return

    cl = strava.Client(user, priority=priority)
    try:
        activity = cl.get_activity(activity_id)
    except strava.NotFound:
        log.info("activity %s gone", activity_id)
        handle_activity_deleted(athlete_id, activity_id)
        return

    sport = activity.get("sport_type") or activity.get("type") or ""

    if aspect == "create":
        # The row must exist before the rule can record that it fired.
        _record_activity(athlete_id, activity, "pending", "")
        try:
            _apply_mute_rule(cl, athlete_id, activity)
        except strava.StravaError as exc:
            # A failed mute must not cost us the summit detection.
            log.warning("could not mute activity %s: %s", activity_id, exc)

    if sport in config.IGNORED_SPORT_TYPES:
        _record_activity(athlete_id, activity, "skipped", f"sport {sport}")
        return
    if activity.get("manual") or not (activity.get("map") or {}).get("summary_polyline"):
        _record_activity(athlete_id, activity, "skipped", "no GPS track")
        return

    summary = geo.decode_polyline(activity["map"]["summary_polyline"])
    if not engine.any_poi_near(summary, config.PREFILTER_RADIUS_M):
        # The two calls we just avoided are the whole point of this check.
        _record_activity(athlete_id, activity, "done", "no POI near track")
        _save_detections(athlete_id, activity_id, _parse_start(activity), [])
        return

    _record_activity(athlete_id, activity, "pending", "")
    streams = cl.get_streams(activity_id)
    track = engine.track_from_streams(streams)
    if track is None:
        _record_activity(athlete_id, activity, "skipped", "empty latlng stream")
        return

    _store_track(activity_id, track)
    detections = engine.detect(track)
    _save_detections(athlete_id, activity_id, _parse_start(activity), detections)

    confirmed = [d for d in detections if d.confidence == "confirmed"]
    detail = f"{len(confirmed)} confirmed, {len(detections) - len(confirmed)} to review"
    _record_activity(athlete_id, activity, "done", detail)

    if user["write_descriptions"]:
        _sync_description(cl, activity, _logbook_rows(activity_id))
    log.info("activity %s processed: %s", activity_id, detail)


def handle_reprocess(activity_id: int) -> None:
    """Re-run detection from the stored track. Costs zero Strava calls.

    This is what makes the thresholds tunable: change them, re-run everything,
    compare — without touching the API budget.
    """
    import numpy as np

    with db.cursor() as cur:
        cur.execute(
            """
            select a.athlete_id, a.start_date,
                   st_asgeojson(t.geom) as gj, t.times, t.has_altitude
            from activities a join activity_tracks t on t.activity_id = a.id
            where a.id = %s
            """,
            (activity_id,),
        )
        row = cur.fetchone()
    if not row:
        log.info("no stored track for activity %s", activity_id)
        return

    import json

    coords = json.loads(row["gj"])["coordinates"]
    arr = np.asarray(coords, dtype=float)
    track = engine.Track(
        lat=arr[:, 1], lon=arr[:, 0],
        ele=arr[:, 2] if row["has_altitude"] and arr.shape[1] > 2 else None,
        t=np.asarray(row["times"], dtype=float),
    )
    detections = engine.detect(track)
    _save_detections(row["athlete_id"], activity_id, row["start_date"], detections)
    log.info("activity %s re-analysed: %d detections", activity_id, len(detections))


def handle_resync_description(activity_id: int) -> None:
    """Push the current logbook for one activity into its Strava description.

    Queued after a manual accept/reject: the description must reflect the
    decision, not what detection alone concluded.
    """
    with db.cursor() as cur:
        cur.execute("select athlete_id from activities where id = %s", (activity_id,))
        row = cur.fetchone()
    if not row:
        return

    user = strava.get_user(row["athlete_id"])
    if not user or user["deauthorized_at"] or not user["write_descriptions"]:
        return

    cl = strava.Client(user, priority="realtime")
    try:
        activity = cl.get_activity(activity_id)
    except strava.NotFound:
        return
    _sync_description(cl, activity, _logbook_rows(activity_id))


def handle_activity_deleted(athlete_id: int, activity_id: int) -> None:
    with db.cursor() as cur:
        cur.execute("delete from activities where id = %s and athlete_id = %s",
                    (activity_id, athlete_id))


def handle_deauthorize(athlete_id: int) -> None:
    strava.mark_deauthorized(athlete_id)


# --------------------------------------------------------------------------
# backfill
# --------------------------------------------------------------------------
def handle_backfill_page(athlete_id: int) -> dict | None:
    """Fetch one page of history, enqueue the interesting activities, repeat.

    One page at a time, re-queued at the tail: several athletes backfilling at
    once interleave instead of one blocking the others for hours.

    Returns the follow-up job instead of queueing it directly: this job still
    holds its own dedupe marker while it runs, so enqueueing the next page from
    here would be silently swallowed as a duplicate. The worker queues it once
    this job is marked done.
    """
    user = strava.get_user(athlete_id)
    if not user or user["deauthorized_at"]:
        return

    cl = strava.Client(user, priority="backfill")
    before = user["backfill_cursor"]
    activities = cl.list_activities(before=before, per_page=100)

    if not activities:
        with db.cursor() as cur:
            cur.execute("update users set backfill_state = 'done' where athlete_id = %s",
                        (athlete_id,))
        log.info("backfill complete for athlete %s", athlete_id)
        return None

    oldest = before or 0
    queued = 0
    for act in activities:
        start = _parse_start(act)
        if start:
            epoch = int(start.timestamp())
            oldest = epoch if oldest == 0 else min(oldest, epoch)

        sport = act.get("sport_type") or act.get("type") or ""
        poly = (act.get("map") or {}).get("summary_polyline")
        if sport in config.IGNORED_SPORT_TYPES or act.get("manual") or not poly:
            _record_activity(athlete_id, act, "skipped", "no GPS track or ignored sport")
            continue

        # Pre-filtering here, from the summary polyline the listing already gave
        # us, is what keeps a full-history backfill inside the daily budget.
        if not engine.any_poi_near(geo.decode_polyline(poly), config.PREFILTER_RADIUS_M):
            _record_activity(athlete_id, act, "done", "no POI near track")
            continue

        if enqueue_activity(athlete_id, act["id"], priority="backfill"):
            queued += 1

    with db.cursor() as cur:
        cur.execute(
            "update users set backfill_state = 'running', backfill_cursor = %s,"
            " backfill_seen = backfill_seen + %s where athlete_id = %s",
            (oldest, len(activities), athlete_id),
        )
    log.info("backfill athlete %s: page of %d, %d queued for analysis",
             athlete_id, len(activities), queued)
    return backfill_job(athlete_id)


# --------------------------------------------------------------------------
# catch-up sweep
# --------------------------------------------------------------------------
def handle_catchup() -> None:
    """Recover activities whose webhook we missed (VPS down, Strava hiccup).

    Strava never replays events, so without this a restart silently loses
    everything that happened while we were offline.
    """
    after = int((dt.datetime.now(dt.UTC) - dt.timedelta(days=config.CATCHUP_LOOKBACK_DAYS)).timestamp())
    with db.cursor() as cur:
        cur.execute("select athlete_id from users where deauthorized_at is null")
        athletes = [r["athlete_id"] for r in cur.fetchall()]

    for athlete_id in athletes:
        user = strava.get_user(athlete_id)
        if not user:
            continue
        try:
            recent = strava.Client(user, priority="backfill").list_activities(after=after, per_page=100)
        except (strava.Deauthorized, ratelimit.BudgetExhausted) as exc:
            log.warning("catch-up skipped for %s: %s", athlete_id, exc)
            continue

        ids = [a["id"] for a in recent]
        if not ids:
            continue
        with db.cursor() as cur:
            cur.execute(
                "select id from activities where athlete_id = %s and id = any(%s)"
                " and status in ('done', 'skipped')",
                (athlete_id, ids),
            )
            known = {r["id"] for r in cur.fetchall()}

        missed = [i for i in ids if i not in known]
        for activity_id in missed:
            enqueue_activity(athlete_id, activity_id, priority="backfill")
        if missed:
            log.info("catch-up: %d missed activities for athlete %s", len(missed), athlete_id)


# A handler may return a follow-up job spec; the worker queues it after
# marking the current job done, so the dedupe marker is already released.
HANDLERS = {
    "activity": lambda p, priority: handle_activity(
        p["athlete_id"], p["activity_id"], priority, p.get("aspect")),
    "activity_deleted": lambda p, priority: handle_activity_deleted(p["athlete_id"], p["activity_id"]),
    "deauthorize": lambda p, priority: handle_deauthorize(p["athlete_id"]),
    "backfill_page": lambda p, priority: handle_backfill_page(p["athlete_id"]),
    "reprocess": lambda p, priority: handle_reprocess(p["activity_id"]),
    "resync_description": lambda p, priority: handle_resync_description(p["activity_id"]),
    "catchup": lambda p, priority: handle_catchup(),
}
