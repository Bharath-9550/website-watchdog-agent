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
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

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
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    timezone TEXT DEFAULT 'UTC',
    run_hour INTEGER NOT NULL DEFAULT 3,
    alerts_enabled INTEGER NOT NULL DEFAULT 1,
    summary_enabled INTEGER NOT NULL DEFAULT 1,
    unsubscribed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    purpose TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'info',
    sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_counters (
    user_id INTEGER NOT NULL,
    month TEXT NOT NULL,
    gemini_calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, month)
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
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    timezone TEXT DEFAULT 'UTC',
    run_hour INTEGER NOT NULL DEFAULT 3,
    alerts_enabled INTEGER NOT NULL DEFAULT 1,
    summary_enabled INTEGER NOT NULL DEFAULT 1,
    unsubscribed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_tokens (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    purpose TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id SERIAL PRIMARY KEY,
    user_id INTEGER,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'info',
    sent INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_counters (
    user_id INTEGER NOT NULL,
    month TEXT NOT NULL,
    gemini_calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, month)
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


# Columns added in Phase 2. CREATE TABLE IF NOT EXISTS does not alter
# tables that already exist on the live database, so these are applied
# additively at Store init when missing. Defaults keep old rows valid;
# unowned rows are claimed by the bootstrap owner at startup.
EXTRA_COLUMNS = {
    "sites": {
        "user_id": "INTEGER",
        "permission_confirmed": "INTEGER NOT NULL DEFAULT 0",
        "test_door": "TEXT DEFAULT 'none'",
        "staging_url": "TEXT DEFAULT ''",
        "cred_ciphertext": "TEXT DEFAULT ''",
    },
    "runs": {"user_id": "INTEGER",
             "evidence_note": "TEXT DEFAULT ''"},
    "reports": {"user_id": "INTEGER"},
    "usage_counters": {
        "evidence_puts": "INTEGER NOT NULL DEFAULT 0",
        "evidence_bytes": "INTEGER NOT NULL DEFAULT 0",
    },
    # Phase 3: billing state on the user row. plan is free unless a
    # verified Stripe webhook says otherwise; the two Stripe ids are
    # opaque references from Stripe, never secrets.
    "users": {
        "plan": "TEXT DEFAULT 'free'",
        "stripe_customer_id": "TEXT DEFAULT ''",
        "stripe_subscription_id": "TEXT DEFAULT ''",
    },
}

# Evidence uploads go to one shared bucket for the whole service, so
# their monthly usage is tracked on a single global counter row with
# this sentinel user id. Real user ids start at 1, and delete_user
# only ever removes the deleting user's own row.
GLOBAL_USAGE_USER_ID = 0


def current_month():
    return datetime.now(timezone.utc).strftime("%Y-%m")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, db_path=None, database_url=None):
        # One connection is shared by the web service and by the
        # scheduler's worker threads. Neither sqlite3 nor psycopg
        # connections tolerate concurrent statements, so every
        # statement (and every execute plus fetch pair) runs under
        # this lock; cursors themselves are per call objects.
        self._lock = threading.RLock()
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
            self._ensure_extra_columns()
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
            self._ensure_extra_columns()

    def _execute(self, sql, params=()):
        with self._lock:
            if self.backend == "postgres":
                return self.conn.execute(translate_placeholders(sql), params)
            return self.conn.execute(sql, params)

    def _insert(self, sql, params=()):
        with self._lock:
            if self.backend == "postgres":
                row = self._execute(sql + " RETURNING id", params).fetchone()
                self.conn.commit()
                return row["id"]
            cur = self._execute(sql, params)
            self.conn.commit()
            return cur.lastrowid

    def _fetchone(self, sql, params=()):
        with self._lock:
            row = self._execute(sql, params).fetchone()
            return dict(row) if row else None

    def _fetchall(self, sql, params=()):
        with self._lock:
            return [dict(r) for r in self._execute(sql, params).fetchall()]

    def add_site(self, name, base_url, owner_note="", user_id=None,
                 permission_confirmed=0, test_door="none", staging_url="",
                 cred_ciphertext=""):
        return self._insert(
            "INSERT INTO sites (name, base_url, owner_note, created_at, user_id,"
            " permission_confirmed, test_door, staging_url, cred_ciphertext)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (name, base_url, owner_note, now_iso(), user_id,
             permission_confirmed, test_door, staging_url, cred_ciphertext),
        )

    def get_site(self, site_id, user_id=None):
        if user_id is None:
            return self._fetchone("SELECT * FROM sites WHERE id = ?", (site_id,))
        return self._fetchone(
            "SELECT * FROM sites WHERE id = ? AND user_id = ?", (site_id, user_id))

    def find_site_by_url(self, base_url, user_id=None):
        if user_id is None:
            return self._fetchone("SELECT * FROM sites WHERE base_url = ?", (base_url,))
        return self._fetchone(
            "SELECT * FROM sites WHERE base_url = ? AND user_id = ?", (base_url, user_id))

    def list_sites(self, user_id=None):
        if user_id is None:
            return self._fetchall("SELECT * FROM sites ORDER BY id")
        return self._fetchall(
            "SELECT * FROM sites WHERE user_id = ? ORDER BY id", (user_id,))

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

    def get_journey(self, journey_id, user_id=None):
        if user_id is None:
            row = self._fetchone("SELECT * FROM journeys WHERE id = ?", (journey_id,))
        else:
            row = self._fetchone(
                "SELECT j.* FROM journeys j JOIN sites s ON s.id = j.site_id"
                " WHERE j.id = ? AND s.user_id = ?", (journey_id, user_id))
        if not row:
            return None
        return self._journey_row(row)

    def list_journeys(self, site_id=None, user_id=None):
        if user_id is not None:
            if site_id:
                rows = self._fetchall(
                    "SELECT j.* FROM journeys j JOIN sites s ON s.id = j.site_id"
                    " WHERE j.site_id = ? AND s.user_id = ? ORDER BY j.id",
                    (site_id, user_id))
            else:
                rows = self._fetchall(
                    "SELECT j.* FROM journeys j JOIN sites s ON s.id = j.site_id"
                    " WHERE s.user_id = ? ORDER BY j.id", (user_id,))
        elif site_id:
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
        owner_id = None
        if site_id is not None:
            site = self.get_site(site_id)
            if site:
                owner_id = site.get("user_id")
        return self._insert(
            "INSERT INTO runs (journey_id, site_id, started_at, status, user_id)"
            " VALUES (?, ?, ?, ?, ?)",
            (journey_id, site_id, now_iso(), status, owner_id),
        )

    def start_existing_run(self, run_id):
        """Move a queued run to running, keeping its row. Used by the
        scheduler, which queues first and executes second."""
        self._execute(
            "UPDATE runs SET status = 'running', started_at = ? WHERE id = ?",
            (now_iso(), run_id))
        self.conn.commit()

    def queue_run(self, site_id, journey_id=None):
        """Record a run as queued without executing it. Used in deployed
        mode, where the browser runner is a separate worker and the web
        service must not launch browsers inside request handling."""
        return self.start_run(site_id, journey_id, status="queued")

    def list_queued_runs(self, limit=500):
        """Runs waiting for a worker, oldest first. The scheduler's
        queue drain executes these rows in place."""
        return self._fetchall(
            "SELECT * FROM runs WHERE status = 'queued' ORDER BY id ASC LIMIT ?",
            (limit,))

    def get_run(self, run_id):
        return self._fetchone("SELECT * FROM runs WHERE id = ?", (run_id,))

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

    def list_all_failures(self, limit=200, user_id=None):
        if user_id is None:
            return self._fetchall(
                "SELECT f.*, r.site_id AS site_id, r.journey_id AS journey_id, "
                "r.started_at AS run_started_at FROM failures f "
                "JOIN runs r ON r.id = f.run_id ORDER BY f.id DESC LIMIT ?", (limit,))
        return self._fetchall(
            "SELECT f.*, r.site_id AS site_id, r.journey_id AS journey_id, "
            "r.started_at AS run_started_at FROM failures f "
            "JOIN runs r ON r.id = f.run_id WHERE r.user_id = ? "
            "ORDER BY f.id DESC LIMIT ?", (user_id, limit))

    def recurring_failures(self, threshold=3, user_id=None):
        """Failures that repeat across the last `threshold` consecutive
        runs of the same journey, escalated with their first seen date.

        Returns a list of dicts: journey_id, step_name, severity,
        first_seen, streak (number of consecutive runs).
        """
        out = []
        if user_id is None:
            journey_ids = [r["journey_id"] for r in self._fetchall(
                "SELECT DISTINCT journey_id FROM runs WHERE journey_id IS NOT NULL")]
        else:
            journey_ids = [r["journey_id"] for r in self._fetchall(
                "SELECT DISTINCT journey_id FROM runs WHERE journey_id IS NOT NULL"
                " AND user_id = ?", (user_id,))]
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

    def add_report(self, run_id, title, body, status="draft", user_id=None):
        if user_id is None and run_id is not None:
            run = self._fetchone("SELECT user_id FROM runs WHERE id = ?", (run_id,))
            if run:
                user_id = run.get("user_id")
        return self._insert(
            "INSERT INTO reports (run_id, title, body, status, created_at, user_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, title, body, status, now_iso(), user_id),
        )

    def get_report(self, report_id, user_id=None):
        if user_id is None:
            return self._fetchone("SELECT * FROM reports WHERE id = ?", (report_id,))
        return self._fetchone(
            "SELECT * FROM reports WHERE id = ? AND user_id = ?", (report_id, user_id))

    def list_reports(self, user_id=None):
        if user_id is None:
            return self._fetchall("SELECT * FROM reports ORDER BY id DESC")
        return self._fetchall(
            "SELECT * FROM reports WHERE user_id = ? ORDER BY id DESC", (user_id,))

    def list_runs(self, limit=50, user_id=None):
        if user_id is None:
            return self._fetchall(
                "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
        return self._fetchall(
            "SELECT * FROM runs WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit))

    def last_run_for_site(self, site_id):
        return self._fetchone(
            "SELECT * FROM runs WHERE site_id = ? ORDER BY id DESC LIMIT 1", (site_id,))

    # ---- Phase 2: users, sessions, tokens, outbox, usage, ownership ----

    def _ensure_extra_columns(self):
        for table, columns in EXTRA_COLUMNS.items():
            if self.backend == "postgres":
                existing = {r["column_name"] for r in self._fetchall(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = ?", (table,))}
            else:
                existing = {r["name"] for r in self._execute(
                    f"PRAGMA table_info({table})").fetchall()}
            for name, ddl in columns.items():
                if name not in existing:
                    self._execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            self.conn.commit()

    def count_users(self):
        row = self._fetchone("SELECT COUNT(*) AS n FROM users")
        return row["n"] if row else 0

    def create_user(self, email, password_hash, verified=0, timezone="UTC", run_hour=3):
        return self._insert(
            "INSERT INTO users (email, password_hash, verified, timezone, run_hour, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (email, password_hash, verified, timezone, run_hour, now_iso()))

    def get_user(self, user_id):
        if user_id is None:
            return None
        return self._fetchone("SELECT * FROM users WHERE id = ?", (user_id,))

    def get_user_by_email(self, email):
        return self._fetchone(
            "SELECT * FROM users WHERE email = ?", (str(email).strip().lower(),))

    def list_users(self):
        return self._fetchall("SELECT * FROM users ORDER BY id")

    def set_user_verified(self, user_id):
        self._execute("UPDATE users SET verified = 1 WHERE id = ?", (user_id,))
        self.conn.commit()

    def set_user_plan(self, user_id, plan, stripe_customer_id=None,
                      stripe_subscription_id=None):
        """Set a user's plan and, when given, their Stripe references.
        A None Stripe reference leaves the stored one untouched, so a
        downgrade can clear the subscription while keeping the
        customer on file for a later resubscribe. Pass an empty
        string to clear a reference explicitly."""
        user = self.get_user(user_id)
        if not user:
            return
        self._execute(
            "UPDATE users SET plan = ?, stripe_customer_id = ?,"
            " stripe_subscription_id = ? WHERE id = ?",
            (plan,
             stripe_customer_id if stripe_customer_id is not None
             else user.get("stripe_customer_id", ""),
             stripe_subscription_id if stripe_subscription_id is not None
             else user.get("stripe_subscription_id", ""),
             user_id))
        self.conn.commit()

    def get_user_by_stripe_customer(self, customer_id):
        if not customer_id:
            return None
        return self._fetchone(
            "SELECT * FROM users WHERE stripe_customer_id = ?", (customer_id,))

    def get_user_by_stripe_subscription(self, subscription_id):
        if not subscription_id:
            return None
        return self._fetchone(
            "SELECT * FROM users WHERE stripe_subscription_id = ?",
            (subscription_id,))

    def update_user_password(self, user_id, password_hash):
        self._execute(
            "UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))
        self.conn.commit()

    def update_user_settings(self, user_id, timezone=None, run_hour=None,
                             alerts_enabled=None, summary_enabled=None,
                             unsubscribed=None):
        user = self.get_user(user_id)
        if not user:
            return
        self._execute(
            "UPDATE users SET timezone = ?, run_hour = ?, alerts_enabled = ?,"
            " summary_enabled = ?, unsubscribed = ? WHERE id = ?",
            (timezone if timezone is not None else user["timezone"],
             run_hour if run_hour is not None else user["run_hour"],
             alerts_enabled if alerts_enabled is not None else user["alerts_enabled"],
             summary_enabled if summary_enabled is not None else user["summary_enabled"],
             unsubscribed if unsubscribed is not None else user["unsubscribed"],
             user_id))
        self.conn.commit()

    def delete_eval_fixture_sites(self):
        """Remove eval fixture rows that leaked into a live database.

        Exact match only: the two site names the eval suite creates,
        on a loopback URL. The seeded Mini Yuga fixture site has a
        different name and is never touched, and neither is any real
        customer site. Returns the removed site names.
        """
        removed = []
        for site in self.list_sites():
            if site["name"] not in ("Fixture store", "Recurring fixture"):
                continue
            if urlparse(site["base_url"]).hostname not in (
                    "127.0.0.1", "localhost", "::1"):
                continue
            run_ids = [r["id"] for r in self._fetchall(
                "SELECT id FROM runs WHERE site_id = ?", (site["id"],))]
            for run_id in run_ids:
                self._execute(
                    "DELETE FROM failures WHERE run_id = ?", (run_id,))
                self._execute(
                    "DELETE FROM reports WHERE run_id = ?", (run_id,))
            self._execute(
                "DELETE FROM runs WHERE site_id = ?", (site["id"],))
            self._execute(
                "DELETE FROM journeys WHERE site_id = ?", (site["id"],))
            self._execute(
                "DELETE FROM sites WHERE id = ?", (site["id"],))
            removed.append(site["name"])
        if removed:
            self.conn.commit()
        return removed

    def delete_user(self, user_id):
        """Remove a user and everything they own. Order matters: child
        rows first, then the user row itself."""
        run_ids = [r["id"] for r in self._fetchall(
            "SELECT id FROM runs WHERE user_id = ?", (user_id,))]
        for run_id in run_ids:
            self._execute("DELETE FROM failures WHERE run_id = ?", (run_id,))
            self._execute("DELETE FROM reports WHERE run_id = ?", (run_id,))
        self._execute("DELETE FROM reports WHERE user_id = ?", (user_id,))
        self._execute("DELETE FROM runs WHERE user_id = ?", (user_id,))
        site_ids = [s["id"] for s in self._fetchall(
            "SELECT id FROM sites WHERE user_id = ?", (user_id,))]
        for site_id in site_ids:
            self._execute("DELETE FROM journeys WHERE site_id = ?", (site_id,))
        self._execute("DELETE FROM sites WHERE user_id = ?", (user_id,))
        self._execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        self._execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
        self._execute("DELETE FROM outbox WHERE user_id = ?", (user_id,))
        self._execute("DELETE FROM usage_counters WHERE user_id = ?", (user_id,))
        self._execute("DELETE FROM users WHERE id = ?", (user_id,))
        self.conn.commit()

    def create_session(self, user_id, token_hash, expires_at):
        return self._insert(
            "INSERT INTO sessions (user_id, token_hash, expires_at, created_at)"
            " VALUES (?, ?, ?, ?)",
            (user_id, token_hash, expires_at, now_iso()))

    def get_session(self, token_hash):
        return self._fetchone(
            "SELECT * FROM sessions WHERE token_hash = ?", (token_hash,))

    def delete_session(self, token_hash):
        self._execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        self.conn.commit()

    def delete_user_sessions(self, user_id):
        self._execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        self.conn.commit()

    def create_auth_token(self, user_id, purpose, token_hash, expires_at):
        return self._insert(
            "INSERT INTO auth_tokens (user_id, purpose, token_hash, expires_at, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (user_id, purpose, token_hash, expires_at, now_iso()))

    def get_auth_token(self, token_hash, purpose):
        return self._fetchone(
            "SELECT * FROM auth_tokens WHERE token_hash = ? AND purpose = ?",
            (token_hash, purpose))

    def mark_auth_token_used(self, token_id):
        self._execute(
            "UPDATE auth_tokens SET used_at = ? WHERE id = ?", (now_iso(), token_id))
        self.conn.commit()

    def add_outbox(self, to_email, subject, body, kind="info", user_id=None, sent=0):
        return self._insert(
            "INSERT INTO outbox (user_id, to_email, subject, body, kind, sent, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, to_email, subject, body, kind, sent, now_iso()))

    def mark_outbox_sent(self, outbox_id):
        self._execute("UPDATE outbox SET sent = 1 WHERE id = ?", (outbox_id,))
        self.conn.commit()

    def latest_outbox_for(self, email, kind=None):
        if kind:
            return self._fetchone(
                "SELECT * FROM outbox WHERE to_email = ? AND kind = ?"
                " ORDER BY id DESC LIMIT 1", (email, kind))
        return self._fetchone(
            "SELECT * FROM outbox WHERE to_email = ? ORDER BY id DESC LIMIT 1", (email,))

    def list_outbox(self, user_id=None, limit=50):
        if user_id is None:
            return self._fetchall("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,))
        return self._fetchall(
            "SELECT * FROM outbox WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit))

    def get_gemini_calls(self, user_id, month):
        row = self._fetchone(
            "SELECT gemini_calls FROM usage_counters WHERE user_id = ? AND month = ?",
            (user_id, month))
        return row["gemini_calls"] if row else 0

    def increment_gemini_calls(self, user_id, month):
        current = self.get_gemini_calls(user_id, month)
        if current == 0 and not self._fetchone(
                "SELECT user_id FROM usage_counters WHERE user_id = ? AND month = ?",
                (user_id, month)):
            self._insert(
                "INSERT INTO usage_counters (user_id, month, gemini_calls) VALUES (?, ?, 1)",
                (user_id, month))
        else:
            self._execute(
                "UPDATE usage_counters SET gemini_calls = gemini_calls + 1"
                " WHERE user_id = ? AND month = ?", (user_id, month))
            self.conn.commit()
        return current + 1

    def get_evidence_usage(self, month=None):
        """This month's evidence upload totals (S3 PUT count and bytes)
        from the global counter row. Zeroes when nothing uploaded yet."""
        row = self._fetchone(
            "SELECT evidence_puts, evidence_bytes FROM usage_counters"
            " WHERE user_id = ? AND month = ?",
            (GLOBAL_USAGE_USER_ID, month or current_month()))
        if not row:
            return {"puts": 0, "bytes": 0}
        return {"puts": row["evidence_puts"] or 0,
                "bytes": row["evidence_bytes"] or 0}

    def record_evidence_upload(self, nbytes, month=None):
        """Count one successful evidence upload. A single upsert under
        the store lock, so parallel runner threads cannot lose counts.
        Returns the updated totals."""
        month = month or current_month()
        with self._lock:
            self._execute(
                "INSERT INTO usage_counters"
                " (user_id, month, gemini_calls, evidence_puts, evidence_bytes)"
                " VALUES (?, ?, 0, 1, ?)"
                " ON CONFLICT (user_id, month) DO UPDATE SET"
                " evidence_puts = usage_counters.evidence_puts + 1,"
                " evidence_bytes = usage_counters.evidence_bytes + excluded.evidence_bytes",
                (GLOBAL_USAGE_USER_ID, month, int(nbytes)))
            self.conn.commit()
        return self.get_evidence_usage(month)

    def update_report_body(self, report_id, body):
        self._execute(
            "UPDATE reports SET body = ? WHERE id = ?", (body, report_id))
        self.conn.commit()

    def set_run_evidence_note(self, run_id, note):
        """Record how this run's evidence was stored (bucket or local,
        how many uploads landed, and the failure reason when any).
        Written after the uploads finish, so it is a separate update
        from finish_run."""
        self._execute(
            "UPDATE runs SET evidence_note = ? WHERE id = ?", (note, run_id))
        self.conn.commit()

    def assign_site_owner(self, site_id, user_id):
        self._execute("UPDATE sites SET user_id = ? WHERE id = ?", (user_id, site_id))
        self.conn.commit()

    def assign_unowned(self, user_id):
        """Claim every legacy row that has no owner yet. Used once at
        bootstrap so the Phase 1 live data lands with the owner."""
        counts = {}
        for table in ("sites", "runs", "reports"):
            cur = self._execute(
                f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL", (user_id,))
            counts[table] = cur.rowcount
        self.conn.commit()
        return counts

    def update_site_access(self, site_id, permission_confirmed=None, test_door=None,
                           staging_url=None, cred_ciphertext=None):
        site = self.get_site(site_id)
        if not site:
            return
        self._execute(
            "UPDATE sites SET permission_confirmed = ?, test_door = ?,"
            " staging_url = ?, cred_ciphertext = ? WHERE id = ?",
            (permission_confirmed if permission_confirmed is not None
             else site.get("permission_confirmed", 0),
             test_door if test_door is not None else site.get("test_door", "none"),
             staging_url if staging_url is not None else site.get("staging_url", ""),
             cred_ciphertext if cred_ciphertext is not None
             else site.get("cred_ciphertext", ""),
             site_id))
        self.conn.commit()

    def count_sites(self, user_id):
        row = self._fetchone(
            "SELECT COUNT(*) AS n FROM sites WHERE user_id = ?", (user_id,))
        return row["n"] if row else 0

    def count_runs_since(self, user_id, since_iso):
        row = self._fetchone(
            "SELECT COUNT(*) AS n FROM runs WHERE user_id = ? AND started_at >= ?",
            (user_id, since_iso))
        return row["n"] if row else 0

    def export_user_data(self, user_id):
        """Everything the Watchdog holds for one user, as plain data."""
        sites = self.list_sites(user_id)
        journeys = self.list_journeys(user_id=user_id)
        runs = self.list_runs(limit=100000, user_id=user_id)
        failures = self.list_all_failures(limit=100000, user_id=user_id)
        reports = self.list_reports(user_id=user_id)
        user = self.get_user(user_id) or {}
        account = {k: user.get(k) for k in
                   ("id", "email", "verified", "timezone", "run_hour",
                    "alerts_enabled", "summary_enabled", "unsubscribed",
                    "plan", "created_at")}
        return {"account": account, "sites": sites, "journeys": journeys,
                "runs": runs, "failures": failures, "reports": reports}

    # ---- Phase 3: whole database backup and restore ----

    # Every table, in insert order (parents before children). The
    # backup format is one JSON object: a format marker, a creation
    # timestamp, and one list of row dicts per table.
    BACKUP_TABLES = ("users", "sites", "journeys", "runs", "failures",
                     "reports", "sessions", "auth_tokens", "outbox",
                     "usage_counters")

    def export_all(self):
        """The full database as plain data, for the backup command.

        Unlike export_user_data this includes password hashes and
        session rows: a backup that cannot restore accounts is not a
        backup. The file belongs in the operator's private bucket or
        storage dir only, never in the repo.
        """
        tables = {}
        for table in self.BACKUP_TABLES:
            try:
                tables[table] = self._fetchall(f"SELECT * FROM {table}")
            except Exception:
                tables[table] = []
        return {"format": "website-watchdog-backup-v1",
                "created_at": now_iso(), "tables": tables}

    def database_is_empty(self):
        """True when no user and no site exists yet. Restore targets
        must be empty unless the operator forces it."""
        return self.count_users() == 0 and not self._fetchone(
            "SELECT id FROM sites LIMIT 1")

    def restore_all(self, data, force=False):
        """Load a backup produced by export_all. Refuses against a
        non empty database unless force is set; with force, existing
        rows are deleted first (children before parents), then the
        backup rows are inserted with their original ids. Returns a
        dict of inserted row counts per table."""
        if not isinstance(data, dict) or data.get("format") != (
                "website-watchdog-backup-v1"):
            raise ValueError("not a website-watchdog backup file")
        tables = data.get("tables") or {}
        if not self.database_is_empty():
            if not force:
                raise ValueError(
                    "target database is not empty; pass --force to "
                    "replace its contents with the backup")
            for table in reversed(self.BACKUP_TABLES):
                self._execute(f"DELETE FROM {table}")
            self.conn.commit()
        counts = {}
        for table in self.BACKUP_TABLES:
            rows = tables.get(table) or []
            inserted = 0
            for row in rows:
                columns = list(row.keys())
                if not columns:
                    continue
                placeholders = ", ".join("?" for _ in columns)
                sql = (f"INSERT INTO {table} ({', '.join(columns)})"
                       f" VALUES ({placeholders})")
                self._execute(sql, tuple(row[c] for c in columns))
                inserted += 1
            counts[table] = inserted
        self.conn.commit()
        if self.backend == "postgres":
            # Explicit ids do not advance the SERIAL sequences; reset
            # each one past the restored maximum so new rows do not
            # collide with restored ones.
            for table in self.BACKUP_TABLES:
                if table == "usage_counters":
                    continue
                # Table names come from the BACKUP_TABLES constant,
                # never from the backup file or user input.
                self._execute(
                    f"SELECT setval(pg_get_serial_sequence('{table}', 'id'),"
                    f" COALESCE((SELECT MAX(id) FROM {table}), 1))")
            self.conn.commit()
        return counts
