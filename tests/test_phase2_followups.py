"""Follow up fixes after Phase 2: draining dashboard queued runs in
the scheduler, and the optional S3 compatible evidence storage.

The S3 tests never touch a real bucket: the network layer
(storage._s3_request, or urllib.request.urlopen for the signing test)
is mocked.
"""
import os
import sys
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from watchdog import scheduler, storage
from watchdog.db import Store


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "test.db")


def _mk_user(store, email, tz="UTC", run_hour=3, verified=1):
    uid = store.create_user(email, "hash", verified=verified,
                            timezone=tz, run_hour=run_hour)
    return store.get_user(uid)


def _runner_factory(statuses, calls=None):
    """Fake runner with the real runner's call shape. statuses is a
    list consumed one per call; the last one repeats."""
    state = {"n": 0}

    def fake(store_, site, journey, run_id=None):
        if calls is not None:
            calls.append({"site_id": site["id"],
                          "journey_id": journey["id"] if journey else None,
                          "run_id": run_id,
                          "site_user_id": site.get("user_id")})
        status = statuses[min(state["n"], len(statuses) - 1)]
        state["n"] += 1
        store_.finish_run(run_id, status, 5, 1)
        return {"status": status, "duration_ms": 5, "attempt_count": 1}

    return fake


def _queue(store, user, site_name, url, journey_name="J"):
    site_id = store.add_site(site_name, url, user_id=user["id"])
    journey_id = store.add_journey(site_id, journey_name, [])
    run_id = store.queue_run(site_id, journey_id)
    return site_id, journey_id, run_id


# ---- Fix 1: queue draining ----

def test_drain_executes_queued_run_in_place(store):
    user = _mk_user(store, "q1@example.com")
    _site, _journey, run_id = _queue(store, user, "Q1", "https://q1.example.com")
    summary = scheduler.drain_queue(
        store, now_utc=datetime.now(timezone.utc),
        runner_fn=_runner_factory(["pass"]))
    assert summary["drained"] == 1 and summary["failures"] == 0
    run = store.get_run(run_id)
    assert run["status"] == "pass"
    # Completed in place: still exactly one run row for this user.
    assert len(store.list_runs(user_id=user["id"])) == 1


def test_drain_retries_failed_run_on_same_row(store):
    user = _mk_user(store, "q2@example.com")
    _site, _journey, run_id = _queue(store, user, "Q2", "https://q2.example.com")
    summary = scheduler.drain_queue(
        store, now_utc=datetime.now(timezone.utc),
        runner_fn=_runner_factory(["fail", "pass"]))
    assert summary["drained"] == 1 and summary["failures"] == 0
    assert store.get_run(run_id)["status"] == "pass"
    assert len(store.list_runs(user_id=user["id"])) == 1


def test_drain_respects_daily_cap(store):
    user = _mk_user(store, "q3@example.com")
    _s1, _j1, run1 = _queue(store, user, "Q3a", "https://q3a.example.com")
    _s2, _j2, run2 = _queue(store, user, "Q3b", "https://q3b.example.com")
    summary = scheduler.drain_queue(
        store, now_utc=datetime.now(timezone.utc),
        runner_fn=_runner_factory(["pass"]), daily_cap=1)
    assert summary["drained"] == 1
    assert store.get_run(run1)["status"] == "pass"  # oldest first
    assert store.get_run(run2)["status"] == "queued"  # cap left it waiting


def test_drain_runs_each_users_own_journey(store):
    alice = _mk_user(store, "alice@example.com")
    bob = _mk_user(store, "bob@example.com")
    a_site, a_journey, a_run = _queue(store, alice, "A", "https://a.example.com")
    b_site, b_journey, b_run = _queue(store, bob, "B", "https://b.example.com")
    calls = []
    summary = scheduler.drain_queue(
        store, now_utc=datetime.now(timezone.utc),
        runner_fn=_runner_factory(["pass"], calls))
    assert summary["drained"] == 2
    by_run = {c["run_id"]: c for c in calls}
    # Each queued run executed with its own owner's site and journey.
    assert by_run[a_run]["site_id"] == a_site
    assert by_run[a_run]["journey_id"] == a_journey
    assert by_run[a_run]["site_user_id"] == alice["id"]
    assert by_run[b_run]["site_id"] == b_site
    assert by_run[b_run]["journey_id"] == b_journey
    assert by_run[b_run]["site_user_id"] == bob["id"]


def test_drain_skips_run_whose_site_belongs_to_another_user(store):
    alice = _mk_user(store, "alice2@example.com")
    bob = _mk_user(store, "bob2@example.com")
    _site, _journey, run_id = _queue(store, bob, "B2", "https://b2.example.com")
    # Corrupt the row: it claims Alice owns it, but the site is Bob's.
    store._execute("UPDATE runs SET user_id = ? WHERE id = ?",
                   (alice["id"], run_id))
    store.conn.commit()
    calls = []
    summary = scheduler.drain_queue(
        store, now_utc=datetime.now(timezone.utc),
        runner_fn=_runner_factory(["pass"], calls))
    assert summary["drained"] == 0
    assert calls == []  # never executed under the wrong user's context
    assert store.get_run(run_id)["status"] == "queued"


