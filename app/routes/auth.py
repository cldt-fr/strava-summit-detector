"""Strava OAuth: it is both the authorisation grant and the login."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from app import db, security, tasks
from app.strava import client as strava
from app.templating import templates

log = logging.getLogger(__name__)
router = APIRouter()


@router.get("/login")
def login(request: Request):
    return templates.TemplateResponse(
        request, "login.html", {"authorize_url": strava.authorize_url(security.make_state())}
    )


@router.get("/auth/start")
def start():
    return RedirectResponse(strava.authorize_url(security.make_state()), status_code=302)


@router.get("/auth/callback")
def callback(request: Request):
    params = request.query_params
    if params.get("error"):
        return templates.TemplateResponse(
            request, "error.html",
            {"title": "Autorisation refusée", "message": params.get("error")},
            status_code=400,
        )
    if not security.check_state(params.get("state")):
        return templates.TemplateResponse(
            request, "error.html",
            {"title": "Session expirée", "message": "Relance la connexion depuis la page d'accueil."},
            status_code=400,
        )

    token = strava.exchange_code(params["code"])
    athlete = token.get("athlete") or {}
    athlete_id = athlete.get("id")

    if not db.is_allowed(athlete_id):
        log.warning("athlete %s not on the allowlist", athlete_id)
        return templates.TemplateResponse(
            request, "error.html",
            {"title": "Accès non autorisé",
             "message": f"L'athlète {athlete_id} n'est pas sur la liste d'accès. "
                        "Demande à l'administrateur de l'ajouter à ALLOWED_ATHLETE_IDS."},
            status_code=403,
        )

    # Strava returns the scopes the athlete actually ticked in the redirect
    # query string, NOT in the token payload. Reading them from the token
    # silently reports "nothing granted" and disables description writing.
    granted = {s.strip() for s in (params.get("scope") or "").split(",") if s.strip()}
    strava.upsert_user(athlete, token, granted)
    security_cookie = security.make_session(athlete_id)

    with db.cursor() as cur:
        cur.execute("select backfill_state from users where athlete_id = %s", (athlete_id,))
        state = cur.fetchone()["backfill_state"]
    if state == "pending":
        tasks.enqueue_backfill(athlete_id)

    # Without activity:write we can still keep the logbook, we just cannot
    # touch descriptions. Turn the feature off rather than fail every update.
    with db.cursor() as cur:
        cur.execute("update users set write_descriptions = %s where athlete_id = %s",
                    ("activity:write" in granted, athlete_id))
    if "activity:write" not in granted:
        log.warning("athlete %s granted no activity:write scope (%s)", athlete_id, granted)

    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie(security.COOKIE, security_cookie, max_age=security.MAX_AGE_S,
                    httponly=True, samesite="lax", secure=request.url.scheme == "https")
    return resp


@router.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(security.COOKIE)
    return resp
