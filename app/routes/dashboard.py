"""The logbook UI: map, summits, activities, settings."""
from __future__ import annotations

import json

import numpy as np
from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app import config, db, redisq, security, tasks
from app.strava import ratelimit
from app.templating import templates

router = APIRouter()


def current_user(request: Request) -> dict | None:
    athlete_id = security.read_session(request.cookies.get(security.COOKIE))
    if athlete_id is None:
        return None
    with db.cursor() as cur:
        cur.execute("select * from users where athlete_id = %s", (athlete_id,))
        return cur.fetchone()


def _redirect_login() -> RedirectResponse:
    return RedirectResponse("/login", status_code=302)


# --------------------------------------------------------------------------
@router.get("/")
def home(request: Request):
    user = current_user(request)
    if not user:
        return _redirect_login()

    aid = user["athlete_id"]
    with db.cursor() as cur:
        cur.execute(
            """
            select
              count(*) filter (where p.kind = 'peak')                as ascents_peaks,
              count(*) filter (where p.kind = 'pass')                as ascents_passes,
              count(distinct p.id) filter (where p.kind = 'peak')    as unique_peaks,
              count(distinct p.id) filter (where p.kind = 'pass')    as unique_passes,
              max(p.ele)                                             as highest
            from ascents a join pois p on p.id = a.poi_id
            where a.athlete_id = %s and a.verdict <> 'rejected'
              and (a.confidence = 'confirmed' or a.verdict = 'accepted')
            """,
            (aid,),
        )
        stats = cur.fetchone()

        cur.execute(
            "select p.name, p.ele from ascents a join pois p on p.id = a.poi_id"
            " where a.athlete_id = %s and a.verdict <> 'rejected'"
            " and (a.confidence = 'confirmed' or a.verdict = 'accepted')"
            " order by p.ele desc limit 1",
            (aid,),
        )
        highest = cur.fetchone()

        cur.execute(
            "select count(*) as n from ascents where athlete_id = %s"
            " and confidence = 'review' and verdict = 'auto'",
            (aid,),
        )
        review_count = cur.fetchone()["n"]

        cur.execute(
            "select id, name, sport_type, start_date, distance_m, elev_gain_m, status,"
            " (select count(*) from ascents s where s.activity_id = activities.id"
            "   and s.verdict <> 'rejected'"
            "   and (s.confidence = 'confirmed' or s.verdict = 'accepted')) as summits"
            " from activities where athlete_id = %s"
            " order by start_date desc nulls last limit 12",
            (aid,),
        )
        recent = cur.fetchall()

    return templates.TemplateResponse(request, "home.html", {
        "user": user, "stats": stats, "highest": highest,
        "review_count": review_count, "recent": recent,
        "queue": redisq.depths(), "budget": ratelimit.usage(),
    })


@router.get("/summits")
def summits(request: Request, kind: str = "peak"):
    user = current_user(request)
    if not user:
        return _redirect_login()
    kind = kind if kind in ("peak", "pass") else "peak"

    with db.cursor() as cur:
        cur.execute(
            """
            select p.id, p.name, p.ele, p.kind,
                   count(*) as times,
                   min(a.reached_at) as first_at,
                   max(a.reached_at) as last_at
            from ascents a join pois p on p.id = a.poi_id
            where a.athlete_id = %s and p.kind = %s and a.verdict <> 'rejected'
              and (a.confidence = 'confirmed' or a.verdict = 'accepted')
            group by p.id, p.name, p.ele, p.kind
            order by p.ele desc
            """,
            (user["athlete_id"], kind),
        )
        rows = cur.fetchall()
    return templates.TemplateResponse(request, "summits.html",
                                      {"user": user, "rows": rows, "kind": kind})


