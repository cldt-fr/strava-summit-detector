#!/usr/bin/env python3
"""Create, inspect or delete the Strava push subscription.

Strava allows exactly one subscription per application, shared by every
athlete, so this is a one-off setup step — not something the app does at boot.
Creating it makes Strava call PUBLIC_BASE_URL/webhook/strava immediately: the
API must already be up and reachable over HTTPS.

    docker compose exec api python scripts/manage_webhook.py view
    docker compose exec api python scripts/manage_webhook.py create
    docker compose exec api python scripts/manage_webhook.py delete
"""
from __future__ import annotations

import argparse
import pathlib
import sys

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from app import config  # noqa: E402

URL = "https://www.strava.com/api/v3/push_subscriptions"


def creds() -> dict:
    if not config.STRAVA_CLIENT_ID or not config.STRAVA_CLIENT_SECRET:
        sys.exit("STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET are not set")
    return {"client_id": config.STRAVA_CLIENT_ID, "client_secret": config.STRAVA_CLIENT_SECRET}


def view() -> list:
    resp = httpx.get(URL, params=creds(), timeout=30)
    resp.raise_for_status()
    subs = resp.json()
    if not subs:
        print("no subscription")
    for s in subs:
        print(f"id={s['id']}  callback={s['callback_url']}  created={s.get('created_at')}")
    return subs


def create() -> None:
    callback = f"{config.PUBLIC_BASE_URL}/webhook/strava"
    if not callback.startswith("https://"):
        sys.exit(f"callback must be HTTPS, got {callback}")
    print(f"registering {callback} ...")
    resp = httpx.post(
        URL,
        data={**creds(), "callback_url": callback,
              "verify_token": config.STRAVA_WEBHOOK_VERIFY_TOKEN},
        timeout=30,
    )
    if resp.status_code >= 400:
        # The usual causes: the URL is not reachable from the internet, the
        # verify token does not match, or a subscription already exists.
        sys.exit(f"failed ({resp.status_code}): {resp.text}")
    print("created:", resp.json())


def delete() -> None:
    for sub in view():
        resp = httpx.delete(f"{URL}/{sub['id']}", params=creds(), timeout=30)
        print(f"delete {sub['id']} -> {resp.status_code}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["view", "create", "delete"])
    args = ap.parse_args()
    {"view": view, "create": create, "delete": delete}[args.action]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
