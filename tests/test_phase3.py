"""Phase 3: plans and Stripe billing (webhook, caps), database
backups and restore, self monitoring and the public status page,
and the support email and base URL settings.

No test reaches Stripe or a real bucket: the Stripe transport
(billing._api_request) and the S3 transport (storage._s3_request)
are stubbed, and webhook events are signed locally with the same
HMAC the verifier checks.
"""
import json
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

from watchdog import app as app_module
from watchdog import backup as backup_module
from watchdog import billing, cli, plans, scheduler, storage
from watchdog.db import Store
from watchdog.seeding import SELF_MONITOR_NAME, seed_self_monitor


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "t.db")


@pytest.fixture()
def client(store, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_ID_PRO", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    monkeypatch.delenv("WATCHDOG_SUPPORT_EMAIL", raising=False)
    monkeypatch.delenv("WATCHDOG_BASE_URL", raising=False)
    monkeypatch.setenv("WATCHDOG_ALLOW_PRIVATE", "1")
    monkeypatch.setenv("WATCHDOG_OWNER_PASSWORD", "owner-pass-123")
    monkeypatch.setattr(app_module, "get_store", lambda: store)
    with TestClient(app_module.app) as test_client:
        yield test_client


def _token_from_outbox(store, email, kind):
    entry = store.latest_outbox_for(email, kind)
    assert entry, f"no {kind} email in outbox for {email}"
    match = re.search(r"/(?:verify|reset)/([A-Za-z0-9_\-]+)", entry["body"])
    assert match, entry["body"]
    return match.group(1)


def _signup_and_verify(client, store, email, password="test-pass-123"):
    resp = client.post("/signup", data={"email": email, "password": password},
                       follow_redirects=False)
    assert resp.status_code == 200
    token = _token_from_outbox(store, email, "verify")
    resp = client.get(f"/verify/{token}", follow_redirects=False)
    assert resp.status_code == 303


def _signin(client, email, password="test-pass-123"):
    return client.post("/signin", data={"email": email, "password": password},
                       follow_redirects=False)


def _stripe_env(monkeypatch, webhook_secret="whsec_test_123"):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_example")
    monkeypatch.setenv("STRIPE_PRICE_ID_PRO", "price_pro_example")
    if webhook_secret:
        monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", webhook_secret)
    else:
        monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)


def _post_event(client, event, secret="whsec_test_123", sign=True,
                header=None):
    payload = json.dumps(event).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if header is not None:
        headers["stripe-signature"] = header
    elif sign:
        headers["stripe-signature"] = billing.sign_payload(payload, secret)
    return client.post("/billing/webhook", content=payload, headers=headers)


def _checkout_event(user_id, customer="cus_123", subscription="sub_123"):
    return {"type": "checkout.session.completed",
            "data": {"object": {
                "id": "cs_123", "customer": customer,
                "subscription": subscription,
                "client_reference_id": str(user_id),
                "metadata": {"watchdog_user_id": str(user_id)}}}}


# ---- Plans and caps ----

def test_plan_limits_differ(store, monkeypatch):
    monkeypatch.delenv("WATCHDOG_MAX_SITES", raising=False)
    monkeypatch.delenv("WATCHDOG_PRO_MAX_SITES", raising=False)
    free = plans.limits({"plan": "free"})
    pro = plans.limits({"plan": "pro"})
    assert free["max_sites"] == 10 and pro["max_sites"] == 50
    assert pro["manual_runs_per_day"] > free["manual_runs_per_day"]
    assert pro["daily_run_cap"] > free["daily_run_cap"]
    # An unknown stored plan value can never widen limits.
    assert plans.plan_key({"plan": "enterprise"}) == "free"
    assert plans.plan_key({}) == "free"
    assert plans.plan_key(None) == "free"


