"""Run orchestration: check, store, diagnose, report, summarize."""
import time
from datetime import datetime, timezone
from pathlib import Path

from . import checker, diagnosis, reporting
from .storage import DATA_DIR, DRAFTS_DIR, REPORTS_DIR, SCREENSHOTS_DIR

__all__ = ["DATA_DIR", "DRAFTS_DIR", "REPORTS_DIR", "SCREENSHOTS_DIR",
           "run_site_check", "morning_summary"]


def run_site_check(store, site, journey=None, headless=True):
    """Run one check for a site, optionally with journey steps.

    Saves the run, any failures with evidence, and one report.
    Returns (run_id, result, report_id).
    """
    for folder in (SCREENSHOTS_DIR, REPORTS_DIR, DRAFTS_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    run_id = store.start_run(site["id"], journey["id"] if journey else None)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    screenshot_path = SCREENSHOTS_DIR / f"run-{run_id}-{stamp}.png"
    journey_arg = None
    if journey:
        journey_arg = {"steps": journey["steps"], "config": journey.get("config") or {}}
    result = checker.check_url(site["base_url"], screenshot_path=str(screenshot_path),
                               journey_steps=journey_arg, headless=headless)
    diagnoses = {}
    for step in result["steps"]:
        if not step.ok:
            diag = diagnosis.diagnose(step.evidence or {"step_name": step.name})
            diagnoses[step.name] = diag
            store.add_failure(
                run_id, step.name,
                screenshot_path=result["meta"].get("screenshot", ""),
                console_log="\n".join((step.evidence or {}).get("console_errors", [])),
                network_log="\n".join(
                    f"{n.get('status')} {n.get('url')}" for n in (step.evidence or {}).get("network_failures", [])),
                diagnosis=f"[{diag.get('category')}] {diag.get('summary')}",
                severity=diag.get("severity", "P2"))
    store.finish_run(run_id, result["status"], result["duration_ms"], result["attempt_count"])
    body = reporting.build_report(site["name"], site["base_url"], result, diagnoses)
    report_id = store.add_report(run_id, f"Watchdog report for {site['name']}, run {run_id}", body)
    report_file = REPORTS_DIR / f"report-run-{run_id}.md"
    report_file.write_text(body, encoding="utf-8")
    return run_id, result, report_id


def morning_summary(store, limit=10):
    """Build the morning summary, store it as a report, write an email draft."""
    runs = store.list_runs(limit=limit)
    failures_by_run = {r["id"]: store.list_failures(r["id"]) for r in runs}
    try:
        recurring = store.recurring_failures()
    except Exception:
        recurring = []
    text = reporting.build_morning_summary(runs, failures_by_run, recurring=recurring)
    date_label = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    draft_path = reporting.write_email_draft(text, DRAFTS_DIR, date_label)
    report_id = store.add_report(None, f"Morning summary, {date_label}",
                                 text + f"\nEmail draft file: {draft_path}\n")
    return text, draft_path, report_id
