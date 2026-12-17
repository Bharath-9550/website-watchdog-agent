"""Run orchestration: check, store, diagnose, report, summarize."""
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from . import checker, diagnosis, reporting, storage
from .storage import DATA_DIR, DRAFTS_DIR, REPORTS_DIR, SCREENSHOTS_DIR

__all__ = ["DATA_DIR", "DRAFTS_DIR", "REPORTS_DIR", "SCREENSHOTS_DIR",
           "run_site_check", "morning_summary"]


def _ssrf_blocked_result(store, site, journey, run_id, error):
    """Record a run that the SSRF guard stopped before any fetch."""
    step = checker.StepResult(
        "ssrf_guard", False,
        f"blocked: {error}. The Watchdog did not fetch this URL.",
        {"step_name": "ssrf_guard", "page_text": "", "console_errors": [],
         "network_failures": [], "http_status": None,
         "error": f"blocked: {error}", "duration_ms": 0})
    result = {"url": site["base_url"], "status": "fail", "duration_ms": 0,
              "attempt_count": 1, "steps": [step], "meta": {}}
    diag = diagnosis.diagnose(step.evidence)
    store.add_failure(run_id, step.name, diagnosis=f"[{diag.get('category')}] "
                      f"{diag.get('summary')}", severity=diag.get("severity", "P2"))
    store.finish_run(run_id, "fail", 0, 1)
    body = reporting.build_report(site["name"], site["base_url"], result,
                                  {step.name: diag})
    report_id = store.add_report(
        run_id, f"Watchdog report for {site['name']}, run {run_id}", body)
    return run_id, result, report_id


def _evidence_note(details):
    """One line recording how a run's evidence was stored, from the
    per file upload outcomes. Names the mode, how many uploads
    succeeded, and the last failure reason when any upload failed."""
    uploaded = sum(1 for d in details if d["outcome"] == "uploaded")
    failed = [d for d in details if d["outcome"] == "failed"]
    if any(d["outcome"] == "stopped" for d in details):
        # The monthly evidence budget is reached. Label the report
        # so anyone reading it knows why its evidence is local.
        return ("Evidence storage: local disk. The monthly evidence "
                "upload budget was reached, so this run's screenshot "
                "and report file were kept on local disk instead of "
                "the evidence bucket.")
    if failed:
        return (f"Evidence storage: bucket upload failed. {uploaded} of "
                f"{len(details)} uploads succeeded. Last error: "
                f"{failed[-1]['error']}. The files are on local disk. "
                f"Run python -m watchdog.cli storage-check to see the "
                f"bucket error live.")
    return (f"Evidence storage: bucket. {uploaded} of {len(details)} "
            f"uploads succeeded.")


