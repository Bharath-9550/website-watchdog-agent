import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from watchdog.db import Store


def test_site_journey_run_roundtrip(tmp_path):
    store = Store(tmp_path / "t.db")
    site_id = store.add_site("Example", "https://example.com")
    journey_id = store.add_journey(site_id, "Load", [{"action": "assert_text", "text": "Hi"}],
                                   "demo ref only")
    run_id = store.start_run(site_id, journey_id)
    store.add_failure(run_id, "load", diagnosis="[unknown] test", severity="P2")
    store.finish_run(run_id, "fail", 1234, 2)
    store.add_report(run_id, "Report", "body text")
    assert store.get_site(site_id)["name"] == "Example"
    assert store.get_journey(journey_id)["steps"][0]["action"] == "assert_text"
    runs = store.list_runs()
    assert runs[0]["status"] == "fail"
    assert store.list_failures(run_id)[0]["step_name"] == "load"
    assert store.list_reports()[0]["title"] == "Report"
    assert store.last_run_for_site(site_id)["id"] == run_id
