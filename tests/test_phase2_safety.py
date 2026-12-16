"""Phase 2 batch 2: SSRF guard, credential encryption, notification
modes, Gemini cap, scheduler due logic and caps, onboarding grammar,
and the runner level SSRF stop.
"""
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from watchdog import auth, crypto, diagnosis, notify, onboarding, scheduler, security
from watchdog.db import Store
from watchdog.runner import run_site_check

RESOLVER = {
    "good.example.com": ["93.184.216.34"],
    "127.0.0.1": ["127.0.0.1"],
    "10.0.0.5": ["10.0.0.5"],
    "192.168.1.1": ["192.168.1.1"],
    "172.16.0.9": ["172.16.0.9"],
    "169.254.169.254": ["169.254.169.254"],
    "mixed.example.com": ["93.184.216.34", "10.1.2.3"],
}


def fake_resolver(host):
    return RESOLVER[host]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/admin",
    "http://localhost:8791/store.html",
    "http://10.0.0.5/",
    "http://192.168.1.1/",
    "http://172.16.0.9/",
    "http://169.254.169.254/latest/meta-data/",
    "http://mixed.example.com/",
    "ftp://good.example.com/file",
    "file:///etc/passwd",
    "http://user:pass@good.example.com/",
    "javascript:alert(1)",
])
def test_ssrf_blocks_private_and_bad_urls(url):
    ok, error = security.validate_public_url(url, resolver=fake_resolver)
    assert not ok, url
    assert error


def test_ssrf_allows_public_https():
    ok, error = security.validate_public_url(
        "https://good.example.com/path", resolver=fake_resolver)
    assert ok, error


def test_ssrf_allows_fake_ip_proxy_range():
    # Fake IP proxies answer every public hostname inside 198.18/15.
    resolver = {"proxied.example.com": ["198.18.37.158"]}
    ok, error = security.validate_public_url(
        "https://proxied.example.com/", resolver=lambda h: resolver[h])
    assert ok, error


def test_ssrf_rechecks_redirects():
    def fetch(url):
        if "good" in url:
            return 302, "http://169.254.169.254/latest/meta-data/"
        return 200, ""
    ok, error, _final, _status = security.fetch_following_redirects(
        "https://good.example.com/start", fetch=fetch, resolver=fake_resolver)
    assert not ok
    assert "169.254" in error or "non public" in error


def test_ssrf_redirect_chain_public_ok():
    def fetch(url):
        if url.endswith("/start"):
            return 302, "https://good.example.com/final"
        return 200, ""
    ok, error, final, status = security.fetch_following_redirects(
        "https://good.example.com/start", fetch=fetch, resolver=fake_resolver)
    assert ok and status == 200 and final.endswith("/final")


def test_credentials_refused_without_key(monkeypatch):
    monkeypatch.delenv("WATCHDOG_SECRET_KEY", raising=False)
    assert crypto.credentials_available() is False
    with pytest.raises(RuntimeError):
        crypto.encrypt_credential("secret")


def test_credentials_roundtrip_with_key(monkeypatch):
    monkeypatch.setenv("WATCHDOG_SECRET_KEY", "test-passphrase-for-unit-tests")
    assert crypto.credentials_available() is True
    token = crypto.encrypt_credential("hunter2")
    assert token != "hunter2"
    assert crypto.decrypt_credential(token) == "hunter2"


