"""Evidence upload budget: the code level spending stop for the S3
compatible evidence bucket (Cloudflare R2 has no cap of its own).

Uploads are counted per calendar month in the usage counters. When
either monthly budget (bytes or PUT operations) is reached, uploads
pause, files stay on local disk, reports are labelled local, and the
dashboard and morning summary show the pause notice. The network
layer (storage._s3_request) is mocked throughout; no real bucket.
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

from watchdog import app as app_module
from watchdog import runner, storage
from watchdog.db import Store, current_month


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "test.db")


S3_ENV = {
    "S3_ENDPOINT_URL": "https://acct123.r2.cloudflarestorage.com",
    "S3_BUCKET": "watchdog-evidence",
    "S3_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "S3_SECRET_ACCESS_KEY": "secretexample",
}


def _set_s3_env(monkeypatch):
    for key, value in S3_ENV.items():
        monkeypatch.setenv(key, value)


def _mock_s3_ok(monkeypatch):
    calls = []

    def fake_request(method, key, data=None, content_type=None):
        calls.append((method, key, data))
        return 200, b""

    monkeypatch.setattr(storage, "_s3_request", fake_request)
    return calls


def _write(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return path


# ---- Budget counting and stopping ----

def test_upload_within_budget_uploads_and_counts(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    calls = _mock_s3_ok(monkeypatch)
    shot = _write(tmp_path, "run-1-a.png", b"1234567890")
    assert storage.evidence_upload("screenshots", shot, store=store) == "uploaded"
    usage = store.get_evidence_usage()
    assert usage == {"puts": 1, "bytes": 10}
    report = _write(tmp_path, "report-run-1.md", b"# report")
    assert storage.evidence_upload("reports", report, store=store) == "uploaded"
    usage = store.get_evidence_usage()
    assert usage == {"puts": 2, "bytes": 18}
    assert [c[0] for c in calls] == ["PUT", "PUT"]
    assert storage.evidence_budget_status(store)["stopped"] is False


def test_bytes_budget_stops_upload_and_keeps_local_file(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    calls = _mock_s3_ok(monkeypatch)
    monkeypatch.setenv("WATCHDOG_EVIDENCE_BUDGET_BYTES", "5")
    shot = _write(tmp_path, "run-2-a.png", b"1234567890")  # 10 bytes, over budget
    assert storage.evidence_upload("screenshots", shot, store=store) == "stopped"
    assert calls == []  # no upload was attempted
    assert shot.exists() and shot.read_bytes() == b"1234567890"  # kept locally
    assert store.get_evidence_usage() == {"puts": 0, "bytes": 0}
    assert storage.evidence_budget_status(store)["stopped"] is False
    # The status flag flips once recorded usage reaches the budget:
    store.record_evidence_upload(5)
    assert storage.evidence_budget_status(store)["stopped"] is True


def test_ops_budget_stops_upload(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    calls = _mock_s3_ok(monkeypatch)
    monkeypatch.setenv("WATCHDOG_EVIDENCE_BUDGET_OPS", "2")
    first = _write(tmp_path, "run-3-a.png", b"a")
    second = _write(tmp_path, "run-3-b.png", b"b")
    third = _write(tmp_path, "run-3-c.png", b"c")
    assert storage.evidence_upload("screenshots", first, store=store) == "uploaded"
    assert storage.evidence_upload("screenshots", second, store=store) == "uploaded"
    assert storage.evidence_upload("screenshots", third, store=store) == "stopped"
    assert len(calls) == 2  # the third PUT never happened
    assert store.get_evidence_usage() == {"puts": 2, "bytes": 2}
    assert storage.evidence_budget_status(store)["stopped"] is True


def test_counters_keyed_by_month_so_a_new_month_resets(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    _mock_s3_ok(monkeypatch)
    # Last month was heavy; it must not count against this month.
    store.record_evidence_upload(10 ** 10, month="2020-01")
    assert store.get_evidence_usage("2020-01")["bytes"] == 10 ** 10
    shot = _write(tmp_path, "run-4-a.png", b"fresh")
    assert storage.evidence_upload("screenshots", shot, store=store) == "uploaded"
    assert store.get_evidence_usage(current_month()) == {"puts": 1, "bytes": 5}
    assert storage.evidence_budget_status(store)["stopped"] is False


def test_no_s3_means_local_and_uncounted(store, monkeypatch, tmp_path):
    for key in S3_ENV:
        monkeypatch.delenv(key, raising=False)
    shot = _write(tmp_path, "run-5-a.png", b"data")
    assert storage.evidence_upload("screenshots", shot, store=store) == "local"
    assert store.get_evidence_usage() == {"puts": 0, "bytes": 0}
    assert storage.evidence_budget_status(store)["stopped"] is False


def test_failed_upload_is_not_counted(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    monkeypatch.setattr(storage, "_s3_request",
                        lambda method, key, data=None, content_type=None: (500, b""))
    shot = _write(tmp_path, "run-6-a.png", b"data")
    assert storage.evidence_upload("screenshots", shot, store=store) == "failed"
    assert store.get_evidence_usage() == {"puts": 0, "bytes": 0}


# ---- Runner path: counted once per upload, stopped runs labelled ----

def _fake_check_url(tmp_path):
    def fake(url, screenshot_path=None, journey_steps=None, headless=True):
        path = tmp_path / "shot.png"
        # The real checker writes to screenshot_path; mirror that.
        from pathlib import Path
        Path(screenshot_path).write_bytes(b"png-bytes")
        return {"status": "pass", "duration_ms": 5, "attempt_count": 1,
                "steps": [], "meta": {"screenshot": str(screenshot_path)}}
    return fake


def _run_once(store, monkeypatch, tmp_path):
    monkeypatch.setattr(runner.checker, "check_url", _fake_check_url(tmp_path))
    monkeypatch.setattr("watchdog.security.validate_public_url",
                        lambda url: (True, ""))
    monkeypatch.setattr(runner, "SCREENSHOTS_DIR", tmp_path / "screenshots")
    monkeypatch.setattr(runner, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(runner, "DRAFTS_DIR", tmp_path / "drafts")
    uid = store.create_user("runner@example.com", "hash", verified=1)
    site_id = store.add_site("R", "https://r.example.com", user_id=uid)
    site = store.get_site(site_id)
    return runner.run_site_check(store, site)


def test_runner_counts_each_upload_once(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    _mock_s3_ok(monkeypatch)
    run_id, result, report_id = _run_once(store, monkeypatch, tmp_path)
    assert result["status"] == "pass"
    usage = store.get_evidence_usage()
    assert usage["puts"] == 2  # one screenshot PUT, one report PUT
    report_file = tmp_path / "reports" / f"report-run-{run_id}.md"
    assert usage["bytes"] == len(b"png-bytes") + report_file.stat().st_size
    assert "Evidence storage: local disk" not in store.get_report(report_id)["body"]


def test_runner_stopped_by_budget_labels_report_local(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    calls = _mock_s3_ok(monkeypatch)
    monkeypatch.setenv("WATCHDOG_EVIDENCE_BUDGET_BYTES", "1")
    _run_id, _result, report_id = _run_once(store, monkeypatch, tmp_path)
    assert calls == []  # nothing was uploaded
    assert store.get_evidence_usage() == {"puts": 0, "bytes": 0}
    body = store.get_report(report_id)["body"]
    assert "Evidence storage: local disk" in body
    assert "monthly evidence upload budget was reached" in body


# ---- Dashboard notice: visible only while stopped ----

@pytest.fixture()
def client(store, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("WATCHDOG_OWNER_PASSWORD", "owner-pass-123")
    monkeypatch.setattr(app_module, "get_store", lambda: store)
    with TestClient(app_module.app) as test_client:
        yield test_client


def _signup_verify_signin(client, store, email):
    client.post("/signup", data={"email": email, "password": "password-123"})
    entry = store.latest_outbox_for(email, "verify")
    token = re.search(r"/verify/([A-Za-z0-9_\-]+)", entry["body"]).group(1)
    client.get(f"/verify/{token}", follow_redirects=False)
    resp = client.post("/signin", data={"email": email, "password": "password-123"},
                       follow_redirects=False)
    assert resp.status_code == 303


def test_dashboard_notice_only_while_stopped(client, store, monkeypatch):
    _set_s3_env(monkeypatch)
    _signup_verify_signin(client, store, "notice@example.com")
    notice = "Evidence uploads are paused at the monthly budget"
    home = client.get("/")
    assert notice not in home.text
    # Budget of zero operations: the stop is active immediately.
    monkeypatch.setenv("WATCHDOG_EVIDENCE_BUDGET_OPS", "0")
    home = client.get("/")
    assert notice in home.text
    summary = client.get("/summary")
    assert notice in summary.text
    # Owner raises the budget (the permission action): notice clears.
    monkeypatch.setenv("WATCHDOG_EVIDENCE_BUDGET_OPS", "100000")
    home = client.get("/")
    assert notice not in home.text


def test_summary_text_carries_pause_line_only_while_stopped(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    monkeypatch.setattr(runner, "DRAFTS_DIR", tmp_path / "drafts")
    text, _draft, _rid = runner.morning_summary(store, user_id=None)
    assert "Evidence uploads are paused" not in text
    monkeypatch.setenv("WATCHDOG_EVIDENCE_BUDGET_OPS", "0")
    text, _draft, _rid = runner.morning_summary(store, user_id=None)
    assert "Evidence uploads are paused at the monthly budget" in text
    assert "kept on local disk" in text
