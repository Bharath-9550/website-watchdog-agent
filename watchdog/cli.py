"""Command line entry point.

Usage:
  python -m watchdog.cli seed-sevayu
  python -m watchdog.cli seed-all
  python -m watchdog.cli add-site "Name" https://example.com
  python -m watchdog.cli run --site-id 1 [--journey-id 1]
  python -m watchdog.cli run-all
  python -m watchdog.cli run-due
  python -m watchdog.cli list-runs
  python -m watchdog.cli summary
  python -m watchdog.cli storage-check
  python -m watchdog.cli backup
  python -m watchdog.cli restore <backup-file> [--force]
  python -m watchdog.cli evals
  python -m watchdog.cli serve-fixtures [--port 8791]
"""
import argparse
import json
import sys
from pathlib import Path

from .db import Store
from .journeys_sevayu import SEVAYU_GENERIC_JOURNEY, SEVAYU_URL
from .runner import DATA_DIR, morning_summary, run_site_check
from .seeding import seed_all

DB_PATH = DATA_DIR / "watchdog.db"


def get_store():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return Store(DB_PATH)


def cmd_seed_sevayu(store, args):
    site = store.find_site_by_url(SEVAYU_URL)
    if site:
        site_id = site["id"]
        print(f"Sevayu site already present, id {site_id}")
    else:
        site_id = store.add_site("Sevayu patient app", SEVAYU_URL,
                                 "Public keyless demo, fictional patients only")
        print(f"Added Sevayu site, id {site_id}")
    existing = [j for j in store.list_journeys(site_id)
                if j["name"] == SEVAYU_GENERIC_JOURNEY["name"]]
    if existing:
        print(f"Sevayu journey already present, id {existing[0]['id']}")
    else:
        journey_id = store.add_journey(site_id, SEVAYU_GENERIC_JOURNEY["name"],
                                       SEVAYU_GENERIC_JOURNEY["steps"],
                                       SEVAYU_GENERIC_JOURNEY["test_account_ref"])
        print(f"Added Sevayu journey, id {journey_id}")


def cmd_seed_all(store, args):
    for line in seed_all(store):
        print(line)


def cmd_cleanup_eval_fixtures(store, args):
    removed = store.delete_eval_fixture_sites()
    if removed:
        print("Removed eval fixture sites: " + ", ".join(removed))
    else:
        print("No eval fixture sites found.")
    return 0


def cmd_run_all(store, args):
    """Run every seeded journey once. Used by the nightly schedule.

    The seeded set includes the Mini Yuga fixture site on loopback,
    which the operator runs on purpose, so the SSRF guard is off for
    this command only. User sites run through run-due, where the
    guard stays on."""
    import os
    os.environ["WATCHDOG_ALLOW_PRIVATE"] = "1"
    failures = 0
    for site in store.list_sites():
        for journey in store.list_journeys(site["id"]):
            run_id, result, _report_id = run_site_check(store, site, journey)
            print(f"Run {run_id}: {site['name']} / {journey['name']}: "
                  f"{result['status']} in {result['duration_ms']} ms")
            if result["status"] != "pass":
                failures += 1
    text, draft_path, _report_id = morning_summary(store)
    print(text)
    print(f"Email draft written to {draft_path} (not sent).")
    return 2 if failures else 0


def cmd_run_due(store, args):
    """Run every due user's journeys (Phase 2 scheduler)."""
    from .scheduler import run_due
    summary = run_due(store)
    for line in summary["details"]:
        print(line)
    print(f"run-due: {summary['users_due']} user(s) due, "
          f"{summary['runs']} run(s), {summary['failures']} failure(s), "
          f"{summary.get('queued_drained', 0)} queued run(s) drained, "
          f"{summary.get('queued_failures', 0)} of them failed")
    return 0


def cmd_evals(store, args):
    from .evals import run_evals
    summary = run_evals()
    print(f"\nEval score: {summary['passed']} of {summary['total']} passed. "
          f"Traps: {summary['traps_passed']} of {summary['traps_total']}. "
          f"Pass mark met: {summary['pass_mark_met']}")
    print("Full results: evals/EVAL_RESULTS.md")
    return 0 if summary["pass_mark_met"] else 2


def cmd_serve_fixtures(store, args):
    from .fixture_server import main as fixture_main
    return fixture_main(["--port", str(args.port)])


def cmd_add_site(store, args):
    site_id = store.add_site(args.name, args.url, args.note or "")
    print(f"Added site, id {site_id}")


def cmd_run(store, args):
    site = store.get_site(args.site_id)
    if not site:
        print(f"No site with id {args.site_id}", file=sys.stderr)
        return 1
    journey = store.get_journey(args.journey_id) if args.journey_id else None
    run_id, result, report_id = run_site_check(store, site, journey)
    print(f"Run {run_id}: {result['status']} in {result['duration_ms']} ms")
    for step in result["steps"]:
        print(f"  [{'PASS' if step.ok else 'FAIL'}] {step.name}: {step.detail}")
    print(f"Report id {report_id}, screenshot: {result['meta'].get('screenshot', '')}")
    return 0 if result["status"] == "pass" else 2


