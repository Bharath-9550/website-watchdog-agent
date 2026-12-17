"""Evidence storage visibility: the R2 signing shape, recorded upload
outcomes, and the storage-check diagnostic.

Before this batch an S3 upload failure was invisible: the runner
swallowed it and the bucket simply stayed empty. Now every failure
carries the server's own error into the run record, the report, and
the morning summary, and storage-check probes the bucket live. The
network layer is stubbed throughout, except the signing test, which
stubs urllib's urlopen and pins the exact Signature V4 request the
hand written client produces for Cloudflare R2.
"""
import hashlib
import os
import sys
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from watchdog import cli, runner, storage
from watchdog.db import Store


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "test.db")


S3_ENV = {
    "S3_ENDPOINT_URL": "https://acct123.r2.cloudflarestorage.com",
    "S3_BUCKET": "watchdog-evidence",
    "S3_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "S3_SECRET_ACCESS_KEY": "secretexample",
}

ERROR_XML = (b'<?xml version="1.0" encoding="UTF-8"?>'
             b"<Error><Code>AccessDenied</Code>"
             b"<Message>Access Denied</Message></Error>")


def _set_s3_env(monkeypatch, **overrides):
    env = dict(S3_ENV)
    env.update(overrides)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _clear_s3_env(monkeypatch):
    for key in S3_ENV:
        monkeypatch.delenv(key, raising=False)


def _write(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return path


# ---- Signing shape for Cloudflare R2 ----

class _FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 17, 21, 53, 27, tzinfo=timezone.utc)


class _FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b""


