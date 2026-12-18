"""Whole database backups (Phase 3).

`python -m watchdog.cli backup` exports every table to one JSON
file named backup-YYYYMMDD-HHMM.json (UTC). Where it lands follows
the evidence storage pattern:

1. The file is always written under the local storage dir, in a
   backups folder next to the screenshots and reports.
2. When S3 is configured, it is also uploaded to the evidence
   bucket under backups/<name>, routed through
   storage.evidence_upload with the store attached, so the monthly
   evidence budget counts it and the hard stop applies to backups
   exactly as it does to screenshots.

A backup is best effort by design: it prints what happened and
returns a status, and a storage failure never raises, so the
nightly workflow step can fail soft and a backup problem can never
fail a journey run.

Restore is the matching CLI command, `python -m watchdog.cli
restore <file>`: it loads a backup into an empty database and
refuses a non empty one unless --force is passed. See DEPLOY.md.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

from . import storage


def backups_dir():
    """The local backups folder, resolved at call time from the
    storage module so tests can redirect the storage root."""
    return Path(storage.STORAGE_DIR) / "backups"


def backup_filename(now=None):
    now = now or datetime.now(timezone.utc)
    return now.strftime("backup-%Y%m%d-%H%M.json")


def run_backup(store, now=None):
    """Export the database and store the file. Returns a result
    dict: file (the local path), name, bytes, and upload (the
    evidence_upload outcome: uploaded, stopped, local, or failed).
    Never raises for a storage problem."""
    data = store.export_all()
    payload = json.dumps(data, indent=2, default=str).encode("utf-8")
    folder = backups_dir()
    folder.mkdir(parents=True, exist_ok=True)
    name = backup_filename(now)
    path = folder / name
    path.write_bytes(payload)
    upload = "local"
    if storage.s3_enabled():
        try:
            upload = storage.evidence_upload("backups", path, store=store)
        except Exception:
            upload = "failed"
    return {"file": str(path), "name": name, "bytes": len(payload),
            "upload": upload}


def run_restore(store, file_path, force=False):
    """Load a backup file into the store. Raises ValueError with a
    readable message for a bad file or a non empty target without
    force; the CLI turns that into a refusal, not a traceback."""
    path = Path(file_path)
    if not path.exists():
        raise ValueError(f"backup file not found: {file_path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"backup file is not valid JSON: {exc}")
    return store.restore_all(data, force=force)
