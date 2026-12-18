"""Scheduler: nightly runs per user, in their own timezone.

The GitHub Actions nightly workflow calls `python -m watchdog.cli
run-due` after the operator's own seeded runs. run-due:

1. Finds users whose local time (their stored timezone) has reached
   their chosen run hour, and who have not already been run today in
   their local date.
2. For each of their sites and journeys, queues a run and executes it,
   with a per run timeout, one retry for a failed run, a per user
   daily run cap, and a global concurrency limit so many users do not
   run at once.
3. Sends each due user their morning summary when their settings
   allow it (through notify, so draft mode stays honest).

Execution uses the existing runner. A run that times out is recorded
as failed with a timeout failure row; the worker thread is a daemon,
so a stuck browser cannot hold the whole night hostage.

run-due also drains the dashboard queue: in deployed mode the web
service records Run now clicks as runs with status queued and never
executes them. drain_queue executes those rows in place, oldest
first, under the same caps, timeout, and retry rules, so a queued
click from the morning is finished by the nightly worker instead of
waiting forever.
"""
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from . import notify, plans
from .runner import morning_summary, run_site_check

DEFAULT_DAILY_CAP = 50
DEFAULT_CONCURRENCY = 2
DEFAULT_TIMEOUT_SECONDS = 240


def _user_zone(user):
    try:
        return ZoneInfo(user.get("timezone") or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def local_now(user, now_utc):
    return now_utc.astimezone(_user_zone(user))


def already_ran_today(store, user, now_utc):
    """True when the user already has a run on their local today."""
    zone = _user_zone(user)
    local_today = now_utc.astimezone(zone).date()
    day_start_local = datetime.combine(local_today, time.min, tzinfo=zone)
    since = day_start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    return store.count_runs_since(user["id"], since) > 0


def is_due(user, now_utc):
    """A user is due when their local hour has reached their run hour.
    The run hour is an hour of day, not a minute: the workflow calls
    run-due on its own schedule, and already_ran_today prevents a
    second run when run-due is called again the same local day."""
    if not user.get("verified"):
        return False
    return local_now(user, now_utc).hour >= int(user.get("run_hour", 3))


def due_users(store, now_utc=None):
    now_utc = now_utc or datetime.now(timezone.utc)
    return [u for u in store.list_users()
            if is_due(u, now_utc) and not already_ran_today(store, u, now_utc)]


def _execute_one(store, site, journey, timeout_seconds, runner_fn):
    """Queue and execute one journey run with a timeout. Returns
    (run_id, status). On timeout the run is finished as failed."""
    run_id = store.queue_run(site["id"], journey["id"])
    store.start_existing_run(run_id)
    outcome = {}

    def work():
        try:
            outcome["result"] = runner_fn(store, site, journey, run_id=run_id)
        except Exception as exc:  # a runner crash is a failed run, recorded
            outcome["error"] = str(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout_seconds)
    if thread.is_alive():
        store.add_failure(run_id, "timeout",
                          diagnosis="[slow wake up] run exceeded the per run "
                                    "timeout and was stopped by the scheduler",
                          severity="P2")
        store.finish_run(run_id, "fail", int(timeout_seconds * 1000), 1)
        return run_id, "fail"
    if "error" in outcome:
        store.add_failure(run_id, "runner_error",
                          diagnosis=f"[unknown] runner raised: {outcome['error'][:200]}",
                          severity="P2")
        store.finish_run(run_id, "fail", 0, 1)
        return run_id, "fail"
    result = outcome.get("result") or {}
    return run_id, result.get("status", "fail")


def _execute_existing(store, site, journey, run_id, timeout_seconds, runner_fn):
    """Execute one already existing run row (a dashboard queued run)
    in place, with the same timeout handling as _execute_one. The
    runner receives the row's own id and finishes that row; no new
    run row is created. Returns the final status."""
    outcome = {}

    def work():
        try:
            outcome["result"] = runner_fn(store, site, journey, run_id=run_id)
        except Exception as exc:  # a runner crash is a failed run, recorded
            outcome["error"] = str(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout_seconds)
    if thread.is_alive():
        store.add_failure(run_id, "timeout",
                          diagnosis="[slow wake up] run exceeded the per run "
                                    "timeout and was stopped by the scheduler",
                          severity="P2")
        store.finish_run(run_id, "fail", int(timeout_seconds * 1000), 1)
        return "fail"
    if "error" in outcome:
        store.add_failure(run_id, "runner_error",
                          diagnosis=f"[unknown] runner raised: {outcome['error'][:200]}",
                          severity="P2")
        store.finish_run(run_id, "fail", 0, 1)
        return "fail"
    result = outcome.get("result") or {}
    return result.get("status", "fail")


def drain_queue(store, now_utc=None, runner_fn=None, concurrency=None,
                daily_cap=None, timeout_seconds=None):
    """Execute dashboard queued runs, oldest first, grouped by owner.

    Each queued row is executed in place under its owner's context:
    the site and journey are loaded scoped to the row's user, so one
    user's queued run can never execute another user's journey. A row
    whose site or journey no longer belongs to that user is left
    queued and noted. Execution goes through the normal runner, which
    rechecks the site URL against the SSRF guard before any fetch.

    Caps match the scheduled path: a per user daily cap (runs already
    finished today in the user's local day count against it; still
    queued rows do not, they are the work waiting) and the global
    concurrency limit (owners are processed in parallel up to the
    limit, each owner's rows in order). A failed run gets one retry
    on the same row. Returns a summary dict.
    """
    runner_fn = runner_fn or run_site_check
    concurrency = concurrency or int(os.environ.get("WATCHDOG_RUN_CONCURRENCY",
                                                    DEFAULT_CONCURRENCY))
    # daily_cap stays None unless the caller forces one value for
    # everyone: each owner's cap comes from their plan (Phase 3).
    timeout_seconds = timeout_seconds or DEFAULT_TIMEOUT_SECONDS
    now_utc = now_utc or datetime.now(timezone.utc)
    summary = {"drained": 0, "failures": 0, "details": []}

    by_user = {}
    for run in store.list_queued_runs():
        by_user.setdefault(run.get("user_id"), []).append(run)

    def drain_user(user_id, rows):
        user = store.get_user(user_id) if user_id else None
        if not user:
            summary["details"].append(
                f"queue: {len(rows)} queued run(s) have no owner, left queued")
            return
        zone = _user_zone(user)
        day_start = datetime.combine(
            now_utc.astimezone(zone).date(), time.min, tzinfo=zone)
        since = day_start.astimezone(timezone.utc).isoformat(timespec="seconds")
        used = sum(1 for r in store.list_runs(limit=100000, user_id=user_id)
                   if r["started_at"] >= since and r["status"] != "queued")
        cap = daily_cap if daily_cap is not None else plans.daily_run_cap(user)
        executed = 0
        for run in rows:
            if used + executed >= cap:
                summary["details"].append(
                    f"user {user_id}: daily cap {cap} reached, "
                    f"queued run {run['id']} left queued")
                break
            site = store.get_site(run["site_id"], user_id=user_id)
            journey = (store.get_journey(run["journey_id"], user_id=user_id)
                       if run.get("journey_id") else None)
            if not site or (run.get("journey_id") and not journey):
                summary["details"].append(
                    f"user {user_id}: queued run {run['id']} skipped, site or "
                    "journey not owned by this user, left queued")
                continue
            status = _execute_existing(store, site, journey, run["id"],
                                       timeout_seconds, runner_fn)
            executed += 1
            summary["drained"] += 1
            if status != "pass":
                status = _execute_existing(store, site, journey, run["id"],
                                           timeout_seconds, runner_fn)
                executed += 1
                if status != "pass":
                    summary["failures"] += 1
                summary["details"].append(
                    f"user {user_id} queued run {run['id']}: retried, "
                    f"final status {status}")
            else:
                summary["details"].append(
                    f"user {user_id} queued run {run['id']}: pass")

    if by_user:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            list(pool.map(lambda item: drain_user(item[0], item[1]),
                          by_user.items()))
    return summary


def run_due(store, now_utc=None, runner_fn=None, concurrency=None,
            daily_cap=None, timeout_seconds=None, base_url=""):
    """Execute every due user's journeys. Returns a summary dict.

    runner_fn defaults to the real runner; tests inject a fake with
    the same call shape (store, site, journey, run_id=...) returning a
    result dict with a status.
    """
    runner_fn = runner_fn or run_site_check
    concurrency = concurrency or int(os.environ.get("WATCHDOG_RUN_CONCURRENCY",
                                                    DEFAULT_CONCURRENCY))
    # daily_cap stays None unless the caller forces one value for
    # everyone: each due user's cap comes from their plan (Phase 3).
    timeout_seconds = timeout_seconds or DEFAULT_TIMEOUT_SECONDS
    now_utc = now_utc or datetime.now(timezone.utc)
    users = due_users(store, now_utc)
    summary = {"users_due": len(users), "runs": 0, "failures": 0,
               "queued_drained": 0, "queued_failures": 0, "details": []}

    def run_user(user):
        zone = _user_zone(user)
        day_start = datetime.combine(
            now_utc.astimezone(zone).date(), time.min, tzinfo=zone)
        since = day_start.astimezone(timezone.utc).isoformat(timespec="seconds")
        used = store.count_runs_since(user["id"], since)
        cap = daily_cap if daily_cap is not None else plans.daily_run_cap(user)
        jobs = []
        for site in store.list_sites(user["id"]):
            for journey in store.list_journeys(site["id"], user_id=user["id"]):
                jobs.append((site, journey))
        executed = 0
        for site, journey in jobs:
            if used + executed >= cap:
                summary["details"].append(
                    f"user {user['id']}: daily cap {cap} reached, rest skipped")
                break
            run_id, status = _execute_one(store, site, journey,
                                          timeout_seconds, runner_fn)
            executed += 1
            summary["runs"] += 1
            if status != "pass":
                summary["failures"] += 1
                run_id2, status2 = _execute_one(store, site, journey,
                                                timeout_seconds, runner_fn)
                executed += 1
                summary["runs"] += 1
                if status2 != "pass":
                    summary["failures"] += 1
                summary["details"].append(
                    f"user {user['id']} site {site['id']} journey {journey['id']}: "
                    f"first run {status}, retry {status2}")
            else:
                summary["details"].append(
                    f"user {user['id']} site {site['id']} journey {journey['id']}: pass")
        if executed:
            text, _draft, _rid = morning_summary(store, user_id=user["id"])
            notify.notify_summary(store, user, text, base_url=base_url)
        return executed

    if users:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            list(pool.map(run_user, users))

    drained = drain_queue(store, now_utc=now_utc, runner_fn=runner_fn,
                          concurrency=concurrency, daily_cap=daily_cap,
                          timeout_seconds=timeout_seconds)
    summary["queued_drained"] = drained["drained"]
    summary["queued_failures"] = drained["failures"]
    summary["details"].extend(drained["details"])
    return summary
