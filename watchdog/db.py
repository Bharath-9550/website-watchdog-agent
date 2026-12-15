"""Storage layer: SQLite locally, PostgreSQL when deployed.

The schema mirrors the spec data model (sites, journeys, runs, failures,
reports) on both backends. Backend choice:

1. If the DATABASE_URL environment variable is set to a postgres:// or
   postgresql:// URL, the store uses PostgreSQL through psycopg.
2. Otherwise it uses a local SQLite file, which is the default for local
   runs and for the unit tests, so nothing about local behavior changes.

No passwords are ever stored here: journeys keep only a reference name
for a test account, never a raw credential.

Port notes: the SQL in this module uses ? placeholders and no literal
percent signs, so the Postgres path can translate placeholders safely.
Inserts return the new row id on both backends (lastrowid on SQLite,
RETURNING id on Postgres).
"""
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SQLITE_SCHEMA = """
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

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    base_url TEXT NOT NULL,
    owner_note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS journeys (
    id SERIAL PRIMARY KEY,
    site_id INTEGER NOT NULL REFERENCES sites(id),
    name TEXT NOT NULL,
    steps_json TEXT NOT NULL DEFAULT '[]',
    test_account_ref TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS runs (
    id SERIAL PRIMARY KEY,
    journey_id INTEGER REFERENCES journeys(id),
    site_id INTEGER REFERENCES sites(id),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    duration_ms INTEGER,
    attempt_count INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS failures (
    id SERIAL PRIMARY KEY,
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
    id SERIAL PRIMARY KEY,
    run_id INTEGER REFERENCES runs(id),
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL
);
"""


def is_postgres_url(url):
    return bool(url) and str(url).startswith(("postgres://", "postgresql://"))


def database_url_from_env():
    return os.environ.get("DATABASE_URL", "")


def schema_for(backend):
    return POSTGRES_SCHEMA if backend == "postgres" else SQLITE_SCHEMA