@router.get("/activities")
def activities(request: Request, page: int = 1):
    user = current_user(request)
    if not user:
        return _redirect_login()
    page = max(1, page)
    per_page = 50

    with db.cursor() as cur:
        cur.execute(
            "select id, name, sport_type, start_date, distance_m, elev_gain_m, status,"
            " status_detail,"
            " (select count(*) from ascents s where s.activity_id = activities.id"
            "   and s.verdict <> 'rejected'"
            "   and (s.confidence = 'confirmed' or s.verdict = 'accepted')) as summits"
            " from activities where athlete_id = %s"
            " order by start_date desc nulls last limit %s offset %s",
            (user["athlete_id"], per_page, (page - 1) * per_page),
        )
        rows = cur.fetchall()
    return templates.TemplateResponse(request, "activities.html",
                                      {"user": user, "rows": rows, "page": page,
                                       "has_next": len(rows) == per_page})


@router.get("/activities/{activity_id}")
def activity_detail(request: Request, activity_id: int):
    user = current_user(request)
    if not user:
        return _redirect_login()

    with db.cursor() as cur:
        cur.execute("select * from activities where id = %s and athlete_id = %s",
                    (activity_id, user["athlete_id"]))
        activity = cur.fetchone()
        if not activity:
            return templates.TemplateResponse(
                request, "error.html",
                {"title": "Introuvable", "message": "Cette activité n'existe pas."},
                status_code=404)

        cur.execute(
            """
            select a.id, a.min_distance_m, a.alt_delta_m, a.dwell_s, a.confidence,
                   a.verdict, a.reached_at, p.name, p.ele, p.kind,
                   st_y(p.geog::geometry) as lat, st_x(p.geog::geometry) as lon
            from ascents a join pois p on p.id = a.poi_id
            where a.activity_id = %s
            order by a.reached_at nulls last
            """,
            (activity_id,),
        )
        detections = cur.fetchall()

    # The logbook rule, applied once here so the template stays declarative.
    kept = [d for d in detections
            if d["verdict"] == "accepted"
            or (d["confidence"] == "confirmed" and d["verdict"] != "rejected")]
    review = [d for d in detections if d not in kept]

    return templates.TemplateResponse(request, "activity.html", {
        "user": user, "activity": activity, "kept": kept, "review": review,
        "thresholds": config.THRESHOLDS,
    })


@router.post("/ascents/{ascent_id}/verdict")
def set_verdict(request: Request, ascent_id: int, verdict: str = Form(...)):
    user = current_user(request)
    if not user:
        return _redirect_login()
    if verdict not in ("accepted", "rejected", "auto"):
        return JSONResponse({"error": "bad verdict"}, status_code=400)

    with db.cursor() as cur:
        cur.execute(
            "update ascents set verdict = %s where id = %s and athlete_id = %s"
            " returning activity_id",
            (verdict, ascent_id, user["athlete_id"]),
        )
        row = cur.fetchone()
    if not row:
        return JSONResponse({"error": "not found"}, status_code=404)
    redisq.enqueue("resync_description", "realtime",
                   dedupe_key=f"resync:{row['activity_id']}",
                   activity_id=row["activity_id"])
    return RedirectResponse(f"/activities/{row['activity_id']}", status_code=303)


# --------------------------------------------------------------------------
# Arbitration of borderline detections
# --------------------------------------------------------------------------
@router.get("/review")
def review(request: Request):
    """Every near miss still awaiting a decision, newest activity first."""
    user = current_user(request)
    if not user:
        return _redirect_login()

    with db.cursor() as cur:
        cur.execute(
            """
            select a.id, a.min_distance_m, a.alt_delta_m, a.dwell_s, a.reached_at,
                   p.name, p.ele, p.kind,
                   act.id as activity_id, act.name as activity_name,
                   act.sport_type, act.start_date
            from ascents a
            join pois p on p.id = a.poi_id
            join activities act on act.id = a.activity_id
            where a.athlete_id = %s and a.confidence = 'review' and a.verdict = 'auto'
            order by act.start_date desc nulls last, a.reached_at
            """,
            (user["athlete_id"],),
        )
        rows = cur.fetchall()

    return templates.TemplateResponse(request, "review.html", {
        "user": user, "rows": rows, "thresholds": config.THRESHOLDS,
    })


