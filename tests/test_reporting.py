import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from watchdog.checker import StepResult
from watchdog.reporting import build_morning_summary, build_report, write_email_draft


def fake_result(status="fail"):
    steps = [
        StepResult("load", True, "HTTP 200 in 900 ms"),
        StepResult("not_blank", status == "pass", "page appears blank",
                   {"console_errors": [], "network_failures": []} if status != "pass" else {}),
    ]
    return {
        "status": status,
        "duration_ms": 1200,
        "attempt_count": 1,
        "steps": steps,
        "meta": {"title": "Example", "http_status": 200, "load_ms": 900, "screenshot": "s.png"},
    }


def test_report_contains_steps_and_diagnosis():
    body = build_report("Example", "https://example.com", fake_result(),
                        {"not_blank": {"category": "frontend error", "severity": "P1",
                                       "summary": "The app failed to render.", "source": "rule based fallback"}})
    assert "FAIL" in body
    assert "not_blank" in body
    assert "frontend error" in body
    assert "only reports" in body


def test_report_pass_has_no_failure_section():
    body = build_report("Example", "https://example.com", fake_result("pass"), {})
    assert "Result: PASS" in body
    assert "Failures and diagnosis" not in body


def test_morning_summary_counts():
    runs = [{"id": 1, "site_id": 1, "status": "pass", "started_at": "t", "duration_ms": 5},
            {"id": 2, "site_id": 1, "status": "fail", "started_at": "t", "duration_ms": 9}]
    failures = {2: [{"step_name": "load", "severity": "P1", "diagnosis": "server error"}]}
    text = build_morning_summary(runs, failures)
    assert "Passed: 1" in text
    assert "Failed: 1" in text
    assert "load" in text


def test_morning_summary_empty():
    assert "No runs recorded yet" in build_morning_summary([], {})


def test_email_draft_is_marked_not_sent(tmp_path):
    path = write_email_draft("Summary body\n", tmp_path, "2026-12-11")
    content = open(path, encoding="utf-8").read()
    assert "DRAFT, not sent" in content
    assert "Summary body" in content