def test_r2_signing_shape_is_pinned(monkeypatch):
    """The exact canonical request for a sample R2 PUT: path style
    URL on the account endpoint, region "auto", service "s3", the
    payload hash in x-amz-content-sha256, and the pinned signature
    for fixed inputs (computed independently of the client)."""
    _set_s3_env(monkeypatch, S3_SECRET_ACCESS_KEY=
                "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
    monkeypatch.delenv("S3_REGION", raising=False)
    monkeypatch.setattr(storage, "datetime", _FixedDatetime)
    captured = {}

    def fake_urlopen(request):
        captured["request"] = request
        return _FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    status, _body = storage._s3_request(
        "PUT", "screenshots/run-1-test.png", data=b"fake-png-bytes",
        content_type="image/png")
    assert status == 200
    request = captured["request"]
    assert request.full_url == (
        "https://acct123.r2.cloudflarestorage.com/watchdog-evidence"
        "/screenshots/run-1-test.png")
    assert request.get_header("X-amz-content-sha256") == \
        hashlib.sha256(b"fake-png-bytes").hexdigest()
    assert request.get_header("X-amz-date") == "20261217T215327Z"
    assert request.get_header("Authorization") == (
        "AWS4-HMAC-SHA256 "
        "Credential=AKIDEXAMPLE/20261217/auto/s3/aws4_request, "
        "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date, "
        "Signature=988e8277d26a246edc4c0deecdec6826edfd35122a45390a4213a4aa74d2d312")


def test_s3_config_adds_missing_scheme(monkeypatch):
    _set_s3_env(monkeypatch,
                S3_ENDPOINT_URL="acct123.r2.cloudflarestorage.com")
    assert storage.s3_config()["endpoint"] == \
        "https://acct123.r2.cloudflarestorage.com"


# ---- Failure and success outcomes are recorded ----

def test_failed_upload_detailed_carries_server_error(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    monkeypatch.setattr(storage, "_s3_request",
                        lambda method, key, data=None, content_type=None:
                        (403, ERROR_XML))
    shot = _write(tmp_path, "run-1-a.png", b"1234567890")
    result = storage.evidence_upload_detailed("screenshots", shot, store=store)
    assert result["outcome"] == "failed"
    assert "HTTP 403" in result["error"]
    assert "AccessDenied" in result["error"]
    assert "secretexample" not in result["error"]
    assert store.get_evidence_usage() == {"puts": 0, "bytes": 0}


def _fake_check_url():
    def fake(url, screenshot_path=None, journey_steps=None, headless=True):
        from pathlib import Path
        Path(screenshot_path).write_bytes(b"png-bytes")
        return {"status": "pass", "duration_ms": 5, "attempt_count": 1,
                "steps": [], "meta": {"screenshot": str(screenshot_path)}}
    return fake


def _run_once(store, monkeypatch, tmp_path):
    monkeypatch.setattr(runner.checker, "check_url", _fake_check_url())
    monkeypatch.setattr("watchdog.security.validate_public_url",
                        lambda url: (True, ""))
    monkeypatch.setattr(runner, "SCREENSHOTS_DIR", tmp_path / "screenshots")
    monkeypatch.setattr(runner, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(runner, "DRAFTS_DIR", tmp_path / "drafts")
    uid = store.create_user("runner@example.com", "hash", verified=1)
    site_id = store.add_site("R", "https://r.example.com", user_id=uid)
    site = store.get_site(site_id)
    return runner.run_site_check(store, site)


def _run_row(store, run_id):
    return [r for r in store.list_runs(limit=5) if r["id"] == run_id][0]


def test_runner_records_failed_upload_outcome(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    monkeypatch.setattr(storage, "_s3_request",
                        lambda method, key, data=None, content_type=None:
                        (403, ERROR_XML))
    run_id, result, report_id = _run_once(store, monkeypatch, tmp_path)
    assert result["status"] == "pass"  # a storage failure never fails a run
    note = _run_row(store, run_id)["evidence_note"]
    assert "bucket upload failed" in note
    assert "0 of 2 uploads succeeded" in note
    assert "AccessDenied" in note
    body = store.get_report(report_id)["body"]
    assert "bucket upload failed" in body
    assert "AccessDenied" in body
    report_file = tmp_path / "reports" / f"report-run-{run_id}.md"
    assert "bucket upload failed" in report_file.read_text(encoding="utf-8")


def test_runner_records_success_outcome(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    monkeypatch.setattr(storage, "_s3_request",
                        lambda method, key, data=None, content_type=None:
                        (200, b""))
    run_id, _result, report_id = _run_once(store, monkeypatch, tmp_path)
    note = _run_row(store, run_id)["evidence_note"]
    assert note == "Evidence storage: bucket. 2 of 2 uploads succeeded."
    assert "Evidence storage: bucket." in store.get_report(report_id)["body"]


def test_morning_summary_names_latest_evidence_failure(store, monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    monkeypatch.setattr(storage, "_s3_request",
                        lambda method, key, data=None, content_type=None:
                        (403, ERROR_XML))
    _run_once(store, monkeypatch, tmp_path)
    text, _draft, _report_id = runner.morning_summary(store)
    assert "Evidence storage problem in the latest run" in text
    assert "AccessDenied" in text


# ---- storage-check diagnostic ----

def test_storage_check_not_configured(monkeypatch, capsys):
    _clear_s3_env(monkeypatch)
    configured, steps = storage.storage_check()
    assert configured is False
    assert steps == []
    assert cli.cmd_storage_check(None, None) == 0
    assert "not configured" in capsys.readouterr().out


def test_storage_check_success_against_stubbed_transport(monkeypatch):
    _set_s3_env(monkeypatch)
    calls = []

    def fake_request(method, key, data=None, content_type=None):
        calls.append((method, key))
        if method == "GET":
            return 200, storage.PROBE_BODY
        if method == "DELETE":
            return 204, b""
        return 200, b""

    monkeypatch.setattr(storage, "_s3_request", fake_request)
    configured, steps = storage.storage_check()
    assert configured is True
    assert [s["name"] for s in steps] == ["PUT", "GET", "DELETE"]
    assert all(s["ok"] for s in steps)
    assert calls == [("PUT", "watchdog-probe.txt"),
                     ("GET", "watchdog-probe.txt"),
                     ("DELETE", "watchdog-probe.txt")]


def test_storage_check_failure_shows_server_error(monkeypatch):
    _set_s3_env(monkeypatch)
    monkeypatch.setattr(storage, "_s3_request",
                        lambda method, key, data=None, content_type=None:
                        (403, ERROR_XML))
    configured, steps = storage.storage_check()
    assert configured is True
    assert steps[0]["ok"] is False
    assert "HTTP 403" in steps[0]["detail"]
    assert "AccessDenied" in steps[0]["detail"]
    assert cli.cmd_storage_check(None, None) == 1