@router.get("/api/activities/{activity_id}/track")
def activity_track(request: Request, activity_id: int):
    """Track and detections for the verification modal.

    Parallel arrays rather than a list of objects: a 5 000-point track is a
    third of the payload this way, and the profile chart wants columns anyway.
    """
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    with db.cursor() as cur:
        cur.execute(
            """
            select act.name, act.sport_type, act.start_date,
                   st_asgeojson(t.geom) as gj, t.times, t.has_altitude
            from activities act
            join activity_tracks t on t.activity_id = act.id
            where act.id = %s and act.athlete_id = %s
            """,
            (activity_id, user["athlete_id"]),
        )
        row = cur.fetchone()
        if not row:
            return JSONResponse({"error": "no stored track"}, status_code=404)

        cur.execute(
            """
            select a.id, a.min_distance_m, a.alt_delta_m, a.dwell_s, a.confidence,
                   a.verdict, p.name, p.ele, p.kind,
                   st_y(p.geog::geometry) as lat, st_x(p.geog::geometry) as lon
            from ascents a join pois p on p.id = a.poi_id
            where a.activity_id = %s
            order by a.reached_at nulls last
            """,
            (activity_id,),
        )
        detections = cur.fetchall()

    coords = np.asarray(json.loads(row["gj"])["coordinates"], dtype=float)
    lon, lat = coords[:, 0], coords[:, 1]
    ele = coords[:, 2] if row["has_altitude"] and coords.shape[1] > 2 else np.zeros(len(lon))

    # Cumulative ground distance, for the profile's x axis.
    mid = np.radians(float(np.mean(lat)))
    dx = np.diff(lon) * 111_320.0 * np.cos(mid)
    dy = np.diff(lat) * 110_540.0
    dist = np.concatenate([[0.0], np.cumsum(np.hypot(dx, dy))])

    out_detections = []
    for d in detections:
        # Index of the closest sample: where the profile marker goes.
        px = (lon - d["lon"]) * 111_320.0 * np.cos(np.radians(d["lat"]))
        py = (lat - d["lat"]) * 110_540.0
        idx = int(np.argmin(np.hypot(px, py)))
        out_detections.append({
            "id": d["id"], "name": d["name"], "kind": d["kind"], "ele": d["ele"],
            "lat": d["lat"], "lon": d["lon"], "index": idx,
            "confidence": d["confidence"], "verdict": d["verdict"],
            "min_distance_m": round(d["min_distance_m"], 1),
            "alt_delta_m": None if d["alt_delta_m"] is None else round(d["alt_delta_m"], 1),
            "dwell_s": round(d["dwell_s"]),
        })

    return JSONResponse({
        "activity": {"id": activity_id, "name": row["name"],
                     "sport_type": row["sport_type"]},
        "has_altitude": row["has_altitude"],
        "points": {
            "lon": [round(v, 5) for v in lon.tolist()],
            "lat": [round(v, 5) for v in lat.tolist()],
            "ele": [round(v, 1) for v in ele.tolist()],
            "dist": [round(v) for v in dist.tolist()],
        },
        "detections": out_detections,
        "thresholds": {
            "peak_radius_m": config.THRESHOLDS.peak_radius_m,
            "peak_alt_tolerance_m": config.THRESHOLDS.peak_alt_tolerance_m,
            "peak_min_dwell_s": config.THRESHOLDS.peak_min_dwell_s,
            "pass_radius_m": config.THRESHOLDS.pass_radius_m,
            "pass_alt_tolerance_m": config.THRESHOLDS.pass_alt_tolerance_m,
        },
    })


@router.post("/api/ascents/{ascent_id}/verdict")
def set_verdict_json(request: Request, ascent_id: int, verdict: str = Form(...)):
    """Same decision as the form route, answered in JSON for the modal."""
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if verdict not in ("accepted", "rejected", "auto"):
        return JSONResponse({"error": "bad verdict"}, status_code=400)

    with db.cursor() as cur:
        cur.execute(
            "update ascents set verdict = %s where id = %s and athlete_id = %s"
            " returning activity_id",
            (verdict, ascent_id, user["athlete_id"]),
        )
        row = cur.fetchone()
    if not row:
        return JSONResponse({"error": "not found"}, status_code=404)

    # The Strava description must follow the decision, not the detection.
    redisq.enqueue("resync_description", "realtime",
                   dedupe_key=f"resync:{row['activity_id']}",
                   activity_id=row["activity_id"])
    return JSONResponse({"ok": True, "activity_id": row["activity_id"], "verdict": verdict})