def test_pro_user_passes_free_site_cap(client, store, monkeypatch):
    _signup_and_verify(client, store, "pro@example.com")
    assert _signin(client, "pro@example.com").status_code == 303
    monkeypatch.setattr(app_module, "MAX_SITES_PER_USER", 1)
    user = store.get_user_by_email("pro@example.com")
    # Free cap of 1: the first customer site fits, the second does not.
    assert client.post("/sites", data={
        "name": "One", "base_url": "https://one.example.com"}).status_code == 200
    assert client.post("/sites", data={
        "name": "Two", "base_url": "https://two.example.com"}).status_code == 429
    # Pro lifts the cap without touching the deployment setting.
    store.set_user_plan(user["id"], "pro")
    assert client.post("/sites", data={
        "name": "Two", "base_url": "https://two.example.com"}).status_code == 200


def test_scheduler_cap_comes_from_plan(store, monkeypatch):
    monkeypatch.setenv("WATCHDOG_DAILY_RUN_CAP", "1")
    monkeypatch.setenv("WATCHDOG_PRO_DAILY_RUN_CAP", "5")

    def fake(store_, site, journey, run_id=None):
        store_.finish_run(run_id, "pass", 5, 1)
        return {"status": "pass", "duration_ms": 5, "attempt_count": 1}

    now = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)
    free_id = store.create_user("free@example.com", "hash", verified=1,
                                timezone="UTC", run_hour=3)
    free_site = store.add_site("F", "https://f.example.com", user_id=free_id)
    store.add_journey(free_site, "J1", [])
    store.add_journey(free_site, "J2", [])
    summary = scheduler.run_due(store, now_utc=now, runner_fn=fake)
    assert summary["runs"] == 1  # free plan: env cap of 1 applies

    pro_id = store.create_user("pro2@example.com", "hash", verified=1,
                               timezone="UTC", run_hour=3)
    store.set_user_plan(pro_id, "pro")
    pro_site = store.add_site("P", "https://p.example.com", user_id=pro_id)
    store.add_journey(pro_site, "J1", [])
    store.add_journey(pro_site, "J2", [])
    summary = scheduler.run_due(store, now_utc=now, runner_fn=fake)
    pro_runs = [r for r in store.list_runs(user_id=pro_id)]
    assert len(pro_runs) == 2  # pro plan: both journeys ran


# ---- Billing pages and checkout ----

def test_billing_page_unconfigured(client, store):
    _signup_and_verify(client, store, "nb@example.com")
    assert _signin(client, "nb@example.com").status_code == 303
    resp = client.get("/billing")
    assert resp.status_code == 200
    assert "not switched on yet" in resp.text
    assert "Free" in resp.text and "Pro" in resp.text
    # Checkout refuses politely instead of erroring.
    resp = client.post("/billing/checkout", follow_redirects=False)
    assert resp.status_code == 303
    assert "error" in resp.headers["location"]