def run_site_check(store, site, journey=None, headless=True, run_id=None):
    """Run one check for a site, optionally with journey steps.

    Saves the run, any failures with evidence, and one report.
    Returns (run_id, result, report_id). When run_id is given (the
    scheduler queues first), that queued row is executed instead of
    creating a new one.

    Before any fetch, the site URL passes the SSRF guard, unless the
    operator turned it off for local fixture work with
    WATCHDOG_ALLOW_PRIVATE=1. A blocked URL is recorded as a failed
    run with an ssrf_guard step, never fetched.
    """
    for folder in (SCREENSHOTS_DIR, REPORTS_DIR, DRAFTS_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    if run_id is None:
        run_id = store.start_run(site["id"], journey["id"] if journey else None)
    else:
        store.start_existing_run(run_id)
    from .security import validate_public_url
    ok, error = validate_public_url(site["base_url"])
    if not ok:
        return _ssrf_blocked_result(store, site, journey, run_id, error)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    screenshot_path = SCREENSHOTS_DIR / f"run-{run_id}-{stamp}.png"
    journey_arg = None
    if journey:
        journey_arg = {"steps": journey["steps"], "config": journey.get("config") or {}}
    cred_env = {}
    ciphertext = site.get("cred_ciphertext") or ""
    if ciphertext:
        from .crypto import decrypt_credential
        try:
            creds = json.loads(decrypt_credential(ciphertext) or "{}")
        except Exception:
            creds = {}
        if creds.get("username"):
            cred_env["WATCHDOG_SITE_USER"] = creds["username"]
        if creds.get("password"):
            cred_env["WATCHDOG_SITE_PASS"] = creds["password"]
    saved_env = {k: os.environ.get(k) for k in cred_env}
    os.environ.update(cred_env)
    try:
        result = checker.check_url(site["base_url"], screenshot_path=str(screenshot_path),
                                   journey_steps=journey_arg, headless=headless)
    finally:
        for key, old in saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
    owner_id = site.get("user_id")
    diagnoses = {}
    for step in result["steps"]:
        if not step.ok:
            diag = diagnosis.diagnose(step.evidence or {"step_name": step.name},
                                      store=store, user_id=owner_id)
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
    if storage.s3_enabled():
        # The worker and the web service are different machines in the
        # deployment, and the web disk is temporary: copy the evidence
        # to the bucket so the report page can serve it later. Uploads
        # are budget counted, and a failed or budget stopped upload
        # never fails the run; the files are already on local disk.
        # The outcome is recorded on the run and in the report, so a
        # silent storage failure can no longer hide: the report says
        # how many uploads landed and, on failure, the server's error.
        details = [
            storage.evidence_upload_detailed("screenshots", screenshot_path, store=store),
            storage.evidence_upload_detailed("reports", report_file, store=store),
        ]
        note = _evidence_note(details)
        store.set_run_evidence_note(run_id, note)
        body = body + "\n" + note + "\n"
        store.update_report_body(report_id, body)
        if any(d["outcome"] in ("stopped", "failed") for d in details):
            # The evidence lives on local disk in these cases, so the
            # local report file carries the note too. On a clean
            # upload the local file stays byte identical to what was
            # uploaded, and the note lives in the stored report.
            with report_file.open("a", encoding="utf-8") as handle:
                handle.write("\n" + note + "\n")
    else:
        store.set_run_evidence_note(
            run_id, "Evidence storage: local disk. Object storage is "
                    "not configured.")
    if result["status"] != "pass" and owner_id:
        try:
            from . import notify
            owner = store.get_user(owner_id)
            failures = store.list_failures(run_id)
            if owner and failures:
                notify.notify_failure(store, owner, site, run_id, failures,
                                      base_url=os.environ.get("WATCHDOG_BASE_URL", ""))
        except Exception as exc:
            print(f"[runner] failure notification skipped: {exc}")
    return run_id, result, report_id


def morning_summary(store, limit=10, user_id=None):
    """Build the morning summary, store it as a report, write an email draft.

    With user_id, the summary covers only that user's runs and the
    stored report belongs to them. Without it, the legacy single user
    behavior is unchanged."""
    runs = store.list_runs(limit=limit, user_id=user_id)
    failures_by_run = {r["id"]: store.list_failures(r["id"]) for r in runs}
    try:
        recurring = store.recurring_failures(user_id=user_id)
    except Exception:
        recurring = []
    evidence_paused = storage.evidence_budget_status(store)["stopped"]
    evidence_error = ""
    if runs:
        latest_note = runs[0].get("evidence_note") or ""
        if "upload failed" in latest_note:
            evidence_error = latest_note
    text = reporting.build_morning_summary(runs, failures_by_run, recurring=recurring,
                                           evidence_paused=evidence_paused,
                                           evidence_error=evidence_error)
    date_label = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    draft_path = reporting.write_email_draft(text, DRAFTS_DIR, date_label)
    report_id = store.add_report(None, f"Morning summary, {date_label}",
                                 text + f"\nEmail draft file: {draft_path}\n",
                                 user_id=user_id)
    return text, draft_path, report_id