@router.get("/settings")
def settings(request: Request):
    user = current_user(request)
    if not user:
        return _redirect_login()

    with db.cursor() as cur:
        # Offer the sport types the athlete actually records, plus any rule
        # already saved for a type that has not appeared yet.
        cur.execute(
            """
            select sport_type, count(*) as activities
            from activities where athlete_id = %s and sport_type is not null
            group by sport_type order by count(*) desc
            """,
            (user["athlete_id"],),
        )
        sports = cur.fetchall()
        cur.execute("select sport_type from mute_rules where athlete_id = %s",
                    (user["athlete_id"],))
        muted = {r["sport_type"] for r in cur.fetchall()}
        known = {s["sport_type"] for s in sports}
        sports += [{"sport_type": m, "activities": 0} for m in sorted(muted - known)]

        cur.execute("select count(*) as n from activities where athlete_id = %s"
                    " and muted_at is not null", (user["athlete_id"],))
        muted_count = cur.fetchone()["n"]

    return templates.TemplateResponse(request, "settings.html", {
        "user": user, "thresholds": config.THRESHOLDS,
        "sports": sports, "muted": muted, "muted_count": muted_count,
    })


@router.post("/settings")
def save_settings(request: Request, write_descriptions: str = Form("off"),
                  mute: list[str] = Form(default=[])):
    user = current_user(request)
    if not user:
        return _redirect_login()
    aid = user["athlete_id"]

    with db.cursor() as cur:
        cur.execute("update users set write_descriptions = %s where athlete_id = %s",
                    (write_descriptions == "on", aid))
        # Replace the rule set wholesale: an unticked box must remove its rule.
        cur.execute("delete from mute_rules where athlete_id = %s and sport_type <> all(%s)",
                    (aid, mute))
        for sport in mute:
            cur.execute("insert into mute_rules (athlete_id, sport_type) values (%s, %s)"
                        " on conflict do nothing", (aid, sport))
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/backfill")
def restart_backfill(request: Request):
    user = current_user(request)
    if not user:
        return _redirect_login()
    with db.cursor() as cur:
        cur.execute("update users set backfill_state = 'pending', backfill_cursor = null,"
                    " backfill_seen = 0 where athlete_id = %s", (user["athlete_id"],))
    tasks.enqueue_backfill(user["athlete_id"])
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/delete")
def delete_account(request: Request):
    """Purge every trace of the athlete. Required the day someone asks."""
    user = current_user(request)
    if not user:
        return _redirect_login()
    with db.cursor() as cur:
        cur.execute("delete from users where athlete_id = %s", (user["athlete_id"],))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(security.COOKIE)
    return resp


# --------------------------------------------------------------------------
@router.get("/api/summits.geojson")
def summits_geojson(request: Request):
    user = current_user(request)
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    with db.cursor() as cur:
        cur.execute(
            """
            select p.name, p.ele, p.kind, count(*) as times,
                   st_y(p.geog::geometry) as lat, st_x(p.geog::geometry) as lon
            from ascents a join pois p on p.id = a.poi_id
            where a.athlete_id = %s and a.verdict <> 'rejected'
              and (a.confidence = 'confirmed' or a.verdict = 'accepted')
            group by p.id, p.name, p.ele, p.kind, p.geog
            """,
            (user["athlete_id"],),
        )
        rows = cur.fetchall()

    return JSONResponse({
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature",
             "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
             "properties": {"name": r["name"], "ele": r["ele"],
                            "kind": r["kind"], "times": r["times"]}}
            for r in rows
        ],
    })