def test_run_due_also_drains_queue_for_non_due_user(store):
    # run_hour far in the future at the given moment: not due.
    user = _mk_user(store, "q4@example.com", run_hour=23)
    _site, _journey, run_id = _queue(store, user, "Q4", "https://q4.example.com")
    now = datetime.now(timezone.utc).replace(hour=4, minute=0, second=0,
                                             microsecond=0)
    summary = scheduler.run_due(store, now_utc=now,
                                runner_fn=_runner_factory(["pass"]))
    assert summary["users_due"] == 0
    assert summary["queued_drained"] == 1
    assert store.get_run(run_id)["status"] == "pass"


# ---- Fix 2: evidence storage backend selection ----

S3_ENV = {
    "S3_ENDPOINT_URL": "https://acct123.r2.cloudflarestorage.com",
    "S3_BUCKET": "watchdog-evidence",
    "S3_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "S3_SECRET_ACCESS_KEY": "secretexample",
}


def _set_s3_env(monkeypatch):
    for key, value in S3_ENV.items():
        monkeypatch.setenv(key, value)


def _clear_s3_env(monkeypatch):
    for key in S3_ENV:
        monkeypatch.delenv(key, raising=False)


def test_storage_local_fallback_when_env_absent(store, monkeypatch, tmp_path):
    _clear_s3_env(monkeypatch)
    assert storage.s3_config() is None
    assert storage.s3_enabled() is False
    # Writes are a no-op, reads come from the local disk only.
    assert storage.put_evidence("screenshots", "run-1-x.png", b"png") is False
    shots = tmp_path / "screenshots"
    shots.mkdir()
    (shots / "run-1-x.png").write_bytes(b"local-bytes")
    monkeypatch.setattr(storage, "SCREENSHOTS_DIR", shots)
    assert storage.get_evidence("screenshots", "run-1-x.png") == b"local-bytes"
    assert storage.get_evidence("screenshots", "missing.png") is None


def test_storage_partial_env_stays_local(monkeypatch):
    _clear_s3_env(monkeypatch)
    monkeypatch.setenv("S3_BUCKET", "watchdog-evidence")
    assert storage.s3_enabled() is False


def test_storage_s3_put_and_get_with_mocked_network(monkeypatch):
    _set_s3_env(monkeypatch)
    assert storage.s3_enabled() is True
    calls = []

    def fake_request(method, key, data=None, content_type=None):
        calls.append((method, key, data, content_type))
        if method == "GET":
            return 200, b"bucket-bytes"
        return 200, b""

    monkeypatch.setattr(storage, "_s3_request", fake_request)
    assert storage.put_evidence("screenshots", "run-7-20261216.png",
                                b"pngdata") is True
    assert calls[0][0] == "PUT"
    assert calls[0][1] == "screenshots/run-7-20261216.png"
    assert calls[0][2] == b"pngdata"
    assert storage.get_evidence("screenshots", "run-7-20261216.png") == b"bucket-bytes"
    assert calls[1][0] == "GET"
    assert calls[1][1] == "screenshots/run-7-20261216.png"


def test_storage_save_evidence_file_uploads(monkeypatch, tmp_path):
    _set_s3_env(monkeypatch)
    calls = []
    monkeypatch.setattr(
        storage, "_s3_request",
        lambda method, key, data=None, content_type=None:
        (calls.append((method, key, data)), (200, b""))[1])
    local = tmp_path / "report-run-9.md"
    local.write_text("# report", encoding="utf-8")
    assert storage.save_evidence_file("reports", local) is True
    assert calls[0][1] == "reports/report-run-9.md"
    assert calls[0][2] == b"# report"
    # A missing local file is a quiet no-op, never an error.
    assert storage.save_evidence_file("reports", tmp_path / "nope.md") is False


def test_s3_request_is_signed(monkeypatch):
    _set_s3_env(monkeypatch)
    seen = {}

    class FakeResponse:
        status = 200

        def read(self):
            return b"ok"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request):
        seen["url"] = request.full_url
        seen["method"] = request.get_method()
        seen["auth"] = request.headers.get("Authorization")
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    status, body = storage._s3_request("PUT", "screenshots/run-1-a.png",
                                       data=b"x", content_type="image/png")
    assert status == 200 and body == b"ok"
    assert seen["method"] == "PUT"
    assert seen["url"] == ("https://acct123.r2.cloudflarestorage.com/"
                           "watchdog-evidence/screenshots/run-1-a.png")
    assert seen["auth"].startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "SignedHeaders=" in seen["auth"] and "Signature=" in seen["auth"]