def test_email_draft_mode_records_unsent(store, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    user_id = store.create_user("n@example.com", "hash", verified=1)
    user = store.get_user(user_id)
    mode, outbox_id = notify.send_email(store, user, "Hi", "Body", kind="alert")
    assert mode == "draft"
    entry = store.latest_outbox_for("n@example.com", "alert")
    assert entry["id"] == outbox_id and entry["sent"] == 0
    assert "/unsubscribe/" in entry["body"]


def test_email_resend_mode_marks_sent(store, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "test-key")
    monkeypatch.setattr(notify, "_post_resend", lambda key, payload: 200)
    user_id = store.create_user("r@example.com", "hash", verified=1)
    user = store.get_user(user_id)
    mode, _oid = notify.send_email(store, user, "Hi", "Body", kind="summary")
    assert mode == "resend"
    assert store.latest_outbox_for("r@example.com", "summary")["sent"] == 1


def test_failure_alert_respects_settings(store, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    user_id = store.create_user("s@example.com", "hash", verified=1)
    store.update_user_settings(user_id, alerts_enabled=0)
    user = store.get_user(user_id)
    site = {"name": "S", "base_url": "https://s.example.com"}
    failures = [{"step_name": "load", "severity": "P1", "diagnosis": "x"}]
    assert notify.notify_failure(store, user, site, 1, failures) is None
    store.update_user_settings(user_id, alerts_enabled=1)
    user = store.get_user(user_id)
    assert notify.notify_failure(store, user, site, 1, failures) is not None


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "t.db")


def test_gemini_monthly_cap_falls_back(store, monkeypatch):
    monkeypatch.setenv("WATCHDOG_GEMINI_MONTHLY_CAP", "2")
    calls = {"n": 0}

    def fake_gemini(evidence, api_key=None, timeout=30):
        calls["n"] += 1
        return {"category": "unknown", "severity": "P2",
                "summary": "from gemini", "source": "gemini"}
    monkeypatch.setattr(diagnosis, "gemini_diagnosis", fake_gemini)
    user_id = store.create_user("g@example.com", "hash", verified=1)
    evidence = {"step_name": "load", "page_text": "x", "error": "boom"}
    first = diagnosis.diagnose(evidence, store=store, user_id=user_id)
    second = diagnosis.diagnose(evidence, store=store, user_id=user_id)
    third = diagnosis.diagnose(evidence, store=store, user_id=user_id)
    assert first["source"] == "gemini" and second["source"] == "gemini"
    assert "cap" in third["source"]
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    assert store.get_gemini_calls(user_id, month) == 2


def _mk_user(store, email, tz="UTC", run_hour=3, verified=1):
    uid = store.create_user(email, "hash", verified=verified,
                            timezone=tz, run_hour=run_hour)
    return store.get_user(uid)


def test_scheduler_due_logic(store):
    utc_user = _mk_user(store, "u1@example.com", "UTC", 3)
    late_user = _mk_user(store, "u2@example.com", "UTC", 9)
    chicago = _mk_user(store, "u3@example.com", "America/Chicago", 3)
    chicago_late = _mk_user(store, "u5@example.com", "America/Chicago", 23)
    unverified = _mk_user(store, "u4@example.com", "UTC", 3, verified=0)
    at_0400 = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    assert scheduler.is_due(utc_user, at_0400)
    assert not scheduler.is_due(late_user, at_0400)
    # 04:00 UTC is 22:00 the previous day in Chicago: past the 03:00 run
    # hour, so the user is due for their local day (catch up semantics),
    # while a 23:00 run hour has not been reached yet at 22:00 local.
    assert scheduler.is_due(chicago, at_0400)
    assert not scheduler.is_due(chicago_late, at_0400)
    assert not scheduler.is_due(unverified, at_0400)
    at_0930 = datetime(2026, 12, 16, 9, 30, tzinfo=timezone.utc)
    assert scheduler.is_due(chicago, at_0930)
    due = scheduler.due_users(store, at_0400)
    assert [u["email"] for u in due] == ["u1@example.com", "u3@example.com"]
    site_id = store.add_site("U1", "https://u1.example.com", user_id=utc_user["id"])
    store.start_run(site_id)
    due_after = [u["email"] for u in scheduler.due_users(store, at_0400)]
    assert "u1@example.com" not in due_after
    assert "u3@example.com" in due_after


def _fake_runner_factory(status):
    def fake(store_, site, journey, run_id=None):
        store_.finish_run(run_id, status, 5, 1)
        return {"status": status, "duration_ms": 5, "attempt_count": 1}
    return fake


def test_run_due_executes_and_retries(store):
    user = _mk_user(store, "run@example.com", "UTC", 3)
    site_id = store.add_site("R", "https://r.example.com", user_id=user["id"])
    store.add_journey(site_id, "J1", [])
    store.add_journey(site_id, "J2", [])
    now = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    summary = scheduler.run_due(store, now_utc=now,
                                runner_fn=_fake_runner_factory("pass"))
    assert summary["users_due"] == 1 and summary["runs"] == 2
    assert summary["failures"] == 0
    summary = scheduler.run_due(store, now_utc=now,
                                runner_fn=_fake_runner_factory("fail"))
    assert summary["users_due"] == 0  # already ran today, not due again


def test_run_due_retry_and_daily_cap(store):
    user = _mk_user(store, "cap@example.com", "UTC", 3)
    site_id = store.add_site("C", "https://c.example.com", user_id=user["id"])
    store.add_journey(site_id, "J1", [])
    store.add_journey(site_id, "J2", [])
    now = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    summary = scheduler.run_due(store, now_utc=now,
                                runner_fn=_fake_runner_factory("fail"),
                                daily_cap=1)
    # cap 1: first journey runs once, its retry is a second execution
    # recorded against the same day; the second journey is skipped.
    runs = store.list_runs(user_id=user["id"])
    journeys_run = {r["journey_id"] for r in runs}
    assert len(journeys_run) == 1
    assert summary["runs"] == 2


def test_onboarding_templates_and_builder():
    name, payload = onboarding.build_template_journey("load", "https://x.example.com", {})
    assert payload["steps"] == []
    name, payload = onboarding.build_template_journey(
        "signin", "https://x.example.com",
        {"login_path": "/login", "username_selector": "#e",
         "password_selector": "#p", "submit_selector": "#go",
         "success_text": "Welcome"})
    actions = [s["action"] for s in payload["steps"]]
    assert actions == ["goto", "fill", "fill", "click", "assert_text"]
    assert payload["config"]["stop_on_external_code"] is True
    with pytest.raises(ValueError):
        onboarding.build_template_journey("signin", "https://x.example.com", {})
    steps = onboarding.parse_custom_steps(
        "goto | /a\nclick | #b\ntype | #c | hello\nassert_text | Done",
        "https://x.example.com")
    assert [s["action"] for s in steps] == ["goto", "click", "fill", "assert_text"]
    for bad in ("pay | #card", "delete | #x", "send_email | a@b.c", "goto"):
        with pytest.raises(ValueError):
            onboarding.parse_custom_steps(bad, "https://x.example.com")


def test_runner_ssrf_guard_stops_before_fetch(store, monkeypatch):
    monkeypatch.delenv("WATCHDOG_ALLOW_PRIVATE", raising=False)
    site_id = store.add_site("Internal", "http://127.0.0.1:9/secret")
    site = store.get_site(site_id)
    run_id, result, _report_id = run_site_check(store, site)
    assert result["status"] == "fail"
    failures = store.list_failures(run_id)
    assert failures and failures[0]["step_name"] == "ssrf_guard"
