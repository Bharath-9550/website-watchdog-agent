"""SQLite storage for the local demo.

The schema mirrors the spec data model (sites, journeys, runs, failures,
reports) so it can move to PostgreSQL later with only the connection layer
changed. No passwords are ever stored here: journeys keep only a reference
name for a test account, never a raw credential.
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    owner_note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journeys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    name TEXT NOT NULL,
    steps_json TEXT NOT NULL DEFAULT '[]',
    test_account_ref TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    journey_id INTEGER REFERENCES journeys(id),
    site_id INTEGER REFERENCES sites(id),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    duration_ms INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS failures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    step_name TEXT NOT NULL,
    screenshot_path TEXT DEFAULT '',
    console_log TEXT DEFAULT '',
    network_log TEXT DEFAULT '',
    diagnosis TEXT DEFAULT '',
    severity TEXT DEFAULT 'P2',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES runs(id),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL
);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def add_site(self, name, base_url, owner_note=""):
        cur = self.conn.execute(
            "INSERT INTO sites (name, base_url, owner_note, created_at) VALUES (?, ?, ?, ?)",
            (name, base_url, owner_note, now_iso()),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_site(self, site_id):
        row = self.conn.execute("SELECT * FROM sites WHERE id = ?", (site_id,)).fetchone()
        return dict(row) if row else None

    def find_site_by_url(self, base_url):
        row = self.conn.execute("SELECT * FROM sites WHERE base_url = ?", (base_url,)).fetchone()
        return dict(row) if row else None

    def list_sites(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM sites ORDER BY id")]

    def add_journey(self, site_id, name, steps, test_account_ref=""):
        cur = self.conn.execute(
            "INSERT INTO journeys (site_id, name, steps_json, test_account_ref) VALUES (?, ?, ?, ?)",
            (site_id, name, json.dumps(steps), test_account_ref),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_journey(self, journey_id):
        row = self.conn.execute("SELECT * FROM journeys WHERE id = ?", (journey_id,)).fetchone()
        if not row:
            return None
        return self._journey_row(row)

    def list_journeys(self, site_id=None):
        if site_id:
            rows = self.conn.execute("SELECT * FROM journeys WHERE site_id = ? ORDER BY id", (site_id,))
        else:
            rows = self.conn.execute("SELECT * FROM journeys ORDER BY id")
        return [self._journey_row(r) for r in rows]

    @staticmethod
    def _journey_row(row):
        """A journey's steps_json may be a plain list of steps, or a dict
        with steps and config keys. Both shapes are supported."""
        data = dict(row)
        parsed = json.loads(data.pop("steps_json") or "[]")
        if isinstance(parsed, dict):
            data["steps"] = parsed.get("steps", [])
            data["config"] = parsed.get("config", {})
        else:
            data["steps"] = parsed
            data["config"] = {}
        return data

    def start_run(self, site_id, journey_id=None):
        cur = self.conn.execute(
            "INSERT INTO runs (journey_id, site_id, started_at, status) VALUES (?, ?, ?, 'running')",
            (journey_id, site_id, now_iso()),
        )
        self.conn.commit()
        return cur.lastrowid

    def finish_run(self, run_id, status, duration_ms, attempt_count=1):
        self.conn.execute(
            "UPDATE runs SET status = ?, finished_at = ?, duration_ms = ?, attempt_count = ? WHERE id = ?",
            (status, now_iso(), duration_ms, attempt_count, run_id),
        )
        self.conn.commit()

    def add_failure(self, run_id, step_name, screenshot_path="", console_log="",
                    network_log="", diagnosis="", severity="P2"):
        cur = self.conn.execute(
            "INSERT INTO failures (run_id, step_name, screenshot_path, console_log, network_log,"
            " diagnosis, severity, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, step_name, screenshot_path, console_log, network_log, diagnosis, severity, now_iso()),
        )
        self.conn.commit()
        return cur.lastrowid

    def list_failures(self, run_id):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM failures WHERE run_id = ? ORDER BY id", (run_id,))]

    def list_all_failures(self, limit=200):
        return [dict(r) for r in self.conn.execute(
            "SELECT f.*, r.site_id AS site_id, r.journey_id AS journey_id, "
            "r.started_at AS run_started_at FROM failures f "
            "JOIN runs r ON r.id = f.run_id ORDER BY f.id DESC LIMIT ?", (limit,))]

    def recurring_failures(self, threshold=3):
        """Failures that repeat across the last `threshold` consecutive
        runs of the same journey, escalated with their first seen date.

        Returns a list of dicts: journey_id, step_name, severity,
        first_seen, streak (number of consecutive runs).
        """
        out = []
        journey_ids = [r[0] for r in self.conn.execute(
            "SELECT DISTINCT journey_id FROM runs WHERE journey_id IS NOT NULL")]
        for journey_id in journey_ids:
            runs = [dict(r) for r in self.conn.execute(
                "SELECT * FROM runs WHERE journey_id = ? ORDER BY id DESC LIMIT ?",
                (journey_id, threshold))]
            if len(runs) < threshold:
                continue
            per_run_steps = []
            for run in runs:
                steps = {f["step_name"]: f for f in self.list_failures(run["id"])}
                per_run_steps.append(steps)
            common = set(per_run_steps[0])
            for steps in per_run_steps[1:]:
                common &= set(steps)
            for step_name in sorted(common):
                first_seen = min(per_run_steps[i][step_name]["created_at"]
                                 for i in range(len(runs)))
                out.append({
                    "journey_id": journey_id,
                    "step_name": step_name,
                    "severity": per_run_steps[0][step_name]["severity"],
                    "first_seen": first_seen,
                    "streak": len(runs),
                })
        return out

    def add_report(self, run_id, title, body, status="draft"):
        cur = self.conn.execute(
            "INSERT INTO reports (run_id, title, body, status, created_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, title, body, status, now_iso()),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_report(self, report_id):
        row = self.conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
        return dict(row) if row else None

    def list_reports(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM reports ORDER BY id DESC")]

    def list_runs(self, limit=50):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]

    def last_run_for_site(self, site_id):
        row = self.conn.execute(
            "SELECT * FROM runs WHERE site_id = ? ORDER BY id DESC LIMIT 1", (site_id,)).fetchone()
        return dict(row) if row else None
