"""Plans and per plan limits (Phase 3).

Two plans:

1. Free: the caps the product has always had. 10 sites per account,
   25 manual runs a day, and a scheduler daily run cap of 50. Each
   number can be tuned by the operator with an environment variable
   (WATCHDOG_MAX_SITES, WATCHDOG_MANUAL_RUNS_PER_DAY,
   WATCHDOG_DAILY_RUN_CAP), exactly as before Phase 3.
2. Pro: 50 sites per account, 100 manual runs a day, and a scheduler
   daily run cap of 250. Tunable with WATCHDOG_PRO_MAX_SITES,
   WATCHDOG_PRO_MANUAL_RUNS_PER_DAY, and WATCHDOG_PRO_DAILY_RUN_CAP.

The plan lives on the user row (users.plan, default free) and is
flipped by the Stripe webhook in watchdog/billing.py. Every cap check
in the app and the scheduler resolves through this module, so a plan
change takes effect everywhere at once.

Downgrade behavior: when a subscription ends, the user returns to
Free caps. Nothing is deleted. Sites beyond the Free site cap stay in
place and keep their history; the account simply cannot add new
sites, and scheduled runs cover sites in their existing order (site
id, then journey id) until the Free daily cap is reached.
"""
import os

FREE = "free"
PRO = "pro"


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(int(raw), 0)
    except ValueError:
        return default


def plan_key(user):
    """The plan name for a user row. Anything that is not pro is
    free, so an unexpected stored value can never widen limits."""
    if user and str(user.get("plan") or "").strip().lower() == PRO:
        return PRO
    return FREE


def limits(user):
    """The limit set for a user row, read from the environment at
    call time so tests and deploys can change it without a reload."""
    if plan_key(user) == PRO:
        return {
            "plan": PRO,
            "max_sites": _env_int("WATCHDOG_PRO_MAX_SITES", 50),
            "manual_runs_per_day": _env_int("WATCHDOG_PRO_MANUAL_RUNS_PER_DAY", 100),
            "daily_run_cap": _env_int("WATCHDOG_PRO_DAILY_RUN_CAP", 250),
        }
    return {
        "plan": FREE,
        "max_sites": _env_int("WATCHDOG_MAX_SITES", 10),
        "manual_runs_per_day": _env_int("WATCHDOG_MANUAL_RUNS_PER_DAY", 25),
        "daily_run_cap": _env_int("WATCHDOG_DAILY_RUN_CAP", 50),
    }


def max_sites(user):
    return limits(user)["max_sites"]


def manual_runs_per_day(user):
    return limits(user)["manual_runs_per_day"]


def daily_run_cap(user):
    return limits(user)["daily_run_cap"]


def plan_label(key):
    return "Pro" if key == PRO else "Free"