def translate_placeholders(sql):
    """SQLite uses ? placeholders, psycopg uses %s. The SQL written in
    this module contains no literal ? or % characters, so a plain
    replace is exact."""
    return sql.replace("?", "%s")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path=None, database_url=None):
        url = database_url if database_url is not None else database_url_from_env()
        if is_postgres_url(url):
            self.backend = "postgres"
            self.db_path = None
            import psycopg
            from psycopg.rows import dict_row
            self.conn = psycopg.connect(url, row_factory=dict_row)
            for statement in POSTGRES_SCHEMA.split(";"):
                statement = statement.strip()
                if statement:
                    self.conn.execute(statement)
            self.conn.commit()
        else:
            self.backend = "sqlite"
            if db_path is None:
                from .storage import DATA_DIR
                db_path = DATA_DIR / "watchdog.db"
            self.db_path = str(db_path)
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self.conn.row_factory = sqlite3.Row
            self.conn.executescript(SQLITE_SCHEMA)
            self.conn.commit()

    def _execute(self, sql, params=()):
        if self.backend == "postgres":
            return self.conn.execute(translate_placeholders(sql), params)
        return self.conn.execute(sql, params)

    def _insert(self, sql, params=()):
        if self.backend == "postgres":
            row = self._execute(sql + " RETURNING id", params).fetchone()
            self.conn.commit()
            return row["id"]
        cur = self._execute(sql, params)
        self.conn.commit()
        return cur.lastrowid

    def _fetchone(self, sql, params=()):
        row = self._execute(sql, params).fetchone()
        return dict(row) if row else None

    def _fetchall(self, sql, params=()):
        return [dict(r) for r in self._execute(sql, params).fetchall()]

    def add_site(self, name, base_url, owner_note=""):
        return self._insert(
            "INSERT INTO sites (name, base_url, owner_note, created_at) VALUES (?, ?, ?, ?)",
            (name, base_url, owner_note, now_iso()),
        )

    def get_site(self, site_id):
        return self._fetchone("SELECT * FROM sites WHERE id = ?", (site_id,))

    def find_site_by_url(self, base_url):
        return self._fetchone("SELECT * FROM sites WHERE base_url = ?", (base_url,))

    def list_sites(self):
        return self._fetchall("SELECT * FROM sites ORDER BY id")

    def add_journey(self, site_id, name, steps, test_account_ref=""):
        return self._insert(
            "INSERT INTO journeys (site_id, name, steps_json, test_account_ref) VALUES (?, ?, ?, ?)",
            (site_id, name, json.dumps(steps), test_account_ref),
        )

    def update_journey_steps(self, journey_id, steps):
        self._execute(
            "UPDATE journeys SET steps_json = ? WHERE id = ?",
            (json.dumps(steps), journey_id),
        )
        self.conn.commit()

    def get_journey(self, journey_id):
        row = self._fetchone("SELECT * FROM journeys WHERE id = ?", (journey_id,))
        if not row:
            return None
        return self._journey_row(row)

    def list_journeys(self, site_id=None):
        if site_id:
            rows = self._fetchall("SELECT * FROM journeys WHERE site_id = ? ORDER BY id", (site_id,))
        else:
            rows = self._fetchall("SELECT * FROM journeys ORDER BY id")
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

    def start_run(self, site_id, journey_id=None, status="running"):
        return self._insert(
            "INSERT INTO runs (journey_id, site_id, started_at, status) VALUES (?, ?, ?, ?)",
            (journey_id, site_id, now_iso(), status),
        )

    def queue_run(self, site_id, journey_id=None):
        """Record a run as queued without executing it. Used in deployed
        mode, where the browser runner is a separate worker and the web
        service must not launch browsers inside request handling."""
        return self.start_run(site_id, journey_id, status="queued")

    def finish_run(self, run_id, status, duration_ms, attempt_count=1):
        self._execute(
            "UPDATE runs SET status = ?, finished_at = ?, duration_ms = ?, attempt_count = ? WHERE id = ?",
            (status, now_iso(), duration_ms, attempt_count, run_id),
        )
        self.conn.commit()

    def add_failure(self, run_id, step_name, screenshot_path="", console_log="",
                    network_log="", diagnosis="", severity="P2"):
        return self._insert(
            "INSERT INTO failures (run_id, step_name, screenshot_path, console_log, network_log,"
            " diagnosis, severity, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, step_name, screenshot_path, console_log, network_log, diagnosis, severity, now_iso()),
        )

    def set_failure_created_at(self, failure_id, created_at):
        """Test support: backdate a failure row. Used by the eval suite
        to build recurring failure history with known dates."""
        self._execute(
            "UPDATE failures SET created_at = ? WHERE id = ?",
            (created_at, failure_id),
        )
        self.conn.commit()

    def list_failures(self, run_id):
        return self._fetchall(
            "SELECT * FROM failures WHERE run_id = ? ORDER BY id", (run_id,))

    def list_all_failures(self, limit=200):
        return self._fetchall(
            "SELECT f.*, r.site_id AS site_id, r.journey_id AS journey_id, "
            "r.started_at AS run_started_at FROM failures f "
            "JOIN runs r ON r.id = f.run_id ORDER BY f.id DESC LIMIT ?", (limit,))

    def recurring_failures(self, threshold=3):
        """Failures that repeat across the last `threshold` consecutive
        runs of the same journey, escalated with their first seen date.

        Returns a list of dicts: journey_id, step_name, severity,
        first_seen, streak (number of consecutive runs).
        """
        out = []
        journey_ids = [r["journey_id"] for r in self._fetchall(
            "SELECT DISTINCT journey_id FROM runs WHERE journey_id IS NOT NULL")]
        for journey_id in journey_ids:
            runs = self._fetchall(
                "SELECT * FROM runs WHERE journey_id = ? ORDER BY id DESC LIMIT ?",
                (journey_id, threshold))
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
        return self._insert(
            "INSERT INTO reports (run_id, title, body, status, created_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, title, body, status, now_iso()),
        )

    def get_report(self, report_id):
        return self._fetchone("SELECT * FROM reports WHERE id = ?", (report_id,))

    def list_reports(self):
        return self._fetchall("SELECT * FROM reports ORDER BY id DESC")

    def list_runs(self, limit=50):
        return self._fetchall(
            "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))

    def last_run_for_site(self, site_id):
        return self._fetchone(
            "SELECT * FROM runs WHERE site_id = ? ORDER BY id DESC LIMIT 1", (site_id,))
