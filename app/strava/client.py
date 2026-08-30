"""Strava REST client: OAuth exchange, token refresh, and the calls we need."""
from __future__ import annotations

import logging
import time

import httpx

from app import config, db
from app.strava import ratelimit

log = logging.getLogger(__name__)

API = "https://www.strava.com/api/v3"
TOKEN_URL = "https://www.strava.com/oauth/token"
AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"

TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class StravaError(Exception):
    pass


class Deauthorized(StravaError):
    """The athlete revoked access, or the refresh token is no longer valid."""


class NotFound(StravaError):
    """Activity deleted or made private since the event was emitted."""


def authorize_url(state: str) -> str:
    from urllib.parse import urlencode

    params = {
        "client_id": config.STRAVA_CLIENT_ID,
        "redirect_uri": f"{config.PUBLIC_BASE_URL}/auth/callback",
        "response_type": "code",
        "approval_prompt": "auto",
        "scope": config.STRAVA_SCOPES,
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def exchange_code(code: str) -> dict:
    resp = httpx.post(
        TOKEN_URL,
        data={
            "client_id": config.STRAVA_CLIENT_ID,
            "client_secret": config.STRAVA_CLIENT_SECRET,
            "code": code,
            "grant_type": "authorization_code",
        },
        timeout=TIMEOUT,
    )
    if resp.status_code >= 400:
        raise StravaError(f"token exchange failed: {resp.status_code} {resp.text[:200]}")
    return resp.json()


def _refresh(refresh_token: str) -> dict:
    resp = httpx.post(
        TOKEN_URL,
        data={
            "client_id": config.STRAVA_CLIENT_ID,
            "client_secret": config.STRAVA_CLIENT_SECRET,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=TIMEOUT,
    )
    if resp.status_code in (400, 401):
        raise Deauthorized(f"refresh rejected: {resp.text[:200]}")
    if resp.status_code >= 400:
        raise StravaError(f"refresh failed: {resp.status_code} {resp.text[:200]}")
    return resp.json()


def mark_deauthorized(athlete_id: int) -> None:
    with db.cursor() as cur:
        cur.execute(
            "update users set deauthorized_at = now() where athlete_id = %s and deauthorized_at is null",
            (athlete_id,),
        )
    log.warning("athlete %s deauthorized", athlete_id)


def upsert_user(athlete: dict, token: dict, granted_scopes: set[str] | None = None) -> None:
    with db.cursor() as cur:
        cur.execute(
            """
            insert into users (athlete_id, firstname, lastname, profile_url,
                               access_token, refresh_token, expires_at, scopes,
                               write_descriptions)
            values (%(id)s, %(firstname)s, %(lastname)s, %(profile)s,
                    %(access)s, %(refresh)s, %(expires)s, %(scopes)s, %(write)s)
            on conflict (athlete_id) do update set
                firstname = excluded.firstname,
                lastname = excluded.lastname,
                profile_url = excluded.profile_url,
                access_token = excluded.access_token,
                refresh_token = excluded.refresh_token,
                expires_at = excluded.expires_at,
                scopes = excluded.scopes,
                deauthorized_at = null
            """,
            {
                "id": athlete["id"],
                "firstname": athlete.get("firstname"),
                "lastname": athlete.get("lastname"),
                "profile": athlete.get("profile_medium") or athlete.get("profile"),
                "access": token["access_token"],
                "refresh": token["refresh_token"],
                "expires": token["expires_at"],
                # What the athlete granted, not what we asked for.
                "scopes": ",".join(sorted(granted_scopes)) if granted_scopes else config.STRAVA_SCOPES,
                "write": config.WRITE_DESCRIPTIONS_DEFAULT,
            },
        )


def get_user(athlete_id: int) -> dict | None:
    with db.cursor() as cur:
        cur.execute("select * from users where athlete_id = %s", (athlete_id,))
        return cur.fetchone()


class Client:
    """Per-athlete client. Refreshes and persists tokens transparently.

    Every call goes through the shared budget; `priority` decides which slice
    of it this client may spend.
    """

    def __init__(self, user: dict, priority: str = "realtime"):
        self.athlete_id = user["athlete_id"]
        self.access_token = user["access_token"]
        self.refresh_token = user["refresh_token"]
        self.expires_at = user["expires_at"]
        self.priority = priority

    # -- tokens ---------------------------------------------------------
    def _ensure_token(self) -> None:
        # Refresh a few minutes early: a token expiring mid-request is a 401
        # that would otherwise cost us a wasted call.
        if self.expires_at - 300 > time.time():
            return
        try:
            tok = _refresh(self.refresh_token)
        except Deauthorized:
            mark_deauthorized(self.athlete_id)
            raise
        self.access_token = tok["access_token"]
        # Strava rotates refresh tokens; losing the new one locks us out.
        self.refresh_token = tok["refresh_token"]
        self.expires_at = tok["expires_at"]
        with db.cursor() as cur:
            cur.execute(
                "update users set access_token=%s, refresh_token=%s, expires_at=%s"
                " where athlete_id=%s",
                (self.access_token, self.refresh_token, self.expires_at, self.athlete_id),
            )

    # -- transport ------------------------------------------------------
    def _request(self, method: str, path: str, **kw) -> httpx.Response:
        self._ensure_token()
        ratelimit.reserve(1, self.priority)
        headers = {"Authorization": f"Bearer {self.access_token}"}
        resp = httpx.request(method, f"{API}{path}", headers=headers, timeout=TIMEOUT, **kw)
        ratelimit.sync_from_headers(resp.headers)

        if resp.status_code == 401:
            mark_deauthorized(self.athlete_id)
            raise Deauthorized(f"401 on {path}")
        if resp.status_code == 404:
            raise NotFound(path)
        if resp.status_code == 429:
            raise ratelimit.BudgetExhausted(900, "strava-429")
        if resp.status_code >= 400:
            raise StravaError(f"{method} {path} -> {resp.status_code} {resp.text[:300]}")
        return resp

    # -- endpoints ------------------------------------------------------
    def get_activity(self, activity_id: int) -> dict:
        return self._request("GET", f"/activities/{activity_id}").json()

    def get_streams(self, activity_id: int) -> dict:
        resp = self._request(
            "GET",
            f"/activities/{activity_id}/streams",
            params={"keys": "latlng,altitude,time", "key_by_type": "true"},
        )
        return resp.json()

    def list_activities(self, *, before: int | None = None, after: int | None = None,
                        page: int = 1, per_page: int = 100) -> list[dict]:
        params: dict = {"page": page, "per_page": per_page}
        if before:
            params["before"] = before
        if after:
            params["after"] = after
        return self._request("GET", "/athlete/activities", params=params).json()

    def update_description(self, activity_id: int, description: str) -> dict:
        return self._request(
            "PUT", f"/activities/{activity_id}", data={"description": description}
        ).json()

    def mute(self, activity_id: int) -> dict:
        """Hide the activity from followers' home feeds.

        `hide_from_home` is the only visibility control the API exposes;
        there is no way to set an activity to followers-only or private.
        """
        return self._request(
            "PUT", f"/activities/{activity_id}", data={"hide_from_home": "true"}
        ).json()
