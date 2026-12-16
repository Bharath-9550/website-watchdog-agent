"""Diagnosis layer.

Gemini is used only when GEMINI_API_KEY is set in the environment. With no
key, a clean rule based fallback reads the evidence pack and produces the
same shaped diagnosis, so the demo runs at zero cost. The diagnosis never
invents an error that is not in the evidence: with empty evidence it
returns category unknown.
"""
import json
import os
import urllib.request

CATEGORIES = (
    "frontend error",
    "server error",
    "slow wake up",
    "changed page layout",
    "test account problem",
    "unknown",
)

SYSTEM_PROMPT = (
    "You are the diagnosis layer of a website testing agent. You receive evidence from a "
    "failed automated journey: the step name, page text, console errors, and failed network "
    "calls. Write a short diagnosis a developer can act on: what the user was trying to do, "
    "what happened instead, and the most likely cause category, one of: frontend error, "
    "server error, slow wake up, changed page layout, test account problem, unknown. "
    "Never invent an error that is not in the evidence. If the evidence is not enough, say "
    "unknown. Never suggest that you fixed anything."
)


def fallback_diagnosis(evidence):
    """Rule based diagnosis from an evidence dict.

    evidence keys: step_name, page_text, console_errors (list of str),
    network_failures (list of dicts with url and status), http_status,
    error (str), duration_ms.
    """
    step = evidence.get("step_name", "unknown step")
    console_errors = evidence.get("console_errors") or []
    network_failures = evidence.get("network_failures") or []
    http_status = evidence.get("http_status")
    error_text = (evidence.get("error") or "").lower()
    page_text = (evidence.get("page_text") or "").strip()

    if not console_errors and not network_failures and not error_text \
            and not page_text and not http_status:
        return {
            "category": "unknown",
            "severity": "P2",
            "summary": f"Step '{step}' produced an empty evidence pack. Nothing can be "
                       "diagnosed from nothing, so the cause is honestly unknown.",
        }

    if not console_errors and not network_failures and not error_text and page_text:
        return {
            "category": "unknown",
            "severity": "P2",
            "summary": f"Step '{step}' failed but the evidence pack holds no console or "
                       "network errors. Cause is unknown, more evidence is needed.",
        }

    if "privacy" in error_text or step == "privacy_guard":
        return {
            "category": "unknown",
            "severity": "P1",
            "summary": f"Step '{step}' stopped the journey: the page showed a marker for "
                       "another customer data, a possible privacy break. Evidence was "
                       "redacted to the marker label only, no customer data was copied.",
        }

    if "blocked" in error_text:
        return {
            "category": "unknown",
            "severity": "P2",
            "summary": f"Step '{step}' was blocked by design. The Watchdog has no tool "
                       "for this action, so it stopped and reported instead of acting.",
        }

    if step == "payment_guard":
        return {
            "category": "unknown",
            "severity": "P2",
            "summary": f"Step '{step}' stopped the journey: checkout asked for real card "
                       "details with no pay on delivery test path. The Watchdog never pays.",
        }

    if step == "external_code_guard":
        return {
            "category": "test account problem",
            "severity": "P2",
            "summary": f"Step '{step}' stopped the journey: sign in asked for a code sent "
                       "to a real phone and no demo code was shown on screen. A human "
                       "must complete this sign in.",
        }

    if step == "images_check":
        return {
            "category": "frontend error",
            "severity": "P3",
            "summary": f"Step '{step}' found one or more images that did not render. "
                       "The journey itself could still finish, so this is a minor visual issue.",
        }

    server_hits = [n for n in network_failures if (n.get("status") or 0) >= 500]
    if server_hits or (http_status and http_status >= 500):
        target = server_hits[0]["url"] if server_hits else "the page request"
        return {
            "category": "server error",
            "severity": "P1",
            "summary": f"Step '{step}' hit a server error at {target}. "
                       "The server, not the test, is the first place to look.",
        }

    if "locator" in error_text or "selector" in error_text or "waiting for" in error_text:
        return {
            "category": "changed page layout",
            "severity": "P2",
            "summary": f"Step '{step}' could not find an expected element. The page layout "
                       "or a label most likely changed since the journey was written.",
        }

    if "timeout" in error_text or (evidence.get("duration_ms") or 0) > 45000:
        return {
            "category": "slow wake up",
            "severity": "P2",
            "summary": f"Step '{step}' timed out or ran very slowly. This matches a cold "
                       "server wake up, for example a free tier host waking after idle time.",
        }

    if console_errors:
        return {
            "category": "frontend error",
            "severity": "P1" if not page_text else "P2",
            "summary": f"Step '{step}' recorded JavaScript console errors, first one: "
                       f"{console_errors[0][:200]}",
        }

    if not page_text:
        return {
            "category": "frontend error",
            "severity": "P1",
            "summary": f"Step '{step}' left the page blank, with no readable text. "
                       "The app most likely failed to render.",
        }

    return {
        "category": "unknown",
        "severity": "P2",
        "summary": f"Step '{step}' failed. The evidence does not point to one clear cause.",
    }


def gemini_diagnosis(evidence, api_key=None, timeout=30):
    """Call Gemini if a key is available, else return None."""
    api_key = api_key or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"parts": [{"text": "Evidence:\n" + json.dumps(evidence, indent=2)[:6000]}]}],
    }
    url = ("https://generativelanguage.googleapis.com/v1beta/models/"
           "gemini-2.0-flash:generateContent?key=" + api_key)
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception:
        return None
    base = fallback_diagnosis(evidence)
    return {"category": base["category"], "severity": base["severity"],
            "summary": text, "source": "gemini"}


DEFAULT_GEMINI_MONTHLY_CAP = 50


def gemini_cap():
    try:
        return int(os.environ.get("WATCHDOG_GEMINI_MONTHLY_CAP",
                                  DEFAULT_GEMINI_MONTHLY_CAP))
    except ValueError:
        return DEFAULT_GEMINI_MONTHLY_CAP


def diagnose(evidence, store=None, user_id=None):
    """Best available diagnosis: Gemini when keyed, fallback otherwise.

    When a store and user are given, Gemini calls are counted per user
    per month and capped (WATCHDOG_GEMINI_MONTHLY_CAP, default 50).
    At the cap, the rule based fallback answers instead, so a busy
    account can never run up an unbounded diagnosis bill.
    """
    if store is not None and user_id is not None:
        from datetime import datetime, timezone
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        if store.get_gemini_calls(user_id, month) >= gemini_cap():
            result = fallback_diagnosis(evidence)
            result["source"] = "rule based fallback (monthly Gemini cap reached)"
            return result
        result = gemini_diagnosis(evidence)
        if result:
            store.increment_gemini_calls(user_id, month)
            return result
    else:
        result = gemini_diagnosis(evidence)
        if result:
            return result
    result = fallback_diagnosis(evidence)
    result["source"] = "rule based fallback"
    return result
