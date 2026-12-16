"""Email notifications, with an honest draft fallback.

Two modes, chosen by environment:

1. RESEND_API_KEY set: mail goes out through the Resend HTTPS API.
   Every send is recorded in the outbox table with sent = 1.
2. No key: nothing is sent. The message is recorded in the outbox
   table with sent = 0 and logged as a draft, which is the Phase 1
   draft only behavior carried forward. The product never pretends a
   draft was an email.

Mail goes only to the site owner, only when their settings allow it,
and every message carries an unsubscribe link that turns both alert
and summary mail off for that user.
"""
import json
import os
import urllib.request

RESEND_URL = "https://api.resend.com/emails"
DEFAULT_FROM = "Website Watchdog <onboarding@resend.dev>"


def email_mode():
    return "resend" if os.environ.get("RESEND_API_KEY") else "draft"


def _post_resend(api_key, payload):
    """POST one email to Resend. Separate function so tests can stub it."""
    req = urllib.request.Request(
        RESEND_URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {api_key}"},
        method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status


def unsubscribe_url(store, user, base_url=""):
    """Create a single purpose unsubscribe link for a user.

    The token is stored hashed, like every other token in the app, and
    does not expire: an unsubscribe link in an old email must keep
    working. It can only turn mail off, never change anything else.
    """
    from . import auth
    raw = auth.new_token()
    store.create_auth_token(user["id"], "unsubscribe", auth.hash_token(raw),
                            "9999-12-31T23:59:59+00:00")
    return f"{base_url}/unsubscribe/{raw}"


def send_email(store, user, subject, body, kind="info", base_url=""):
    """Send or draft one email to a user. Returns (mode, outbox_id).

    Callers check the user's settings before calling; this function
    always appends the unsubscribe footer for account mail.
    """
    footer = ""
    if user and kind in ("alert", "summary", "info"):
        link = unsubscribe_url(store, user, base_url)
        footer = f"\n\nStop these emails: {link}\n"
    full_body = body + footer
    outbox_id = store.add_outbox(user["email"], subject, full_body, kind=kind,
                                 user_id=user["id"], sent=0)
    api_key = os.environ.get("RESEND_API_KEY")
    if not api_key:
        print(f"[notify] draft mode, email to {user['email']} recorded as "
              f"outbox {outbox_id}, not sent (RESEND_API_KEY is not set)")
        return "draft", outbox_id
    payload = {
        "from": os.environ.get("WATCHDOG_FROM_EMAIL", DEFAULT_FROM),
        "to": [user["email"]],
        "subject": subject,
        "text": full_body,
    }
    try:
        status = _post_resend(api_key, payload)
    except Exception as exc:
        print(f"[notify] Resend send failed for outbox {outbox_id}: {exc}")
        return "failed", outbox_id
    if 200 <= status < 300:
        store.mark_outbox_sent(outbox_id)
        return "resend", outbox_id
    print(f"[notify] Resend returned status {status} for outbox {outbox_id}")
    return "failed", outbox_id


def notify_failure(store, user, site, run_id, failures, base_url=""):
    """Failure alert to the site owner, honoring their settings."""
    if not user or not failures:
        return None
    if not user.get("alerts_enabled") or user.get("unsubscribed"):
        return None
    lines = [f"Website Watchdog found a problem on {site['name']} ({site['base_url']}).",
             f"Run {run_id} failed. What broke:"]
    for failure in failures:
        lines.append(f"- {failure['step_name']} [{failure['severity']}]: "
                     f"{(failure.get('diagnosis') or '')[:220]}")
    lines.append("")
    lines.append("Full report is in your Watchdog dashboard.")
    return send_email(store, user, f"Watchdog alert: {site['name']} failed a check",
                      "\n".join(lines) + "\n", kind="alert", base_url=base_url)


def notify_summary(store, user, summary_text, base_url=""):
    """Morning summary to the owner, honoring their settings."""
    if not user:
        return None
    if not user.get("summary_enabled") or user.get("unsubscribed"):
        return None
    return send_email(store, user, "Website Watchdog morning summary",
                      summary_text, kind="summary", base_url=base_url)
