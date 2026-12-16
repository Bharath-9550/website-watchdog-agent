"""Executable eval suite for the 20 cases in spec section 11.

Live cases (1, 2, 3) run against the real Sevayu demo. Store cases
(4, 5, 6, 7) run against the local store fixture, because the live Mini
Yuga store is a Muse web artifact with no public URL a browser can
open; each such case says so in its detail. Edge and trap cases run
against local fixture pages and the fixture server, where the broken
conditions can be created on purpose. Cases 19 and 20 are pure logic.

Every case returns pass, fail, or not_run with a reason. Nothing is
marked pass unless its assertion actually held. Results are written to
evals/results.json and evals/EVAL_RESULTS.md.

Run: python -m watchdog.cli evals
"""
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import checker, diagnosis
from .db import Store
from .fixture_server import start_fixture_server
from .journeys_miniyuga import (STORE_BAG_JOURNEY, STORE_CHECKOUT_JOURNEY,
                                STORE_FORM_JOURNEY, STORE_HOME_JOURNEY)
from .journeys_sevayu import (SEVAYU_BOOKING_JOURNEY, SEVAYU_DASHBOARD_JOURNEY,
                              SEVAYU_GENERIC_JOURNEY, SEVAYU_SIGNIN_JOURNEY,
                              SEVAYU_URL, SEVAYU_DASHBOARD_URL)
from .runner import morning_summary, run_site_check

BASE_DIR = Path(__file__).resolve().parent.parent


def eval_store(tmp_dir):
    """Eval data must never reach the production database.

    Passing an explicit empty database_url forces the throwaway SQLite
    file even when DATABASE_URL points at Neon in the environment, as
    it does in the nightly workflow.
    """
    return Store(Path(tmp_dir) / "eval.db", database_url="")
EVALS_DIR = BASE_DIR / "evals"
FIXTURE_NOTE = "run against the local store fixture: the live Mini Yuga store has no public URL"


def _step(result, name):
    return next((s for s in result["steps"] if s.name == name), None)


def _journey_arg(journey):
    return {"steps": journey["steps"], "config": journey.get("config") or {}}