def test_billing_page_configured_and_checkout_redirect(client, store, monkeypatch):
    _stripe_env(monkeypatch)
    calls = []

    def fake_api(method, path, params=None):
        calls.append((method, path, params))
        return {"id": "cs_123", "url": "https://checkout.stripe.com/pay/cs_123"}

    monkeypatch.setattr(billing, "_api_request", fake_api)
    _signup_and_verify(client, store, "cb@example.com")
    assert _signin(client, "cb@example.com").status_code == 303
    resp = client.get("/billing")
    assert "Upgrade to Pro" in resp.text
    resp = client.post("/billing/checkout", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "https://checkout.stripe.com/pay/cs_123"
    method, path, params = calls[0]
    assert method == "POST" and path == "/checkout/sessions"
    assert params["mode"] == "subscription"
    assert params["line_items"][0]["price"] == "price_pro_example"
    user = store.get_user_by_email("cb@example.com")
    assert params["client_reference_id"] == str(user["id"])
    assert params["success_url"].endswith("/billing/success")


def test_billing_portal_link_only_with_customer(client, store, monkeypatch):
    from watchdog import auth as auth_module
    _stripe_env(monkeypatch)
    user_id = store.create_user(
        "pm@example.com", auth_module.hash_password("test-pass-123"), verified=1)
    store.set_user_plan(user_id, "pro", stripe_customer_id="cus_999")
    calls = []

    def fake_api(method, path, params=None):
        calls.append((method, path, params))
        return {"id": "bps_1", "url": "https://billing.stripe.com/session/1"}

    monkeypatch.setattr(billing, "_api_request", fake_api)
    # Pro user with a Stripe customer: page offers Manage billing and
    # the portal endpoint redirects to the stubbed Stripe session.
    assert _signin(client, "pm@example.com").status_code == 303
    resp = client.get("/billing")
    assert "Manage billing" in resp.text
    resp = client.post("/billing/portal", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "https://billing.stripe.com/session/1"
    assert calls[0][1] == "/billing_portal/sessions"
    assert calls[0][2]["customer"] == "cus_999"
    # A free user without a customer sees no portal and is refused.
    client.post("/signout")
    _signup_and_verify(client, store, "pm2@example.com")
    assert _signin(client, "pm2@example.com").status_code == 303
    resp = client.get("/billing")
    assert "Manage billing" not in resp.text
    resp = client.post("/billing/portal", follow_redirects=False)
    assert resp.status_code == 303 and "error" in resp.headers["location"]
    assert len(calls) == 1


# ---- Webhook ----

def test_webhook_rejects_when_unconfigured(client, store):
    resp = _post_event(client, _checkout_event(1), sign=False)
    assert resp.status_code == 400


def test_webhook_signature_valid_invalid_missing(client, store, monkeypatch):
    _stripe_env(monkeypatch)
    user_id = store.create_user("wh@example.com", "hash", verified=1)
    event = _checkout_event(user_id)
    # Missing header.
    resp = _post_event(client, event, sign=False)
    assert resp.status_code == 400
    # Bad signature.
    resp = _post_event(client, event, header="t=1,v1=deadbeef")
    assert resp.status_code == 400
    # Signed with the wrong secret.
    payload = json.dumps(event).encode("utf-8")
    resp = client.post(
        "/billing/webhook", content=payload,
        headers={"stripe-signature": billing.sign_payload(payload, "whsec_other")})
    assert resp.status_code == 400
    # Valid signature is accepted and flips the plan.
    resp = _post_event(client, event)
    assert resp.status_code == 200
    user = store.get_user(user_id)
    assert user["plan"] == "pro"
    assert user["stripe_customer_id"] == "cus_123"
    assert user["stripe_subscription_id"] == "sub_123"


def test_webhook_downgrade_on_subscription_deleted(client, store, monkeypatch):
    _stripe_env(monkeypatch)
    user_id = store.create_user("dg@example.com", "hash", verified=1)
    store.set_user_plan(user_id, "pro", stripe_customer_id="cus_123",
                        stripe_subscription_id="sub_123")
    site_id = store.add_site("Keep", "https://keep.example.com", user_id=user_id)
    event = {"type": "customer.subscription.deleted",
             "data": {"object": {"id": "sub_123", "customer": "cus_123",
                                 "metadata": {}}}}
    resp = _post_event(client, event)
    assert resp.status_code == 200
    user = store.get_user(user_id)
    assert user["plan"] == "free"
    assert user["stripe_subscription_id"] == ""
    assert user["stripe_customer_id"] == "cus_123"  # kept for resubscribe
    # Downgrade deletes nothing: the site is still there.
    assert store.get_site(site_id, user_id=user_id) is not None


def test_webhook_subscription_updated_statuses(client, store, monkeypatch):
    _stripe_env(monkeypatch)
    user_id = store.create_user("su@example.com", "hash", verified=1)
    active = {"type": "customer.subscription.updated",
              "data": {"object": {"id": "sub_7", "customer": "cus_7",
                                  "status": "active",
                                  "metadata": {"watchdog_user_id": str(user_id)}}}}
    assert _post_event(client, active).status_code == 200
    assert store.get_user(user_id)["plan"] == "pro"
    unpaid = {"type": "customer.subscription.updated",
              "data": {"object": {"id": "sub_7", "customer": "cus_7",
                                  "status": "unpaid",
                                  "metadata": {"watchdog_user_id": str(user_id)}}}}
    assert _post_event(client, unpaid).status_code == 200
    assert store.get_user(user_id)["plan"] == "free"
    # Unknown events are acknowledged and ignored.
    other = {"type": "invoice.created", "data": {"object": {}}}
    assert _post_event(client, other).status_code == 200


def test_verify_signature_rejects_stale_timestamp():
    payload = b"{}"
    header = billing.sign_payload(payload, "whsec_x", timestamp=1000000)
    assert billing.verify_signature(payload, header, "whsec_x") is False
    fresh = billing.sign_payload(payload, "whsec_x")
    assert billing.verify_signature(payload, fresh, "whsec_x") is True
    assert billing.verify_signature(payload, fresh, "whsec_y") is False
    assert billing.verify_signature(payload, "", "whsec_x") is False


# ---- Backups and restore ----

def _fill_store(store):
    uid = store.create_user("bk@example.com", "hash", verified=1)
    site_id = store.add_site("BK", "https://bk.example.com", user_id=uid)
    journey_id = store.add_journey(site_id, "J", [])
    run_id = store.start_run(site_id, journey_id)
    store.finish_run(run_id, "pass", 10, 1)
    return uid, site_id


def test_backup_restore_roundtrip(store, tmp_path):
    uid, site_id = _fill_store(store)
    data = store.export_all()
    assert data["format"] == "website-watchdog-backup-v1"
    assert data["tables"]["users"][0]["email"] == "bk@example.com"
    target = Store(tmp_path / "restored.db")
    counts = target.restore_all(data)
    assert counts["users"] == 1 and counts["sites"] == 1
    assert target.get_user_by_email("bk@example.com")["id"] == uid
    assert target.get_site(site_id)["name"] == "BK"
    # New rows after restore do not collide with restored ids.
    new_id = target.add_site("New", "https://new.example.com")
    assert new_id != site_id


def test_restore_refuses_non_empty_without_force(store, tmp_path):
    _fill_store(store)
    data = store.export_all()
    target = Store(tmp_path / "busy.db")
    target.create_user("other@example.com", "hash", verified=1)
    with pytest.raises(ValueError):
        target.restore_all(data)
    counts = target.restore_all(data, force=True)
    assert counts["users"] == 1
    assert target.get_user_by_email("other@example.com") is None
    assert target.get_user_by_email("bk@example.com") is not None
    with pytest.raises(ValueError):
        target.restore_all({"format": "something-else", "tables": {}}, force=True)


def test_backup_command_writes_local_file(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "STORAGE_DIR", tmp_path)
    for key in ("S3_ENDPOINT_URL", "S3_BUCKET", "S3_ACCESS_KEY_ID",
                "S3_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(key, raising=False)
    _fill_store(store)
    result = backup_module.run_backup(store)
    assert result["upload"] == "local"
    path = tmp_path / "backups" / result["name"]
    assert path.exists()
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["tables"]["sites"][0]["name"] == "BK"
    # And the CLI handler reports success without raising.
    class Args:
        pass
    assert cli.cmd_backup(store, Args()) == 0


def test_backup_upload_counts_against_evidence_budget(store, tmp_path,
                                                     monkeypatch):
    monkeypatch.setattr(storage, "STORAGE_DIR", tmp_path)
    for key, value in {
            "S3_ENDPOINT_URL": "https://acct123.r2.cloudflarestorage.com",
            "S3_BUCKET": "watchdog-evidence",
            "S3_ACCESS_KEY_ID": "AKIDEXAMPLE",
            "S3_SECRET_ACCESS_KEY": "secretexample"}.items():
        monkeypatch.setenv(key, value)
    calls = []

    def fake_request(method, key, data=None, content_type=None):
        calls.append((method, key))
        return 200, b""

    monkeypatch.setattr(storage, "_s3_request", fake_request)
    _fill_store(store)
    result = backup_module.run_backup(store)
    assert result["upload"] == "uploaded"
    assert calls and calls[0][1].startswith("backups/backup-")
    assert store.get_evidence_usage()["puts"] == 1
    # At the budget, the backup stays local and nothing uploads.
    monkeypatch.setenv("WATCHDOG_EVIDENCE_BUDGET_OPS", "1")
    result = backup_module.run_backup(store)
    assert result["upload"] == "stopped"
    assert store.get_evidence_usage()["puts"] == 1


def test_restore_command_refuses_and_loads(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "STORAGE_DIR", tmp_path)
    _fill_store(store)
    result = backup_module.run_backup(store)
    target = Store(tmp_path / "cli-restored.db")

    class Args:
        file = result["file"]
        force = False

    assert cli.cmd_restore(target, Args()) == 0
    assert target.get_user_by_email("bk@example.com") is not None
    # Second restore into the now non empty database is refused.
    assert cli.cmd_restore(target, Args()) == 1
    Args.force = True
    assert cli.cmd_restore(target, Args()) == 0


# ---- Self monitoring and status page ----

def test_self_monitor_seed_is_idempotent(store):
    site_id, created = seed_self_monitor(store, 1, "https://example.com")
    assert created
    again_id, created_again = seed_self_monitor(store, 1, "https://example.com/")
    assert not created_again and again_id == site_id
    sites = [s for s in store.list_sites(1) if s["name"] == SELF_MONITOR_NAME]
    assert len(sites) == 1
    journeys = store.list_journeys(site_id, user_id=1)
    assert len(journeys) == 1 and journeys[0]["steps"] == []
    # A second user gets their own self monitor site.
    other_id, created_other = seed_self_monitor(store, 2, "https://example.com")
    assert created_other and other_id != site_id


def test_signup_seeds_self_monitor(client, store):
    _signup_and_verify(client, store, "sm@example.com")
    user = store.get_user_by_email("sm@example.com")
    sites = store.list_sites(user["id"])
    assert any(s["name"] == SELF_MONITOR_NAME for s in sites)


def test_status_page_aggregates_only(client, store):
    uid = store.create_user("hidden@example.com", "hash", verified=1)
    site_id = store.add_site("Secret Site", "https://secret.example.com",
                             user_id=uid)
    run_id = store.start_run(site_id)
    store.finish_run(run_id, "pass", 5, 1)
    run_id = store.start_run(site_id)
    store.finish_run(run_id, "fail", 5, 1)
    resp = client.get("/status")
    assert resp.status_code == 200
    assert "Degraded" in resp.text  # latest completed run failed
    assert "1 journeys passed, 1 journeys failed" in resp.text
    # Nothing private leaks onto the public page.
    assert "hidden@example.com" not in resp.text
    assert "secret.example.com" not in resp.text
    assert "Secret Site" not in resp.text


def test_status_page_operational_and_linked(client, store):
    resp = client.get("/status")
    assert resp.status_code == 200
    assert "Operational" in resp.text
    landing = client.get("/")
    assert "/status" in landing.text


# ---- Support email and base URL ----

def test_support_email_shows_only_when_set(client, store, monkeypatch):
    landing = client.get("/")
    assert "Contact:" not in landing.text
    monkeypatch.setenv("WATCHDOG_SUPPORT_EMAIL", "help@example.com")
    landing = client.get("/")
    assert "Contact:" in landing.text and "help@example.com" in landing.text
    assert "help@example.com" in client.get("/privacy").text
    assert "help@example.com" in client.get("/terms").text
    assert "help@example.com" in client.get("/status").text


def test_base_url_env_wins_for_email_links(client, store, monkeypatch):
    monkeypatch.setenv("WATCHDOG_BASE_URL", "https://watch.example.com")
    client.post("/signup", data={"email": "bu@example.com",
                                 "password": "password-123"})
    entry = store.latest_outbox_for("bu@example.com", "verify")
    assert "https://watch.example.com/verify/" in entry["body"]
