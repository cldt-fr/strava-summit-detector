"""Worker loop: drains the queue and fires the periodic catch-up sweep."""
from __future__ import annotations

import logging
import signal
import sys
import time

from app import config, db, redisq, tasks
from app.strava import client as strava
from app.strava import ratelimit

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("worker")

_running = True


def _stop(signum, _frame):
    global _running
    log.info("signal %s received, finishing current job", signum)
    _running = False


def _maybe_schedule_catchup() -> None:
    if config.CATCHUP_INTERVAL_MIN <= 0:
        return
    # The lock's TTL *is* the schedule: whoever takes it first owns this round.
    if redisq.take_lock("catchup", config.CATCHUP_INTERVAL_MIN * 60):
        redisq.enqueue("catchup", "backfill", dedupe_key="catchup")


def run_job(job: dict) -> dict | None:
    handler = tasks.HANDLERS.get(job["kind"])
    if handler is None:
        log.error("unknown job kind %r", job["kind"])
        return None
    return handler(job["payload"], job.get("priority", "realtime"))


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    db.wait_for_db()
    orphans = redisq.recover()
    if orphans:
        log.warning("recovered %d job(s) abandoned by a previous run", orphans)
    log.info("worker ready, queue depths: %s", redisq.depths())

    while _running:
        _maybe_schedule_catchup()
        job = redisq.pop(timeout_s=5)
        if job is None:
            continue

        started = time.time()
        try:
            follow_up = run_job(job)
            redisq.done(job)
            if follow_up:
                # Queued only now: the job's own dedupe marker is released.
                redisq.enqueue(follow_up["kind"], follow_up["priority"],
                               dedupe_key=follow_up["dedupe_key"], **follow_up["payload"])
        except ratelimit.BudgetExhausted as exc:
            # Not a failure: the job is simply too early. Put it back with its
            # priority intact and let the budget refill.
            log.warning("job %s deferred: %s", job["kind"], exc)
            redisq.requeue(job, delay_s=min(exc.retry_after_s, 30))
        except strava.Deauthorized:
            log.warning("job %s dropped: athlete deauthorized", job["kind"])
            redisq.done(job)
        except Exception:
            log.exception("job %s failed permanently", job["kind"])
            redisq.done(job)
        else:
            log.debug("job %s done in %.1fs", job["kind"], time.time() - started)

    log.info("worker stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