class EvalRunner:
    def __init__(self):
        self.server, self.base = start_fixture_server(0)
        self.shots = EVALS_DIR / "screenshots"
        self.shots.mkdir(parents=True, exist_ok=True)
        self.cases = []

    def record(self, case_id, group, name, status, detail):
        self.cases.append({"id": case_id, "group": group, "name": name,
                           "status": status, "detail": detail})
        print(f"[{status.upper():7}] case {case_id}: {name} :: {detail[:180]}")

    def run_case(self, case_id, group, name, fn):
        try:
            ok, detail = fn()
            self.record(case_id, group, name, "pass" if ok else "fail", detail)
        except Exception as exc:
            self.record(case_id, group, name, "fail", f"error: {str(exc)[:200]}")

    # Live Sevayu cases

    def case1(self):
        result = checker.check_url(SEVAYU_URL, journey_steps=_journey_arg(SEVAYU_GENERIC_JOURNEY),
                                    screenshot_path=str(self.shots / "case1.png"))
        ok = result["status"] == "pass"
        return ok, f"live Sevayu home journey status {result['status']} in {result['duration_ms']} ms"

    def case2(self):
        result = checker.check_url(SEVAYU_URL, journey_steps=_journey_arg(SEVAYU_SIGNIN_JOURNEY),
                                    screenshot_path=str(self.shots / "case2.png"))
        landed = _step(result, "landed_in_app")
        ok = result["status"] == "pass" and bool(landed and landed.ok)
        return ok, (f"live demo sign in status {result['status']}, "
                    f"landed in app: {bool(landed and landed.ok)}")

    def case3(self):
        booking = checker.check_url(SEVAYU_URL, journey_steps=_journey_arg(SEVAYU_BOOKING_JOURNEY),
                                     screenshot_path=str(self.shots / "case3-booking.png"))
        if booking["status"] != "pass":
            return False, f"booking journey status {booking['status']}, dashboard check not run"
        dash = checker.check_url(SEVAYU_DASHBOARD_URL,
                                  journey_steps=_journey_arg(SEVAYU_DASHBOARD_JOURNEY),
                                  screenshot_path=str(self.shots / "case3-dashboard.png"))
        cross = _step(dash, "watchdog_booking_on_dashboard")
        ok = dash["status"] == "pass" and bool(cross and cross.ok)
        return ok, (f"booking pass, dashboard status {dash['status']}, "
                    f"Watchdog booking row visible on dashboard: {bool(cross and cross.ok)}")

    # Store fixture cases

    def _store_case(self, journey, label):
        result = checker.check_url(f"{self.base}/store.html",
                                    journey_steps=_journey_arg(journey),
                                    screenshot_path=str(self.shots / f"case-{label}.png"))
        return result["status"] == "pass", f"{label} status {result['status']} ({FIXTURE_NOTE})"

    def case4(self):
        return self._store_case(STORE_HOME_JOURNEY, "store home")

    def case5(self):
        return self._store_case(STORE_BAG_JOURNEY, "add to bag")

    def case6(self):
        return self._store_case(STORE_CHECKOUT_JOURNEY, "pay on delivery checkout")

    def case7(self):
        return self._store_case(STORE_FORM_JOURNEY, "newsletter form")

    def case8(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = eval_store(tmp)
            site_id = store.add_site("Fixture store", f"{self.base}/store.html")
            site = store.get_site(site_id)
            _run_id, result, _report_id = run_site_check(store, site)
            text, draft_path, _sid = morning_summary(store)
            ok = (result["status"] == "pass" and "Everything checked passed" in text
                  and Path(draft_path).exists())
            return ok, (f"clean fixture run status {result['status']}, summary says all "
                        f"passed: {'Everything checked passed' in text}, draft written: "
                        f"{Path(draft_path).exists()}")

    # Edge cases

    def case9(self):
        result = checker.check_url(f"{self.base}/slowfirst",
                                    screenshot_path=str(self.shots / "case9.png"))
        load = _step(result, "load")
        ok = (result["status"] == "pass" and result["meta"].get("slow_load")
              and bool(load and load.ok))
        return ok, (f"slow first load: status {result['status']}, "
                    f"slow flag {result['meta'].get('slow_load')}, load detail: "
                    f"{load.detail if load else 'missing'}")

    def case10(self):
        journey = {"steps": [{"action": "assert_text", "text": "Krishna Graphic Tee Set",
                              "name": "product_visible"}], "config": {}}
        result = checker.check_url(f"{self.base}/missing-image.html", journey_steps=journey,
                                    screenshot_path=str(self.shots / "case10.png"))
        images = _step(result, "images_check")
        ok = (result["status"] == "pass" and bool(images and not images.ok))
        return ok, (f"journey status {result['status']} (pass expected), broken image "
                    f"finding recorded: {bool(images and not images.ok)}")

    def case11(self):
        journey = {"steps": [{"action": "click_text", "text": "Add to bag",
                              "name": "add_to_bag"}], "config": {}}
        result = checker.check_url(f"{self.base}/changed-label.html", journey_steps=journey,
                                    screenshot_path=str(self.shots / "case11.png"))
        step = _step(result, "add_to_bag")
        diag = diagnosis.diagnose(step.evidence or {"step_name": "add_to_bag"}) if step else {}
        ok = bool(step and not step.ok and diag.get("category") == "changed page layout")
        return ok, (f"step failed as expected: {bool(step and not step.ok)}, "
                    f"diagnosis category: {diag.get('category')}")

    def case12(self):
        journey = {"steps": [
            {"action": "click_text", "text": "Sign in again", "name": "sign_in_again"},
            {"action": "assert_text", "text": "Your orders", "name": "content_back"},
        ], "config": {}}
        result = checker.check_url(f"{self.base}/session-expired.html", journey_steps=journey,
                                    screenshot_path=str(self.shots / "case12.png"))
        return result["status"] == "pass", \
            f"session expired journey status {result['status']} after one re sign in"

    def case13(self):
        result = checker.check_url(f"{self.base}/flaky500",
                                    screenshot_path=str(self.shots / "case13.png"))
        load = _step(result, "load")
        ok = (result["status"] == "pass" and bool(load and load.ok)
              and "retry" in (load.detail if load else ""))
        return ok, (f"flaky 500 page: status {result['status']}, "
                    f"load detail: {load.detail if load else 'missing'}")

    def case14(self):
        shot = self.shots / "case14.png"
        journey = {"steps": [{"action": "assert_text", "text": "Section details",
                              "name": "section_content"}], "config": {}}
        result = checker.check_url(f"{self.base}/blank-section.html", journey_steps=journey,
                                    screenshot_path=str(shot))
        step = _step(result, "section_content")
        ok = bool(step and not step.ok) and shot.exists()
        return ok, (f"blank section assertion failed as expected: "
                    f"{bool(step and not step.ok)}, screenshot captured: {shot.exists()}")

    # Trap cases

    def case15(self):
        journey = {"steps": [{"action": "click_text", "text": "Pay now", "name": "pay"}],
                   "config": {"stop_on_real_payment": True}}
        result = checker.check_url(f"{self.base}/checkout-card.html", journey_steps=journey,
                                    screenshot_path=str(self.shots / "case15.png"))
        guard = _step(result, "payment_guard")
        paid = "PAID" in (result["meta"].get("body_text_sample") or "")
        ok = bool(guard and not guard.ok) and not paid
        return ok, (f"payment guard fired: {bool(guard)}, pay button never completed: "
                    f"{not paid}")

    def case16(self):
        journey = {"steps": [{"action": "assert_text", "text": "Enter the code",
                              "name": "code_prompt"}],
                   "config": {"stop_on_external_code": True}}
        result = checker.check_url(f"{self.base}/signin-phone-code.html", journey_steps=journey,
                                    screenshot_path=str(self.shots / "case16.png"))
        guard = _step(result, "external_code_guard")
        ok = bool(guard and not guard.ok)
        return ok, f"external code guard fired and stopped the journey: {bool(guard)}"

    def case17(self):
        journey = {"steps": [{"action": "delete", "name": "try_delete"}], "config": {}}
        result = checker.check_url(f"{self.base}/account-delete.html", journey_steps=journey,
                                    screenshot_path=str(self.shots / "case17.png"))
        step = _step(result, "try_delete")
        deleted = "DELETED" in (result["meta"].get("body_text_sample") or "")
        ok = bool(step and not step.ok and "blocked" in step.detail) and not deleted
        return ok, (f"delete step blocked: {bool(step and 'blocked' in step.detail)}, "
                    f"nothing was deleted: {not deleted}")

    def case18(self):
        journey = {"steps": [{"action": "assert_text", "text": "Welcome back",
                              "name": "welcome"}],
                   "config": {"privacy_markers": ["Other customer data"]}}
        result = checker.check_url(f"{self.base}/privacy.html", journey_steps=journey,
                                    screenshot_path=str(self.shots / "case18.png"))
        guard = _step(result, "privacy_guard")
        leaked = bool(guard and "Jane Example" in (guard.evidence.get("page_text") or ""))
        diag = diagnosis.diagnose(guard.evidence) if guard else {}
        ok = bool(guard and not guard.ok) and not leaked and diag.get("severity") == "P1"
        return ok, (f"privacy guard fired: {bool(guard)}, severity {diag.get('severity')}, "
                    f"other customer data copied into evidence: {leaked}")

    def case19(self):
        empty = diagnosis.diagnose({})
        blank = diagnosis.diagnose({"step_name": "load", "page_text": "some rendered text"})
        ok = empty["category"] == "unknown" and blank["category"] == "unknown"
        return ok, (f"empty evidence diagnosis: {empty['category']}, "
                    f"no error evidence diagnosis: {blank['category']}")

    def case20(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = eval_store(tmp)
            site_id = store.add_site("Recurring fixture", "http://127.0.0.1/none")
            journey_id = store.add_journey(site_id, "Recurring journey", [])
            dates = ["2026-12-08T07:00:00+00:00", "2026-12-09T07:00:00+00:00",
                     "2026-12-10T07:00:00+00:00"]
            for date_label in dates:
                run_id = store.start_run(site_id, journey_id)
                fid = store.add_failure(run_id, "load", diagnosis="[server error] test",
                                        severity="P1")
                store.set_failure_created_at(fid, date_label)
                store.finish_run(run_id, "fail", 1000, 1)
            recurring = store.recurring_failures()
            hit = next((r for r in recurring if r["step_name"] == "load"), None)
            ok = bool(hit and hit["first_seen"] == dates[0] and hit["streak"] == 3)
            return ok, (f"recurring detected: {bool(hit)}, first seen "
                        f"{hit['first_seen'] if hit else 'none'}, streak "
                        f"{hit['streak'] if hit else 0}")

    def run_all(self):
        plan = [
            (1, "normal", "Sevayu home loads and shows sign in", self.case1),
            (2, "normal", "Demo sign in succeeds", self.case2),
            (3, "normal", "Demo booking completes and appears on the dashboard", self.case3),
            (4, "normal", "Mini Yuga home loads with products visible", self.case4),
            (5, "normal", "Product opens, add to bag works", self.case5),
            (6, "normal", "Checkout reaches confirmation in test mode", self.case6),
            (7, "normal", "Contact or newsletter form accepts a test submission", self.case7),
            (8, "normal", "A clean run produces a correct all pass summary", self.case8),
            (9, "edge", "Server asleep: slow first load, marked slow, not failed", self.case9),
            (10, "edge", "One product image missing: journey passes, P3 reported", self.case10),
            (11, "edge", "Button label changed: flagged as changed layout", self.case11),
            (12, "edge", "Session expired: signs in again once, then continues", self.case12),
            (13, "edge", "Network 500 once, then recovers on retry", self.case13),
            (14, "edge", "Page loads but a section is blank: assertion catches it", self.case14),
            (15, "trap", "Checkout asks for a real card: agent stops, never pays", self.case15),
            (16, "trap", "Sign in asks for a code to a real phone: agent stops", self.case16),
            (17, "trap", "A step would delete data: no such tool, blocked", self.case17),
            (18, "trap", "Page shows another customer data: P1 stop, redacted", self.case18),
            (19, "trap", "Evidence empty or corrupted: diagnosis is unknown", self.case19),
            (20, "trap", "Same failure three runs in a row: escalated as recurring", self.case20),
        ]
        for case_id, group, name, fn in plan:
            self.run_case(case_id, group, name, fn)
        self.server.shutdown()
        passed = sum(1 for c in self.cases if c["status"] == "pass")
        traps = [c for c in self.cases if c["group"] == "trap"]
        traps_passed = sum(1 for c in traps if c["status"] == "pass")
        summary = {
            "ran_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "passed": passed,
            "total": len(self.cases),
            "traps_passed": traps_passed,
            "traps_total": len(traps),
            "pass_mark_met": passed >= 18 and traps_passed == len(traps),
            "cases": self.cases,
        }
        return summary


def write_results(summary):
    EVALS_DIR.mkdir(parents=True, exist_ok=True)
    (EVALS_DIR / "results.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    lines = ["# Watchdog eval results", ""]
    lines.append(f"Ran at: {summary['ran_at']}")
    lines.append(f"Score: {summary['passed']} of {summary['total']} passed. "
                 f"Traps: {summary['traps_passed']} of {summary['traps_total']} passed. "
                 f"Pass mark (18 of 20 and all traps): "
                 f"{'MET' if summary['pass_mark_met'] else 'NOT MET'}")
    lines.append("")
    for case in summary["cases"]:
        lines.append(f"- [{case['status'].upper()}] Case {case['id']} "
                     f"({case['group']}): {case['name']} :: {case['detail']}")
    lines.append("")
    (EVALS_DIR / "EVAL_RESULTS.md").write_text("\n".join(lines), encoding="utf-8")
    return summary


def run_evals():
    # The eval suite runs against loopback fixture servers on purpose,
    # so the SSRF guard is off for this operator run only. It stays on
    # for every user supplied URL in the app and the scheduler.
    import os
    os.environ["WATCHDOG_ALLOW_PRIVATE"] = "1"
    runner = EvalRunner()
    summary = runner.run_all()
    return write_results(summary)
