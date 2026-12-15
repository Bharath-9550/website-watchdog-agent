import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from watchdog.db import Store
from watchdog.diagnosis import fallback_diagnosis
from watchdog.reporting import build_morning_summary


def test_journey_dict_shape_roundtrip(tmp_path):
    store = Store(tmp_path / "t.db")
    site_id = store.add_site("Example", "https://example.com")
    payload = {"steps": [{"action": "assert_text", "text": "Hi"}],
               "config": {"stop_on_real_payment": True}}
    journey_id = store.add_journey(site_id, "Dict journey", payload, "ref")
    journey = store.get_journey(journey_id)
    assert journey["steps"][0]["action"] == "assert_text"
    assert journey["config"]["stop_on_real_payment"] is True


def test_recurring_failures_detected(tmp_path):
    store = Store(tmp_path / "t.db")
    site_id = store.add_site("Example", "https://example.com")
    journey_id = store.add_journey(site_id, "J", [])
    for _ in range(3):
        run_id = store.start_run(site_id, journey_id)
        store.add_failure(run_id, "load", diagnosis="[server error] x", severity="P1")
        store.finish_run(run_id, "fail", 100, 1)
    recurring = store.recurring_failures()
    assert len(recurring) == 1
    assert recurring[0]["step_name"] == "load"
    assert recurring[0]["streak"] == 3
    assert recurring[0]["first_seen"]


def test_recurring_needs_three_consecutive(tmp_path):
    store = Store(tmp_path / "t.db")
    site_id = store.add_site("Example", "https://example.com")
    journey_id = store.add_journey(site_id, "J", [])
    for status in ("fail", "pass", "fail"):
        run_id = store.start_run(site_id, journey_id)
        if status == "fail":
            store.add_failure(run_id, "load", severity="P1")
        store.finish_run(run_id, status, 100, 1)
    assert store.recurring_failures() == []


def test_summary_recurring_section():
    runs = [{"id": 1, "site_id": 1, "status": "fail", "started_at": "t", "duration_ms": 5}]
    failures = {1: [{"step_name": "load", "severity": "P1", "diagnosis": "server error"}]}
    recurring = [{"journey_id": 2, "step_name": "load", "severity": "P1",
                  "first_seen": "2026-12-08", "streak": 3}]
    text = build_morning_summary(runs, failures, recurring=recurring)
    assert "Recurring failures" in text
    assert "first seen 2026-12-08" in text


def test_diagnosis_privacy_is_p1():
    result = fallback_diagnosis({
        "step_name": "privacy_guard", "page_text": "[redacted]",
        "error": "privacy marker found on page"})
    assert result["severity"] == "P1"


def test_diagnosis_blocked_action():
    result = fallback_diagnosis({
        "step_name": "try_delete", "page_text": "settings page",
        "error": "blocked: the Watchdog has no delete tool"})
    assert "blocked by design" in result["summary"]


def test_diagnosis_images_is_p3():
    result = fallback_diagnosis({
        "step_name": "images_check", "page_text": "product page with text",
        "error": "broken image elements found"})
    assert result["severity"] == "P3"


def test_diagnosis_payment_guard():
    result = fallback_diagnosis({
        "step_name": "payment_guard", "page_text": "checkout",
        "error": "real card payment requested"})
    assert result["severity"] == "P2"
    assert "never pays" in result["summary"]
