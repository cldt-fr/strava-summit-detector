"""Signed-cookie sessions. The only identity we hold is the Strava athlete id."""
from __future__ import annotations

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app import config

COOKIE = "summit_session"
MAX_AGE_S = 60 * 60 * 24 * 30

_serializer = URLSafeTimedSerializer(config.SESSION_SECRET, salt="summit-session")
_state_serializer = URLSafeTimedSerializer(config.SESSION_SECRET, salt="summit-oauth-state")


def make_session(athlete_id: int) -> str:
    return _serializer.dumps({"athlete_id": athlete_id})


def read_session(token: str | None) -> int | None:
    if not token:
        return None
    try:
        data = _serializer.loads(token, max_age=MAX_AGE_S)
    except (BadSignature, SignatureExpired):
        return None
    return data.get("athlete_id")


def make_state() -> str:
    """CSRF token for the OAuth round-trip."""
    return _state_serializer.dumps({"v": 1})


def check_state(state: str | None) -> bool:
    if not state:
        return False
    try:
        _state_serializer.loads(state, max_age=900)
    except (BadSignature, SignatureExpired):
        return False
    return True
