"""Eval isolation: eval rows must never reach the production database,
and leaked fixture rows must be removable without touching real sites."""
import os

from watchdog.db import Store
from watchdog.evals import eval_store


def test_eval_store_ignores_database_url(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://user:pass@db.example.com/prod")
    store = eval_store(tmp_path)
    assert store.backend == "sqlite"
    assert (tmp_path / "eval.db").exists()


def test_cleanup_removes_only_eval_fixtures(tmp_path):
    store = Store(tmp_path / "t.db", database_url="")
    fixture = store.add_site("Recurring fixture", "http://127.0.0.1/none")
    journey = store.add_journey(fixture, "Recurring journey", [])
    run = store.start_run(fixture, journey)
    store.add_failure(run, "load", diagnosis="[server error] test")
    store.finish_run(run, "fail", 100, 1)
    store.add_site("Fixture store", "http://127.0.0.1:54321/store.html")
    # Kept: the seeded Mini Yuga fixture and a real site that happens
    # to share a fixture name but lives on a public URL.
    store.add_site("Mini Yuga store (fixture)",
                   "http://127.0.0.1:8791/store.html")
    store.add_site("Fixture store", "https://shop.example.com")

    removed = store.delete_eval_fixture_sites()

    assert sorted(removed) == ["Fixture store", "Recurring fixture"]
    names = [(s["name"], s["base_url"]) for s in store.list_sites()]
    assert names == [
        ("Mini Yuga store (fixture)", "http://127.0.0.1:8791/store.html"),
        ("Fixture store", "https://shop.example.com"),
    ]
    assert store.list_runs() == []
    # Idempotent: a second pass removes nothing.
    assert store.delete_eval_fixture_sites() == []