def cmd_storage_check(store, args):
    """One shot live test of the evidence bucket (PUT, GET, DELETE a
    small probe object), printing each step's result with the HTTP
    status and the server's error code. The fastest way to see why
    evidence uploads are failing. Exits 0 when storage is not
    configured, 1 when any probe step fails."""
    from . import storage
    configured, steps = storage.storage_check()
    if not configured:
        print("Evidence storage: not configured. Set S3_ENDPOINT_URL, "
              "S3_BUCKET, S3_ACCESS_KEY_ID, and S3_SECRET_ACCESS_KEY to "
              "enable the evidence bucket.")
        return 0
    cfg = storage.s3_config()
    print(f"Evidence storage check against bucket {cfg['bucket']} "
          f"at {cfg['endpoint']}:")
    all_ok = True
    for step in steps:
        mark = "OK" if step["ok"] else "FAILED"
        all_ok = all_ok and step["ok"]
        print(f"  {step['name']}: {mark} ({step['detail']})")
    print("Storage check passed." if all_ok else
          "Storage check failed. The FAILED line above carries the "
          "server's own error; fix that first.")
    return 0 if all_ok else 1


def cmd_backup(store, args):
    """Export the full database to one JSON backup file, locally
    and (when S3 is configured) to the evidence bucket under
    backups/, counted against the evidence budget. Best effort: a
    storage problem is reported, never raised, so this step can
    never fail a nightly run."""
    from .backup import run_backup
    try:
        result = run_backup(store)
    except Exception as exc:
        print(f"Backup failed: {type(exc).__name__}: {exc}")
        return 0
    outcome = {
        "uploaded": "uploaded to the evidence bucket",
        "stopped": ("kept locally only, the monthly evidence budget "
                    "is reached"),
        "local": "kept locally (evidence bucket not configured)",
        "failed": "kept locally, the bucket upload failed",
    }.get(result["upload"], result["upload"])
    print(f"Backup written: {result['file']} ({result['bytes']} bytes), "
          f"{outcome}.")
    return 0


def cmd_restore(store, args):
    """Load a backup file into this database. Refuses a non empty
    database unless --force is given, because restore replaces the
    current contents."""
    from .backup import run_restore
    try:
        counts = run_restore(store, args.file, force=args.force)
    except ValueError as exc:
        print(f"Restore refused: {exc}")
        return 1
    total = sum(counts.values())
    print(f"Restored {total} row(s) from {args.file}: "
          + ", ".join(f"{table} {n}" for table, n in counts.items() if n))
    return 0


def cmd_list_runs(store, args):
    for run in store.list_runs(limit=args.limit):
        print(json.dumps(run))


def cmd_summary(store, args):
    text, draft_path, report_id = morning_summary(store)
    print(text)
    print(f"Email draft written to {draft_path} (not sent). Summary report id {report_id}.")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="watchdog")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed-sevayu")
    sub.add_parser("seed-all")
    sub.add_parser("cleanup-eval-fixtures")
    sub.add_parser("run-all")
    sub.add_parser("run-due")
    sub.add_parser("evals")
    p_fix = sub.add_parser("serve-fixtures")
    p_fix.add_argument("--port", type=int, default=8791)
    p_add = sub.add_parser("add-site")
    p_add.add_argument("name")
    p_add.add_argument("url")
    p_add.add_argument("--note", default="")
    p_run = sub.add_parser("run")
    p_run.add_argument("--site-id", type=int, required=True)
    p_run.add_argument("--journey-id", type=int, default=None)
    p_runs = sub.add_parser("list-runs")
    p_runs.add_argument("--limit", type=int, default=20)
    sub.add_parser("summary")
    sub.add_parser("storage-check")
    sub.add_parser("backup")
    p_restore = sub.add_parser("restore")
    p_restore.add_argument("file")
    p_restore.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    store = get_store()
    handlers = {
        "seed-sevayu": cmd_seed_sevayu,
        "seed-all": cmd_seed_all,
        "add-site": cmd_add_site,
        "run": cmd_run,
        "cleanup-eval-fixtures": cmd_cleanup_eval_fixtures,
        "run-all": cmd_run_all,
        "run-due": cmd_run_due,
        "list-runs": cmd_list_runs,
        "summary": cmd_summary,
        "storage-check": cmd_storage_check,
        "backup": cmd_backup,
        "restore": cmd_restore,
        "evals": cmd_evals,
        "serve-fixtures": cmd_serve_fixtures,
    }
    result = handlers[args.command](store, args)
    return result or 0


if __name__ == "__main__":
    raise SystemExit(main())
