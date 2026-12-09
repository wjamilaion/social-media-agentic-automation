"""Background scheduler: pulls each tenant's connected accounts on its own interval.

A job runs when it is enabled and due. On success the next run is one interval later.
On failure (every source failed, or the pull raised) it backs off: interval x 2^failures,
capped at 6 hours. Hitting a usage limit is not a failure: the job waits a full interval.
Set SCHEDULER_ENABLED=0 to turn the loop off (e.g. in tests).
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Optional

from . import db, plans, service, socialcrawl

TICK_SECONDS = float(os.getenv("SCHEDULER_TICK_SECONDS", "30"))
MAX_BACKOFF = 6 * 3600
log = logging.getLogger("scheduler")


def enabled() -> bool:
    return os.getenv("SCHEDULER_ENABLED", "1") != "0"


def effective_interval(tenant: dict, job: dict) -> int:
    """Minutes between pulls, never below the plan's minimum."""
    return max(int(job["interval_min"] or 60), plans.plan_of(tenant)["min_poll_minutes"])


async def run_job(job: dict, now: Optional[float] = None) -> dict:
    now = now or time.time()
    tenant = db.get_tenant(job["tenant_id"])
    if not tenant:
        return job
    interval = effective_interval(tenant, job) * 60
    job["last_run_at"] = now
    try:
        res = await service.pull_socialcrawl(tenant, actor="scheduler")
        if socialcrawl.failed_everywhere(res["notes"]):
            raise RuntimeError("; ".join(res["notes"]))
        job.update(failures=0, next_run_at=now + interval,
                   last_status=f"ok: {res['queued']} new, {res['credits']} credits")
    except service.PullRefused as e:
        job.update(next_run_at=now + interval, last_status=f"skipped: {e}")
    except Exception as e:  # noqa: BLE001 - one tenant's failure must not stop the loop
        job["failures"] = int(job.get("failures") or 0) + 1
        job.update(next_run_at=now + min(interval * 2 ** job["failures"], MAX_BACKOFF),
                   last_status=f"failed ({job['failures']}x): {e}"[:500])
        db.audit(job["tenant_id"], "scheduler", "pull_failed", job["last_status"])
    db.save_job(job)
    return job


async def tick(now: Optional[float] = None) -> list[dict]:
    now = now or time.time()
    jobs = [j for j in db.due_jobs(now) if j["kind"] == "socialcrawl"]
    return list(await asyncio.gather(*(run_job(j, now) for j in jobs)))


async def loop():
    while True:
        try:
            await tick()
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        await asyncio.sleep(TICK_SECONDS)
