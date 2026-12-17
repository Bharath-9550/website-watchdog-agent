"""Report and morning summary building. Pure text logic, unit tested."""
from pathlib import Path


def build_report(site_name, url, result, diagnoses):
    """Build a Markdown report body for one run.

    result: dict from checker.check_url. diagnoses: dict of step name to
    diagnosis dict from diagnosis.diagnose.
    """
    lines = []
    status_word = "PASS" if result["status"] == "pass" else "FAIL"
    lines.append(f"# Watchdog report: {site_name}")
    lines.append("")
    lines.append(f"Result: {status_word}")
    lines.append(f"URL: {url}")
    lines.append(f"Duration: {result['duration_ms']} ms, attempts: {result['attempt_count']}")
    meta = result.get("meta") or {}
    if meta.get("title"):
        lines.append(f"Page title: {meta['title']}")
    if meta.get("http_status") is not None:
        lines.append(f"HTTP status: {meta['http_status']}, load time: {meta.get('load_ms', 0)} ms")
    if meta.get("screenshot"):
        lines.append(f"Screenshot: {meta['screenshot']}")
    lines.append("")
    lines.append("## Steps")
    for step in result["steps"]:
        mark = "PASS" if step.ok else "FAIL"
        lines.append(f"- [{mark}] {step.name}: {step.detail}")
    failed = [s for s in result["steps"] if not s.ok]
    findings = [s for s in failed if not getattr(s, "core", True)]
    core_failed = [s for s in failed if getattr(s, "core", True)]
    ordered = core_failed + findings
    if ordered:
        lines.append("")
        lines.append("## Failures and diagnosis" if core_failed else
                     "## Findings (the journey itself completed)")
        for step in ordered:
            diag = diagnoses.get(step.name) or {}
            lines.append(f"### {step.name}")
            lines.append(f"Detail: {step.detail}")
            if diag:
                lines.append(f"Category: {diag.get('category', 'unknown')} "
                             f"(severity {diag.get('severity', 'P2')}, source {diag.get('source', 'unknown')})")
                lines.append(f"Diagnosis: {diag.get('summary', '')}")
            if step.evidence:
                console = step.evidence.get("console_errors") or []
                network = step.evidence.get("network_failures") or []
                if console:
                    lines.append("Console errors:")
                    for err in console[:5]:
                        lines.append(f"  - {err[:200]}")
                if network:
                    lines.append("Failed network requests:")
                    for item in network[:5]:
                        lines.append(f"  - HTTP {item.get('status')} {item.get('url', '')[:200]}")
    lines.append("")
    lines.append("The Watchdog only reports. It does not fix, deploy, delete, or pay.")
    return "\n".join(lines) + "\n"


def build_morning_summary(run_rows, failure_rows_by_run, recurring=None,
                          evidence_paused=False, evidence_error=""):
    """Summarize the latest runs into a short morning brief.

    recurring: optional list from Store.recurring_failures, escalated in
    their own section with the first seen date. evidence_paused: True
    while the monthly evidence upload budget stop is active.
    evidence_error: the latest run's evidence note when any of its
    bucket uploads failed, so a storage problem is named here instead
    of passing silently.
    """
    lines = ["Website Watchdog: morning summary", ""]
    if evidence_paused:
        lines.append("Evidence uploads are paused at the monthly budget. "
                     "Screenshots and report files are being kept on local "
                     "disk. Raise WATCHDOG_EVIDENCE_BUDGET_BYTES or "
                     "WATCHDOG_EVIDENCE_BUDGET_OPS, or wait for the monthly "
                     "reset, to resume uploads.")
        lines.append("")
    if evidence_error:
        lines.append(f"Evidence storage problem in the latest run: {evidence_error}")
        lines.append("")
    if not run_rows:
        lines.append("No runs recorded yet.")
        return "\n".join(lines) + "\n"
    passed = [r for r in run_rows if r["status"] == "pass"]
    failed = [r for r in run_rows if r["status"] == "fail"]
    lines.append(f"Runs considered: {len(run_rows)}. Passed: {len(passed)}. Failed: {len(failed)}.")
    lines.append("")
    if failed:
        lines.append("What broke:")
        for run in failed:
            lines.append(f"- Run {run['id']} (site {run.get('site_id')}), "
                         f"started {run.get('started_at')}, duration {run.get('duration_ms')} ms")
            for failure in failure_rows_by_run.get(run["id"], []):
                lines.append(f"  - {failure['step_name']} [{failure['severity']}]: "
                             f"{(failure.get('diagnosis') or '')[:220]}")
    else:
        lines.append("Everything checked passed. Nothing broke.")
    if recurring:
        lines.append("")
        lines.append("Recurring failures (escalated):")
        for item in recurring:
            lines.append(f"- {item['step_name']} [{item['severity']}]: failed in "
                         f"{item['streak']} consecutive runs of journey "
                         f"{item['journey_id']}, first seen {item['first_seen']}. "
                         "This is no longer a one off, it needs a human.")
    lines.append("")
    lines.append("Full reports are in the Watchdog dashboard. This summary never sends itself.")
    return "\n".join(lines) + "\n"


def write_email_draft(summary_text, drafts_dir, date_label):
    """Write the morning summary as an email draft text file. Never sent."""
    drafts_dir = Path(drafts_dir)
    drafts_dir.mkdir(parents=True, exist_ok=True)
    path = drafts_dir / f"morning-summary-{date_label}.txt"
    content = (
        "To: (fill in before sending)\n"
        f"Subject: Website Watchdog morning summary, {date_label}\n"
        "Status: DRAFT, not sent. Review and approve before sending.\n\n"
        + summary_text
    )
    path.write_text(content, encoding="utf-8")
    return str(path)
