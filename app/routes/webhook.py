"""Strava webhook endpoint.

Strava expects an answer in under two seconds and never replays a failed
delivery, so this handler does the absolute minimum: persist the raw event,
push a job, return 200. All real work happens in the worker.
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app import config, db, redisq, tasks

log = logging.getLogger(__name__)
router = APIRouter()


@router.get("/webhook/strava")
def verify(request: Request):
    """Subscription handshake: echo hub.challenge if the token matches."""
    params = request.query_params
    if params.get("hub.mode") == "subscribe" and \
            params.get("hub.verify_token") == config.STRAVA_WEBHOOK_VERIFY_TOKEN:
        log.info("webhook subscription verified")
        return JSONResponse({"hub.challenge": params.get("hub.challenge")})
    log.warning("webhook verification rejected")
    return PlainTextResponse("forbidden", status_code=403)


@router.post("/webhook/strava")
async def receive(request: Request):
    try:
        event = await request.json()
    except Exception:
        return PlainTextResponse("bad request", status_code=400)

    try:
        _dispatch(event)
    except Exception:
        # Never fail the delivery: a non-200 makes Strava retry, and repeated
        # failures get the whole subscription deleted.
        log.exception("failed to dispatch webhook event: %s", event)
    return PlainTextResponse("ok")


def _dispatch(event: dict) -> None:
    object_type = event.get("object_type")
    aspect = event.get("aspect_type")
    owner_id = event.get("owner_id")
    object_id = event.get("object_id")

    with db.cursor() as cur:
        cur.execute(
            "insert into webhook_events (object_type, object_id, aspect_type, owner_id, payload)"
            " values (%s, %s, %s, %s, %s)",
            (object_type, object_id, aspect, owner_id, json.dumps(event)),
        )

    # A single subscription serves every athlete; owner_id is the only routing key.
    if object_type == "athlete":
        updates = event.get("updates") or {}
        if str(updates.get("authorized", "")).lower() == "false":
            redisq.enqueue("deauthorize", "realtime",
                           dedupe_key=f"deauth:{owner_id}", athlete_id=owner_id)
        return

    if object_type != "activity":
        return

    if aspect == "delete":
        redisq.enqueue("activity_deleted", "realtime",
                       dedupe_key=f"del:{object_id}",
                       athlete_id=owner_id, activity_id=object_id)
        return

    # create and update both mean: analyse it again. Detection is idempotent
    # and the description splice is non-destructive, so replays are harmless.
    # The aspect is carried through because the mute rules must fire on a new
    # activity only — never on an edit, which would undo a manual unmute.
    tasks.enqueue_activity(owner_id, object_id, priority="realtime", aspect=aspect)
