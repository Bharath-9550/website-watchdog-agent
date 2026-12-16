"""Phase 2 batch 1: accounts, sessions, verification and reset flows,
per user isolation, owner bootstrap, export and delete.

Everything runs against a temporary SQLite store with the app's
get_store patched to it. Email is in draft mode (no RESEND_API_KEY),
so verification and reset links come from the outbox table, exactly
like a developer would test the flow locally.
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

from watchdog import app as app_module
from watchdog import auth
from watchdog.db import Store
from watchdog.seeding import seed_all


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "t.db")


@pytest.fixture()
def client(store, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("WATCHDOG_ALLOW_PRIVATE", "1")
    monkeypatch.setenv("WATCHDOG_OWNER_PASSWORD", "owner-pass-123")
    monkeypatch.setattr(app_module, "get_store", lambda: store)
    with TestClient(app_module.app) as test_client:
        yield test_client


def _token_from_outbox(store, email, kind):
    entry = store.latest_outbox_for(email, kind)
    assert entry, f"no {kind} email in outbox for {email}"
    match = re.search(r"/" + kind.replace("verify", "verify") + r"/([A-Za-z0-9_\-]+)",
                      entry["body"])
    if not match:
        match = re.search(r"/(?:verify|reset)/([A-Za-z0-9_\-]+)", entry["body"])
    assert match, entry["body"]
    return match.group(1)


def _signup_and_verify(client, store, email, password="password-123"):
    resp = client.post("/signup", data={"email": email, "password": password},
                       follow_redirects=False)
    assert resp.status_code == 200
    token = _token_from_outbox(store, email, "verify")
    resp = client.get(f"/verify/{token}", follow_redirects=False)
    assert resp.status_code == 303
    return token


def _signin(client, email, password="password-123"):
    return client.post("/signin", data={"email": email, "password": password},
                       follow_redirects=False)


def test_full_signup_verify_signin_flow(client, store):
    _signup_and_verify(client, store, "ada@example.com")
    resp = _signin(client, "ada@example.com")
    assert resp.status_code == 303
    home = client.get("/")
    assert "Sites watched" in home.text
    assert client.get("/api/runs").json() == []


def test_signin_blocked_before_verification(client, store):
    client.post("/signup", data={"email": "bob@example.com",
                                 "password": "password-123"})
    resp = _signin(client, "bob@example.com")
    assert resp.status_code == 200
    assert "not verified" in resp.text


def test_wrong_password_rejected(client, store):
    _signup_and_verify(client, store, "cy@example.com")
    resp = _signin(client, "cy@example.com", password="wrong-password")
    assert resp.status_code == 200
    assert "wrong" in resp.text


def test_verify_token_is_single_use(client, store):
    client.post("/signup", data={"email": "di@example.com",
                                 "password": "password-123"})
    token = _token_from_outbox(store, "di@example.com", "verify")
    assert client.get(f"/verify/{token}", follow_redirects=False).status_code == 303
    resp = client.get(f"/verify/{token}", follow_redirects=False)
    assert resp.status_code == 200
    assert "not accepted" in resp.text


def test_password_reset_flow(client, store):
    _signup_and_verify(client, store, "eli@example.com")
    resp = client.post("/forgot", data={"email": "eli@example.com"})
    assert resp.status_code == 200
    token = _token_from_outbox(store, "eli@example.com", "reset")
    assert client.get(f"/reset/{token}").status_code == 200
    resp = client.post(f"/reset/{token}", data={"password": "new-password-456"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert _signin(client, "eli@example.com",
                   password="password-123").status_code == 200
    assert _signin(client, "eli@example.com",
                   password="new-password-456").status_code == 303
    resp = client.post(f"/reset/{token}", data={"password": "third-password-7"},
                       follow_redirects=False)
    assert resp.status_code == 200
    assert "not accepted" in resp.text


def test_unauthenticated_visitors_get_landing_and_redirects(client):
    home = client.get("/")
    assert "Create a free account" in home.text
    assert client.get("/runs", follow_redirects=False).status_code == 303
    assert client.get("/failures", follow_redirects=False).status_code == 303
    assert client.get("/account", follow_redirects=False).status_code == 303
    assert client.get("/api/runs").status_code == 401
    assert client.get("/health").status_code == 200


def test_users_cannot_see_or_touch_each_others_data(client, store):
    _signup_and_verify(client, store, "a@example.com")
    assert _signin(client, "a@example.com").status_code == 303
    resp = client.post("/sites", data={"name": "A site",
                                       "base_url": "https://a.example.com"})
    a_site_id = resp.json()["id"]
    run_id = store.start_run(a_site_id)
    store.finish_run(run_id, "pass", 100, 1)
    report_id = store.add_report(run_id, "A report", "body")
    client.post("/signout")

    with TestClient(app_module.app) as other:
        _signup_and_verify(other, store, "b@example.com")
        assert _signin(other, "b@example.com").status_code == 303
        assert other.get("/api/runs").json() == []
        assert other.get(f"/reports/{report_id}",
                         follow_redirects=False).status_code == 404
        resp = other.post("/runs", data={"site_id": a_site_id})
        assert resp.status_code == 404
        home = other.get("/")
        assert "A site" not in home.text


def test_owner_bootstrap_claims_seeded_data(store, monkeypatch):
    monkeypatch.setenv("WATCHDOG_OWNER_PASSWORD", "owner-pass-123")
    legacy_site = store.add_site("Legacy", "https://legacy.example.com")
    owner = auth.ensure_owner(store)
    assert owner["email"] == "owner@local"
    assert owner["verified"] == 1
    assert store.get_site(legacy_site)["user_id"] == owner["id"]
    seed_all(store, user_id=owner["id"])
    sites = store.list_sites(owner["id"])
    assert len(sites) >= 4
    assert auth.verify_password("owner-pass-123", owner["password_hash"])


def test_export_and_delete_account(client, store):
    _signup_and_verify(client, store, "fay@example.com")
    assert _signin(client, "fay@example.com").status_code == 303
    client.post("/sites", data={"name": "Fay site",
                                "base_url": "https://fay.example.com"})
    export = client.get("/account/export")
    assert export.status_code == 200
    data = export.json()
    assert data["account"]["email"] == "fay@example.com"
    assert any(s["name"] == "Fay site" for s in data["sites"])
    resp = client.post("/account/delete", data={"password": "nope-nope"})
    assert store.get_user_by_email("fay@example.com") is not None
    resp = client.post("/account/delete", data={"password": "password-123"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert store.get_user_by_email("fay@example.com") is None
    assert store.list_sites() == [s for s in store.list_sites()
                                  if s["name"] != "Fay site"]


def test_site_and_manual_run_caps(client, store, monkeypatch):
    _signup_and_verify(client, store, "gil@example.com")
    assert _signin(client, "gil@example.com").status_code == 303
    monkeypatch.setattr(app_module, "MAX_SITES_PER_USER", 1)
    assert client.post("/sites", data={"name": "One",
                                       "base_url": "https://one.example.com"}).status_code == 200
    resp = client.post("/sites", data={"name": "Two",
                                       "base_url": "https://two.example.com"})
    assert resp.status_code == 429
    monkeypatch.setattr(app_module, "MANUAL_RUNS_PER_DAY", 0)
    site_id = store.list_sites(store.get_user_by_email("gil@example.com")["id"])[0]["id"]
    resp = client.post("/runs", data={"site_id": site_id})
    assert resp.status_code == 429
