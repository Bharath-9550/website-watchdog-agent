"""File storage locations, behind one config setting.

All runtime files (the local SQLite database, screenshots, report files,
and email drafts) live under one root directory. Locally that root is the
project folder. In a deployment, set the STORAGE_DIR environment variable
to a writable path.

Phase 1 note: files still live on local disk. Because every path in the
codebase is derived from this module, moving screenshots and reports to
object storage (Cloudflare R2 or S3) later is a change to this module
plus the two file serving spots, not a sweep through the codebase.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STORAGE_DIR = Path(os.environ.get("STORAGE_DIR") or BASE_DIR)

DATA_DIR = STORAGE_DIR / "data"
SCREENSHOTS_DIR = STORAGE_DIR / "screenshots"
REPORTS_DIR = STORAGE_DIR / "reports"
DRAFTS_DIR = STORAGE_DIR / "drafts"


def ensure_dirs():
    for folder in (DATA_DIR, SCREENSHOTS_DIR, REPORTS_DIR, DRAFTS_DIR):
        folder.mkdir(parents=True, exist_ok=True)
