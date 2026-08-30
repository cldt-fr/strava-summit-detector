"""FastAPI application: dashboard, OAuth and the Strava webhook."""
from __future__ import annotations

import contextlib
import logging
import pathlib

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app import db, redisq
from app.routes import auth, dashboard, webhook
from app.strava import ratelimit

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("api")

@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    db.migrate()
    db.sync_allowlist()
    log.info("api ready")
    yield


app = FastAPI(title="Summit logbook", docs_url=None, redoc_url=None, lifespan=lifespan)

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(webhook.router)
app.include_router(auth.router)
app.include_router(dashboard.router)


@app.get("/healthz")
def healthz():
    return PlainTextResponse("ok")


@app.get("/statusz")
def statusz():
    """Liveness of the moving parts. Point your uptime monitor here.

    A refresh-token failure is silent otherwise: the service keeps answering
    while quietly processing nothing.
    """
    with db.cursor() as cur:
        cur.execute("select count(*) as n from users where deauthorized_at is null")
        active = cur.fetchone()["n"]
        cur.execute("select count(*) as n from users where deauthorized_at is not null")
        revoked = cur.fetchone()["n"]
        cur.execute("select count(*) as n from pois where is_active")
        pois = cur.fetchone()["n"]
        cur.execute("select count(*) as n from activities where status = 'done'")
        done = cur.fetchone()["n"]
        cur.execute("select max(received_at) as t from webhook_events")
        last_event = cur.fetchone()["t"]

    healthy = pois > 0
    return JSONResponse(
        {
            "healthy": healthy,
            "athletes": {"active": active, "revoked": revoked},
            "pois": pois,
            "activities_processed": done,
            "last_webhook_event": last_event.isoformat() if last_event else None,
            "queue": redisq.depths(),
            "strava_budget": ratelimit.usage(),
        },
        status_code=200 if healthy else 503,
    )
