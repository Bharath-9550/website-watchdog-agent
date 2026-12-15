"""Postgres port: URL detection, DDL, placeholder translation, and the
SQLite default staying untouched. No live Postgres is used here: this
environment cannot open direct Postgres connections, so the first true
Postgres boot test happens at deploy time (see DEPLOY.md)."""
from watchdog import db


def test_is_postgres_url():
    assert db.is_postgres_url("postgres://u:p@host:5432/db")
    assert db.is_postgres_url("postgresql://u:p@host/db?sslmode=require")
    assert not db.is_postgres_url("")
    assert not db.is_postgres_url(None)
    assert not db.is_postgres_url("sqlite:///tmp/x.db")


def test_translate_placeholders():
    sql = "INSERT INTO sites (name, base_url) VALUES (?, ?)"
    assert db.translate_placeholders(sql) == "INSERT INTO sites (name, base_url) VALUES (%s, %s)"
    assert db.translate_placeholders("SELECT * FROM runs") == "SELECT * FROM runs"


def test_schema_for_each_backend():
    pg = db.schema_for("postgres")
    lite = db.schema_for("sqlite")
    assert "SERIAL PRIMARY KEY" in pg
    assert "AUTOINCREMENT" not in pg
    assert "AUTOINCREMENT" in lite
    for table in ("sites", "journeys", "runs", "failures", "reports"):
        assert table in pg and table in lite


def test_store_defaults_to_sqlite_without_database_url(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    store = db.Store(tmp_path / "t.db")
    assert store.backend == "sqlite"
    site_id = store.add_site("Example", "https://example.com")
    assert store.get_site(site_id)["name"] == "Example"


def test_store_ignores_non_postgres_database_url(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///ignored.db")
    store = db.Store(tmp_path / "t.db")
    assert store.backend == "sqlite"


def test_queue_run_records_queued_status(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    store = db.Store(tmp_path / "t.db")
    site_id = store.add_site("Example", "https://example.com")
    run_id = store.queue_run(site_id, None)
    runs = store.list_runs()
    assert runs[0]["id"] == run_id
    assert runs[0]["status"] == "queued"
