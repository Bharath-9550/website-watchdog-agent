import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from watchdog.diagnosis import fallback_diagnosis


def test_empty_evidence_is_unknown():
    result = fallback_diagnosis({"step_name": "load", "page_text": "some text"})
    assert result["category"] == "unknown"


def test_server_error_from_network_500():
    result = fallback_diagnosis({
        "step_name": "load",
        "network_failures": [{"url": "https://x.example/api", "status": 500}],
        "page_text": "hello",
    })
    assert result["category"] == "server error"
    assert result["severity"] == "P1"


def test_console_error_is_frontend():
    result = fallback_diagnosis({
        "step_name": "load",
        "console_errors": ["TypeError: boom"],
        "page_text": "hello world this page rendered",
    })
    assert result["category"] == "frontend error"


def test_timeout_is_slow_wake_up():
    result = fallback_diagnosis({
        "step_name": "load",
        "error": "Timeout 60000ms exceeded",
        "page_text": "",
    })
    assert result["category"] == "slow wake up"


def test_missing_element_is_changed_layout():
    result = fallback_diagnosis({
        "step_name": "step_1_click",
        "error": "Locator: waiting for selector '.old-button'",
        "page_text": "a page with text",
    })
    assert result["category"] == "changed page layout"


def test_blank_page_is_frontend_p1():
    result = fallback_diagnosis({
        "step_name": "not_blank",
        "error": "assertion failed",
        "page_text": "",
        "duration_ms": 900,
    })
    assert result["category"] == "frontend error"
    assert result["severity"] == "P1"
