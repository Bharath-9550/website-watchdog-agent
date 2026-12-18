"""FastAPI app: the Watchdog dashboard.

Run with: uvicorn watchdog.app:app --host 127.0.0.1 --port 8790

Pages:
1. / : stat cards, one card per site with its journeys and a Run now
   button per journey, an add site form, and recent reports.
2. /runs : run history with status and duration (HTML). JSON at /api/runs.
3. /failures : failures with severity, first seen date, and a recurring
   badge when the same failure repeats across consecutive runs.
4. /reports/{id} : one report, rendered as a document, with its screenshot.
5. /summary : the morning summary page.
6. /draft : the latest morning summary email draft. Draft only, the
   Watchdog never sends email.

Runs triggered through the API execute in a background thread, because a
browser run can take a minute on a cold free tier server.

This module is the presentation layer. Journey logic, the checker engine,
and storage live in the other watchdog modules and are not changed here.
"""
import html
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse, Response)

from . import auth, billing, crypto, notify, onboarding, plans, security, storage
from .db import Store
from .runner import DATA_DIR, DRAFTS_DIR, SCREENSHOTS_DIR, morning_summary, run_site_check
from .seeding import SELF_MONITOR_NAME, seed_all, seed_self_monitor

DB_PATH = DATA_DIR / "watchdog.db"
app = FastAPI(title="Website Watchdog")

# Run triggering has two modes. Locally (default) a Run now click executes
# the journey in a background thread. In deployed mode
# (WATCHDOG_RUN_MODE=queued, set by render.yaml) the web service must not
# launch Playwright browsers inside request handling on a free tier, so
# Run now records the run as queued and the nightly worker (the CLI under
# GitHub Actions) is the path that executes journeys.
RUN_MODE = os.environ.get("WATCHDOG_RUN_MODE", "local")
DEPLOYED_MODE = RUN_MODE == "queued"


@app.get("/health")
def health():
    return JSONResponse({"status": "ok"})


@app.get("/assets/dashboard.jpg")
def landing_dashboard_image():
    """The real dashboard screenshot shown on the public landing page."""
    path = Path(__file__).parent / "assets" / "dashboard.jpg"
    return FileResponse(path, media_type="image/jpeg")

STYLE = """
<style>
  :root {
    --navy: #0c2434;
    --navy-2: #12344a;
    --teal: #0f766e;
    --teal-dark: #0b5a54;
    --teal-soft: #e6f4f1;
    --ink: #17323c;
    --muted: #5f7480;
    --line: #d7e1e4;
    --bg: #edf2f4;
    --card: #ffffff;
    --green: #15803d;
    --green-bg: #e7f6ec;
    --red: #b91c1c;
    --red-bg: #fdecec;
    --amber: #b45309;
    --amber-bg: #fdf3e3;
    --blue: #1d4ed8;
    --blue-bg: #e8effd;
    --radius: 14px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; color: var(--ink); background: var(--bg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
      "Helvetica Neue", Arial, sans-serif;
    font-size: 15px; line-height: 1.5;
  }
  a { color: var(--teal); text-decoration: none; }
  a:hover { text-decoration: underline; }

  .layout { display: flex; min-height: 100vh; }

  .sidebar {
    width: 248px; flex: 0 0 248px; background: var(--navy); color: #dbe7ec;
    padding: 26px 18px; display: flex; flex-direction: column; gap: 8px;
    position: sticky; top: 0; height: 100vh;
  }
  .brand { font-size: 21px; font-weight: 700; color: #ffffff; line-height: 1.25; }
  .brand .mark { color: #2dd4bf; }
  .status-line {
    font-size: 12.5px; color: #9db8c4; margin: 2px 0 20px 0;
    padding-bottom: 18px; border-bottom: 1px solid var(--navy-2);
  }
  .side-nav { display: flex; flex-direction: column; gap: 4px; }
  .side-nav a {
    color: #c8d9df; padding: 9px 12px; border-radius: 9px; font-size: 14.5px;
  }
  .side-nav a:hover { background: var(--navy-2); text-decoration: none; color: #ffffff; }
  .side-nav a.active { background: var(--teal); color: #ffffff; font-weight: 600; }
  .side-foot { margin-top: auto; font-size: 12px; color: #7e9aa7; line-height: 1.55; }

  .main { flex: 1 1 auto; min-width: 0; padding: 30px 34px 48px 34px; }
  .page-head { margin-bottom: 22px; }
  .page-head h1 { margin: 0 0 4px 0; font-size: 27px; color: var(--ink); }
  .page-head p { margin: 0; color: var(--muted); max-width: 72ch; }

  .stats {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 14px; margin-bottom: 24px;
  }
  .stat {
    background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 16px 18px; box-shadow: 0 1px 3px rgba(12, 36, 52, 0.06);
  }
  .stat .num { font-size: 27px; font-weight: 700; color: var(--navy); line-height: 1.15; }
  .stat .label { font-size: 12.5px; color: var(--muted); text-transform: uppercase;
    letter-spacing: 0.05em; margin-top: 2px; }

  .card {
    background: var(--card); border: 1px solid var(--line); border-radius: var(--radius);
    padding: 20px 22px; margin-bottom: 20px;
    box-shadow: 0 1px 3px rgba(12, 36, 52, 0.06);
  }
  .card h2 { margin: 0 0 4px 0; font-size: 19px; color: var(--navy); }
  .card .sub { color: var(--muted); font-size: 13.5px; margin: 0 0 6px 0;
    word-break: break-all; }
  .card .sub .when { word-break: normal; }

  .table-wrap { overflow-x: auto; margin: 10px -22px -20px -22px; padding: 0 22px 8px 22px; }
  table { border-collapse: collapse; width: 100%; background: #fff; margin: 8px 0 12px 0; }
  th, td { padding: 9px 12px; text-align: left; vertical-align: top;
    border-bottom: 1px solid var(--line); font-size: 14.5px; }
  th { color: var(--muted); font-size: 12.5px; text-transform: uppercase;
    letter-spacing: 0.05em; border-bottom: 2px solid var(--line); }
  tr:last-child td { border-bottom: none; }

  .pill {
    display: inline-block; padding: 2px 11px; border-radius: 999px;
    font-size: 12.5px; font-weight: 600; white-space: nowrap;
  }
  .pill.pass { background: var(--green-bg); color: var(--green); }
  .pill.fail { background: var(--red-bg); color: var(--red); }
  .pill.running { background: var(--amber-bg); color: var(--amber); }
  .pill.sev-p1 { background: var(--red-bg); color: var(--red); }
  .pill.sev-p2 { background: var(--amber-bg); color: var(--amber); }
  .pill.sev-p3 { background: var(--blue-bg); color: var(--blue); }
  .badge {
    display: inline-block; background: var(--red); color: #fff; border-radius: 999px;
    padding: 1px 9px; font-size: 11.5px; font-weight: 600; margin-left: 8px;
    white-space: nowrap; vertical-align: middle;
  }

  button {
    background: var(--teal); color: #fff; border: none; border-radius: 8px;
    padding: 7px 14px; cursor: pointer; font-size: 13.5px; font-weight: 600;
    white-space: nowrap;
  }
  button:hover { background: var(--teal-dark); }
  input {
    padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px;
    font-size: 14px; margin-right: 10px;
  }
  form.inline { display: inline; }
  .add-form { display: flex; flex-wrap: wrap; gap: 10px; align-items: end; margin-top: 10px; }
  .add-form label { display: flex; flex-direction: column; gap: 4px;
    font-size: 13px; color: var(--muted); flex: 1 1 180px; min-width: 0; }
  .add-form input { margin-right: 0; width: 100%; max-width: 100%; }

  .reports-list { list-style: none; margin: 8px 0 0 0; padding: 0; }
  .reports-list li {
    display: flex; justify-content: space-between; gap: 16px;
    padding: 8px 0; border-bottom: 1px solid var(--line); font-size: 14.5px;
  }
  .reports-list li:last-child { border-bottom: none; }
  .reports-list .date { color: var(--muted); font-size: 13px; white-space: nowrap; }

  .doc {
    background: #fff; border: 1px solid var(--line); border-radius: var(--radius);
    padding: 24px 26px; box-shadow: 0 1px 3px rgba(12, 36, 52, 0.06);
    max-width: 880px;
  }
  .doc pre {
    margin: 0; white-space: pre-wrap; word-break: break-word;
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 13.5px; line-height: 1.6; color: var(--ink);
  }
  .shot-card {
    background: #fff; border: 1px solid var(--line); border-radius: var(--radius);
    padding: 16px; margin-bottom: 20px; box-shadow: 0 1px 3px rgba(12, 36, 52, 0.06);
  }
  .shot-card .cap { font-size: 13px; color: var(--muted); margin: 0 0 10px 0; }
  .shot-card img { max-width: 100%; border: 1px solid var(--line); border-radius: 8px; }
  .meta { color: var(--muted); font-size: 13.5px; margin-top: 6px; }
  .empty { color: var(--muted); }

  select, textarea {
    padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px;
    font-size: 14px; font-family: inherit; background: #fff; color: var(--ink);
  }
  textarea { width: 100%; min-height: 90px; }
  .field { display: flex; flex-direction: column; gap: 4px; font-size: 13.5px;
    color: var(--ink); font-weight: 600; margin-bottom: 14px; }
  .field input, .field select, .field textarea { font-weight: 400; }
  .field.check { font-weight: 400; }
  input:focus, select:focus, textarea:focus {
    outline: 2px solid var(--teal); outline-offset: 0; border-color: var(--teal);
  }
  button { min-height: 38px; }
  .field input, .field select { margin-right: 0; width: 100%; }
  .field.check { flex-direction: row; align-items: flex-start; gap: 8px;
    font-size: 14px; color: var(--ink); }
  .field.check input { width: auto; margin-top: 3px; }
  .auth-card { max-width: 460px; margin: 0 auto; }
  .notice {
    background: var(--teal-soft); border: 1px solid var(--teal); color: var(--teal-dark);
    border-radius: 10px; padding: 12px 16px; margin-bottom: 16px; font-size: 14.5px;
  }
  .error {
    background: var(--red-bg); border: 1px solid var(--red); color: var(--red);
    border-radius: 10px; padding: 12px 16px; margin-bottom: 16px; font-size: 14.5px;
  }
  .cta-row { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 14px; }
  .cta {
    background: var(--teal); color: #fff; border-radius: 8px; padding: 10px 20px;
    font-weight: 600; font-size: 15px;
  }
  .cta:hover { background: var(--teal-dark); text-decoration: none; }
  .cta.ghost { background: #fff; color: var(--teal); border: 1px solid var(--teal); }
  .danger { border-color: var(--red); }
  .danger button { background: var(--red); }
  .signout-form { margin-top: 10px; }
  .signout-form button { background: var(--navy-2); }
  .card.danger h2 { color: var(--red); }
  .card.legal { max-width: 780px; }
  .card.legal p { line-height: 1.65; }

  .auth-card { padding: 26px 28px; }
  .auth-card form button {
    width: 100%; padding: 11px 14px; font-size: 15px; margin-top: 2px;
  }

  .hero {
    background: linear-gradient(135deg, var(--navy) 0%, var(--navy-2) 100%);
    border-radius: var(--radius); padding: 36px 38px; margin-bottom: 20px;
    color: #dbe7ec; box-shadow: 0 2px 10px rgba(12, 36, 52, 0.20);
  }
  .hero .eyebrow {
    font-size: 12.5px; letter-spacing: 0.08em; text-transform: uppercase;
    color: #2dd4bf; font-weight: 700; margin: 0 0 10px 0;
  }
  .hero h2 { font-size: 31px; line-height: 1.2; color: #ffffff; margin: 0 0 12px 0; }
  .hero p { max-width: 62ch; margin: 0 0 10px 0; font-size: 16px; }
  .hero .fine { font-size: 13.5px; color: #9db8c4; margin: 12px 0 0 0; }
  .hero .cta { padding: 12px 24px; font-size: 16px; }
  .hero .cta.ghost {
    background: transparent; color: #ffffff; border-color: #9db8c4;
  }
  .hero .cta.ghost:hover { border-color: #ffffff; }

  .shot { margin: 0 0 20px 0; }
  .shot img {
    width: 100%; display: block; border: 1px solid var(--line);
    border-radius: var(--radius); box-shadow: 0 2px 10px rgba(12, 36, 52, 0.12);
  }
  .shot figcaption { color: var(--muted); font-size: 13.5px; margin-top: 8px; }

  .steps { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }
  .step { background: var(--teal-soft); border-radius: 10px; padding: 16px 18px; }
  .step h3 { margin: 10px 0 6px 0; font-size: 16px; color: var(--navy); }
  .step p { margin: 0; font-size: 14px; }
  .step-num {
    display: inline-flex; align-items: center; justify-content: center;
    width: 26px; height: 26px; border-radius: 50%; background: var(--teal);
    color: #ffffff; font-size: 14px; font-weight: 700;
  }

  .report-list { list-style: none; margin: 10px 0 4px 0; padding: 0; }
  .report-list li {
    padding: 8px 0 8px 28px; position: relative;
    border-bottom: 1px solid var(--line); font-size: 15px;
  }
  .report-list li:last-child { border-bottom: none; }
  .report-list li::before {
    content: "✓"; position: absolute; left: 2px;
    color: var(--teal); font-weight: 700;
  }

  .step-chip {
    display: inline-flex; align-items: center; justify-content: center;
    width: 26px; height: 26px; border-radius: 50%; background: var(--teal);
    color: #ffffff; font-size: 14px; font-weight: 700; margin-right: 9px;
    vertical-align: 2px;
  }
  .guide { color: var(--muted); font-size: 14px; margin: 2px 0 14px 0; max-width: 68ch; }
  .form-actions { margin-top: 4px; }
  .form-actions button { padding: 12px 22px; font-size: 15px; }


  @media (max-width: 860px) {
    .layout { flex-direction: column; }
    .sidebar {
      width: 100%; flex: none; height: auto; position: static;
      padding: 16px 18px 12px 18px;
    }
    .status-line { margin-bottom: 10px; padding-bottom: 10px; }
    .side-nav { flex-direction: row; flex-wrap: wrap; }
    .side-nav a { padding: 7px 11px; }
    .side-foot { display: none; }
    .main { padding: 20px 16px 36px 16px; }
    .page-head h1 { font-size: 23px; }
    .steps { grid-template-columns: 1fr; }
    .hero { padding: 24px 20px; }
    .hero h2 { font-size: 25px; }
    .side-nav a { padding: 9px 12px; }
    .auth-card { padding: 20px 18px; }
  }
</style>
"""

NAV_ITEMS = [
    ("/", "Dashboard"),
    ("/runs", "Run history"),
    ("/failures", "Failures"),
    ("/summary", "Morning summary"),
    ("/draft", "Email draft"),
]


PUBLIC_NAV_ITEMS = [
    ("/", "Home"),
    ("/signin", "Sign in"),
    ("/signup", "Sign up"),
    ("/status", "Status"),
    ("/privacy", "Privacy"),
    ("/terms", "Terms"),
]


def page(title, body, active="/", subtitle="", user=None, public=False):
    items = PUBLIC_NAV_ITEMS if public else NAV_ITEMS
    if user and not public:
        items = NAV_ITEMS + [("/account", "Account"), ("/billing", "Billing")]
    nav = "".join(
        f"<a href='{href}'{' class=active' if href == active else ''}>{label}</a>"
        for href, label in items)
    sub = f"<p>{html.escape(subtitle)}</p>" if subtitle else ""
    if user and not public:
        status = f"Signed in as {html.escape(user['email'])}"
        foot = ("<form class='signout-form' method='post' action='/signout'>"
                "<button type='submit'>Sign out</button></form>")
    elif public:
        status = "Nightly checks for live websites"
        foot = ""
    else:
        status = "Nightly checks for live websites"
        foot = ""
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)} | Website Watchdog</title>{STYLE}</head>"
        "<body><div class='layout'>"
        "<aside class='sidebar'>"
        "<div class='brand'><span class='mark'>&#9679;</span> Website Watchdog</div>"
        f"<div class='status-line'>{status}</div>"
        f"<nav class='side-nav'>{nav}</nav>"
        "<div class='side-foot'>The Watchdog only reports. It never fixes, "
        f"deploys, or pays.{foot}</div>"
        "</aside>"
        f"<main class='main'><div class='page-head'><h1>{html.escape(title)}</h1>"
        f"{sub}</div>{body}</main>"
        "</div></body></html>")


def fmt_dt(value):
    """Short readable form of an ISO timestamp, for humans."""
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.strftime("%d %b %Y, %H:%M")
    except ValueError:
        return str(value)


def fmt_duration(duration_ms):
    """Duration in seconds for humans, instead of raw milliseconds."""
    if duration_ms is None:
        return ""
    seconds = duration_ms / 1000.0
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes = int(seconds // 60)
    rest = int(round(seconds - minutes * 60))
    if rest == 60:
        minutes += 1
        rest = 0
    return f"{minutes} min {rest} s"


def status_pill(status):
    cls = status if status in ("pass", "fail", "running") else "running"
    return f"<span class='pill {cls}'>{html.escape(str(status))}</span>"


def severity_pill(severity):
    sev = str(severity or "P2").upper()
    cls = {"P1": "sev-p1", "P2": "sev-p2", "P3": "sev-p3"}.get(sev, "sev-p2")
    return f"<span class='pill {cls}'>{html.escape(sev)}</span>"


def get_store():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return Store(DB_PATH)


SESSION_COOKIE = "wd_session"


def current_user(request):
    """The signed in user for this request, or None."""
    if request is None:
        return None
    return auth.user_for_session(get_store(), request.cookies.get(SESSION_COOKIE))


def base_url_of(request):
    return str(request.base_url).rstrip("/")


def public_base_url(request=None):
    """The public base URL for links that leave the app (email
    verification and reset links, Stripe return URLs): the
    WATCHDOG_BASE_URL setting when the operator configured one
    (custom domain), else the URL this request arrived on, else
    the billing module's default."""
    configured = os.environ.get("WATCHDOG_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    if request is not None:
        return base_url_of(request)
    return billing.base_url()


def support_contact_line():
    """The support contact line for public pages, or an empty
    string when WATCHDOG_SUPPORT_EMAIL is unset: no contact line
    at all rather than a made up address."""
    email = billing.support_email()
    if not email:
        return ""
    return (f"<p class='meta'>Contact: <a href='mailto:{html.escape(email)}'>"
            f"{html.escape(email)}</a></p>")


def max_sites_for(user):
    """The site cap for this user: the plan cap for Pro, the
    deployment's configured cap for Free."""
    if plans.plan_key(user) == plans.PRO:
        return plans.limits(user)["max_sites"]
    return MAX_SITES_PER_USER


def manual_runs_for(user):
    """The manual runs per day cap for this user, same split as
    max_sites_for."""
    if plans.plan_key(user) == plans.PRO:
        return plans.limits(user)["manual_runs_per_day"]
    return MANUAL_RUNS_PER_DAY


def billable_site_count(store, user_id):
    """Sites counting against the plan cap. The seeded self
    monitoring site (the Watchdog watching its own public URL) is
    a system site, not a customer site, so it never eats a slot."""
    base = billing.base_url()
    count = 0
    for site in store.list_sites(user_id):
        if (site["name"] == SELF_MONITOR_NAME
                and str(site["base_url"]).rstrip("/") == base):
            continue
        count += 1
    return count


def signin_redirect():
    return RedirectResponse("/signin", status_code=303)


@app.on_event("startup")
def seed():
    store = get_store()
    owner = auth.ensure_owner(store)
    seed_all(store, user_id=owner["id"])
    seed_self_monitor(store, owner["id"], billing.base_url())


def landing_page():
    body = """<section class="hero">
<p class="eyebrow">For clinics, shops, and solo founders</p>
<h2>Your website, checked every night like a real customer</h2>
<p>You do not need a developer to find out your website broke. Website
Watchdog visits your site every night and walks through the journeys a
customer takes: signing in, sending a form, booking or checking out in test
mode. In the morning you get a short report in plain English: what worked,
what broke, and what it most likely means.</p>
<div class="cta-row"><a class="cta" href="/signup">Create a free account</a>
<a class="cta ghost" href="/signin">Sign in</a></div>
<p class="fine">No code to install. You only need your website address.</p>
</section>
<figure class="shot"><img src="/assets/dashboard.jpg"
alt="The Website Watchdog dashboard, showing watched sites, journeys, and latest results">
<figcaption>The Watchdog dashboard: every site you watch, its journeys, and
the latest result for each one, at a glance.</figcaption></figure>
<section class="card"><h2>How it works</h2>
<div class="steps">
<div class="step"><span class="step-num">1</span><h3>Add your website</h3>
<p>Sign up, paste your website address, and confirm it is yours to test.
That is the whole setup for a basic nightly check.</p></div>
<div class="step"><span class="step-num">2</span><h3>Pick what to test</h3>
<p>Choose a ready made journey, like a sign in or a contact form, or write
simple steps in plain words. For sign in journeys you can save a test
account, stored encrypted.</p></div>
<div class="step"><span class="step-num">3</span><h3>Read the morning report</h3>
<p>Each night the Watchdog runs your journeys in your timezone. If
something breaks you get an alert, and every morning a short summary says
what passed and what failed.</p></div>
</div></section>
<section class="card"><h2>What a failure report includes</h2>
<ul class="report-list">
<li>A screenshot of the page at the moment it failed</li>
<li>The exact steps taken, and the step where it stopped</li>
<li>A written diagnosis in plain language, with a severity rating</li>
<li>The browser errors and failed requests, ready to hand to whoever fixes it</li>
<li>A clear note when the same failure keeps coming back</li>
</ul></section>
<section class="card"><h2>Honest limits</h2>
<p>The Watchdog only reports. It never fixes, deploys, deletes, or pays, and
it never completes a real payment. It stops at CAPTCHA and at codes sent to a
real phone, unless you set up the test access package for your own site: your
permission, a test account, and a test door such as a staging URL or test
keys. You may only watch sites you own or have written permission to test.</p>
<p class="meta"><a href="/privacy">Privacy</a> | <a href="/terms">Terms</a> | <a href="/status">Status</a></p></section>"""
    body += support_contact_line()
    return page("Website Watchdog", body, active="/", public=True,
                subtitle="Nightly checks for live websites, with a plain "
                         "language report every morning.")


EVIDENCE_PAUSED_NOTICE = (
    "Evidence uploads are paused at the monthly budget. Screenshots and "
    "report files are being kept on local disk. Raise "
    "WATCHDOG_EVIDENCE_BUDGET_BYTES or WATCHDOG_EVIDENCE_BUDGET_OPS, or "
    "wait for the monthly reset, to resume.")


def evidence_pause_notice(store):
    """The evidence budget stop banner, or an empty string while
    uploads are flowing. The stop state is derived from the stored
    monthly counters, so it persists across restarts."""
    try:
        if storage.evidence_budget_status(store)["stopped"]:
            return f"<div class='notice'>{EVIDENCE_PAUSED_NOTICE}</div>"
    except Exception:
        pass
    return ""


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    user = current_user(request)
    if not user:
        return landing_page()
    store = get_store()
    uid = user["id"]
    sites = store.list_sites(uid)
    reports = store.list_reports(uid)
    journeys_all = store.list_journeys(user_id=uid)
    runs_all = store.list_runs(limit=100000, user_id=uid)
    failures_all = store.list_all_failures(limit=100000, user_id=uid)
    recurring = {(r["journey_id"], r["step_name"]) for r in store.recurring_failures(user_id=uid)}

    finished = [r for r in runs_all if r["status"] in ("pass", "fail")]
    passed = [r for r in finished if r["status"] == "pass"]
    pass_rate = f"{round(100.0 * len(passed) / len(finished))}%" if finished else "No runs yet"
    open_failure_groups = {(f.get("journey_id"), f["step_name"]) for f in failures_all}
    stats = [
        (str(len(sites)), "Sites watched"),
        (str(len(journeys_all)), "Journeys"),
        (str(len(runs_all)), "Runs in total"),
        (pass_rate, "Pass rate"),
        (str(len(open_failure_groups)), "Open failures"),
    ]
    stat_cards = "".join(
        f"<div class='stat'><div class='num'>{html.escape(num)}</div>"
        f"<div class='label'>{html.escape(label)}</div></div>"
        for num, label in stats)

    blocks = []
    for site in sites:
        last = store.last_run_for_site(site["id"])
        if last:
            status_html = status_pill(last["status"])
            when = (f"Last run: {status_html} "
                    f"<span class='when'>{fmt_dt(last['started_at'])}, "
                    f"{fmt_duration(last['duration_ms'])}</span>")
        else:
            status_html, when = "", "Never run yet."
        journey_rows = []
        for journey in store.list_journeys(site["id"], user_id=uid):
            badge = ""
            if any(jid == journey["id"] for jid, _step in recurring):
                badge = " <span class='badge'>recurring failure</span>"
            journey_rows.append(
                f"<tr><td>{html.escape(journey['name'])}{badge}</td>"
                f"<td>{len(journey['steps'])} steps</td>"
                f"<td><form class='inline' method='post' action='/runs'>"
                f"<input type='hidden' name='site_id' value='{site['id']}'>"
                f"<input type='hidden' name='journey_id' value='{journey['id']}'>"
                f"<button type='submit'>Run now</button></form></td></tr>")
        rows_html = "".join(journey_rows) or "<tr><td>No journeys yet.</td></tr>"
        blocks.append(
            f"<section class='card'><h2>{html.escape(site['name'])}</h2>"
            f"<p class='sub'>{html.escape(site['base_url'])}<br>{when}</p>"
            f"<div class='table-wrap'><table><tr><th>Journey</th><th>Size</th>"
            f"<th>Action</th></tr>{rows_html}</table></div></section>")

    report_items = "".join(
        f"<li><a href='/reports/{r['id']}'>{html.escape(r['title'])}</a>"
        f"<span class='date'>{fmt_dt(r['created_at'])}</span></li>"
        for r in reports[:8]) or "<li class='empty'>No reports yet.</li>"
    add_form = """<section class="card"><h2>Add a site</h2>
<p>Add your website, confirm it is yours to test, pick a journey template or
write simple steps, and optionally save a test account for sign in journeys.</p>
<div class="cta-row"><a class="cta" href="/sites/new">Add a site</a></div></section>"""
    body = (evidence_pause_notice(store)
            + f"<div class='stats'>{stat_cards}</div>"
            + "".join(blocks) + add_form
            + "<section class='card'><h2>Recent reports</h2>"
            f"<ul class='reports-list'>{report_items}</ul></section>")
    subtitle = ("Nightly checks for live websites. "
                "The Watchdog only reports, it never fixes, deploys, "
                "deletes, pays, or sends email.")
    if DEPLOYED_MODE:
        subtitle += (" Deployed mode: Run now queues the run for the "
                     "nightly worker instead of running a browser here.")
    return page("Website Watchdog", body, active="/", subtitle=subtitle, user=user)


MAX_SITES_PER_USER = int(os.environ.get("WATCHDOG_MAX_SITES", "10"))
MANUAL_RUNS_PER_DAY = int(os.environ.get("WATCHDOG_MANUAL_RUNS_PER_DAY", "25"))


@app.post("/sites")
def add_site(request: Request, name: str = Form(...), base_url: str = Form(...),
             owner_note: str = Form("")):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="sign in required")
    ok, error = security.validate_public_url(base_url)
    if not ok:
        raise HTTPException(status_code=400, detail=f"URL rejected: {error}")
    store = get_store()
    cap = max_sites_for(user)
    if billable_site_count(store, user["id"]) >= cap:
        raise HTTPException(status_code=429,
                            detail=f"site limit reached ({cap} per account)")
    site_id = store.add_site(name, base_url, owner_note, user_id=user["id"])
    return {"id": site_id}


@app.post("/runs")
def trigger_run(request: Request, site_id: int = Form(...), journey_id: int = Form(None)):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="sign in required")
    store = get_store()
    site = store.get_site(site_id, user_id=user["id"])
    if not site:
        raise HTTPException(status_code=404, detail="site not found")
    day_start = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00+00:00")
    run_cap = manual_runs_for(user)
    if store.count_runs_since(user["id"], day_start) >= run_cap:
        raise HTTPException(status_code=429,
                            detail=f"daily run limit reached ({run_cap})")
    if DEPLOYED_MODE:
        run_id = store.queue_run(site_id, journey_id)
        return {"status": "queued", "run_id": run_id, "site_id": site_id,
                "journey_id": journey_id,
                "note": "Deployed mode: the run is queued for the nightly worker. "
                        "The web service does not launch browsers."}

    def work():
        s = get_store()
        journey = s.get_journey(journey_id, user_id=user["id"]) if journey_id else None
        run_site_check(s, site, journey)

    threading.Thread(target=work, daemon=True).start()
    return {"status": "started", "site_id": site_id, "journey_id": journey_id}


@app.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request):
    user = current_user(request)
    if not user:
        return signin_redirect()
    store = get_store()
    sites = {s["id"]: s["name"] for s in store.list_sites(user["id"])}
    journeys = {j["id"]: j["name"] for j in store.list_journeys(user_id=user["id"])}
    rows = []
    for run in store.list_runs(limit=100, user_id=user["id"]):
        rows.append(
            f"<tr><td>{run['id']}</td>"
            f"<td>{html.escape(sites.get(run['site_id'], ''))}</td>"
            f"<td>{html.escape(journeys.get(run['journey_id'], 'generic check'))}</td>"
            f"<td>{status_pill(run['status'])}</td>"
            f"<td>{fmt_duration(run['duration_ms'])}</td>"
            f"<td>{fmt_dt(run['started_at'])}</td></tr>")
    if rows:
        body = ("<section class='card'><div class='table-wrap'>"
                "<table><tr><th>Run</th><th>Site</th><th>Journey</th><th>Status</th>"
                "<th>Duration</th><th>Started</th></tr>"
                + "".join(rows) + "</table></div>"
                "<p class='meta'>JSON version: <a href='/api/runs'>/api/runs</a></p>"
                "</section>")
    else:
        body = "<section class='card'><p class='empty'>No runs yet.</p></section>"
    return page("Run history", body, active="/runs", user=user,
                subtitle="Every check the Watchdog has run, newest first.")


@app.get("/api/runs")
def list_runs(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="sign in required")
    return get_store().list_runs(user_id=user["id"])


@app.get("/failures", response_class=HTMLResponse)
def failures_page(request: Request):
    user = current_user(request)
    if not user:
        return signin_redirect()
    store = get_store()
    failures = store.list_all_failures(user_id=user["id"])
    recurring = {(r["journey_id"], r["step_name"]): r
                 for r in store.recurring_failures(user_id=user["id"])}
    first_seen = {}
    for failure in reversed(failures):
        first_seen[failure["step_name"]] = failure["created_at"]
    rows = []
    for failure in failures:
        key = (failure.get("journey_id"), failure["step_name"])
        badge = ""
        if key in recurring:
            badge = (" <span class='badge'>recurring, "
                     f"{recurring[key]['streak']} runs in a row</span>")
        rows.append(
            f"<tr><td>{severity_pill(failure['severity'])}</td>"
            f"<td>{html.escape(failure['step_name'])}{badge}</td>"
            f"<td>{failure['run_id']}</td>"
            f"<td>{fmt_dt(first_seen.get(failure['step_name'], ''))}</td>"
            f"<td>{fmt_dt(failure['created_at'])}</td>"
            f"<td>{html.escape((failure['diagnosis'] or '')[:200])}</td></tr>")
    if failures:
        body = ("<section class='card'><div class='table-wrap'>"
                "<table><tr><th>Severity</th><th>Step</th><th>Run</th>"
                "<th>First seen</th><th>Latest</th><th>Diagnosis</th></tr>"
                + "".join(rows) + "</table></div></section>")
    else:
        body = "<section class='card'><p class='empty'>No failures recorded. A calm list.</p></section>"
    return page("Failures", body, active="/failures", user=user,
                subtitle="What broke, where, and how serious it is.")


@app.get("/reports/{report_id}", response_class=HTMLResponse)
def view_report(request: Request, report_id: int):
    user = current_user(request)
    if not user:
        return signin_redirect()
    store = get_store()
    report = store.get_report(report_id, user_id=user["id"])
    if not report:
        raise HTTPException(status_code=404, detail="report not found")
    shot_html = ""
    if report["run_id"]:
        run_failures = store.list_failures(report["run_id"])
        shots = {f["screenshot_path"] for f in run_failures if f["screenshot_path"]}
        for shot in shots:
            name = Path(shot).name
            shot_html += (
                "<section class='shot-card'>"
                f"<p class='cap'>Screenshot: <a href='/screenshots/{name}'>{name}</a></p>"
                f"<img src='/screenshots/{name}' alt='Run screenshot'></section>")
    meta = f"<p class='meta'>Created {fmt_dt(report['created_at'])}"
    if report["run_id"]:
        meta += f" | Run {report['run_id']}"
    meta += "</p>"
    body = shot_html + f"<div class='doc'><pre>{html.escape(report['body'])}</pre></div>" + meta
    return page(report["title"], body, active="", user=user)


@app.get("/screenshots/{name}")
def view_screenshot(name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(status_code=400, detail="bad name")
    if storage.s3_enabled():
        # The screenshot was written by a worker on another machine;
        # serve the bucket copy (get_evidence falls back to local).
        data = storage.get_evidence("screenshots", name)
        if data is not None:
            return Response(content=data, media_type="image/png")
        raise HTTPException(status_code=404, detail="screenshot not found")
    path = SCREENSHOTS_DIR / name
    if not path.exists():
        raise HTTPException(status_code=404, detail="screenshot not found")
    return FileResponse(path)


@app.get("/summary", response_class=HTMLResponse)
def view_summary(request: Request):
    user = current_user(request)
    if not user:
        return signin_redirect()
    text, draft_path, _report_id = morning_summary(get_store(), user_id=user["id"])
    mode_note = ("Email is in draft mode (no mail provider configured), so this "
                 "summary is recorded, not sent." if notify.email_mode() == "draft"
                 else "Email is configured and summaries are sent when enabled "
                      "in your account settings.")
    body = (evidence_pause_notice(get_store())
            + f"<div class='doc'><pre>{html.escape(text)}</pre></div>"
            f"<p class='meta'>{mode_note} <a href='/draft'>View the latest draft</a></p>")
    return page("Morning summary", body, active="/summary", user=user,
                subtitle="What ran last night, what passed, and what broke.")


@app.get("/draft", response_class=PlainTextResponse)
def view_draft(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="sign in required")
    store = get_store()
    entries = store.list_outbox(user["id"], limit=1)
    if entries:
        entry = entries[0]
        state = "sent" if entry["sent"] else "DRAFT, not sent"
        return (f"To: {entry['to_email']}\nSubject: {entry['subject']}\n"
                f"Status: {state}\n\n{entry['body']}")
    drafts = sorted(DRAFTS_DIR.glob("morning-summary-*.txt"))
    if not drafts:
        return "No email draft yet. Open the morning summary page to generate one."
    return drafts[-1].read_text(encoding="utf-8")


# ---- Phase 2: public pages, accounts, onboarding, account controls ----

def _auth_card(title, inner, message="", error="", public=True):
    note = f"<div class='notice'>{html.escape(message)}</div>" if message else ""
    err = f"<div class='error'>{html.escape(error)}</div>" if error else ""
    body = f"<section class='card auth-card'>{note}{err}{inner}</section>"
    return page(title, body, active="", public=public)


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page():
    body = """<section class="card legal"><h2>What we store</h2>
<p>Your account email, a salted hash of your password (never the password
itself), the websites and journeys you add, run results, failure reports with
screenshots, and your notification settings. Test account credentials you
save for your own sites are stored encrypted and are only decrypted in
memory while a journey runs.</p></section>
<section class="card legal"><h2>What we do with it</h2>
<p>Your data is used only to run your checks and send your alerts and
summaries. It is never sold, and one account can never see another
account's sites, runs, or reports.</p></section>
<section class="card legal"><h2>Your controls</h2>
<p>From your account page you can export everything we hold for you as
JSON, and delete your account and all of its data at any time. Deletion is
immediate and cannot be undone. Questions: contact the operator of this
deployment.</p></section>"""
    body += support_contact_line()
    return page("Privacy", body, active="/privacy", public=True,
                subtitle="Starter privacy policy for the Watchdog service.")


@app.get("/terms", response_class=HTMLResponse)
def terms_page():
    body = """<section class="card legal"><h2>What the service does</h2>
<p>Website Watchdog runs automated journeys against websites you add, on a
schedule, and reports what passed and what failed. It only reports. It
never fixes, deploys, deletes, or pays, and it never completes a real
payment.</p></section>
<section class="card legal"><h2>Your responsibilities</h2>
<p>You may only add websites you own or have written permission to test,
and you confirm that when you add a site. Deep journeys stop at CAPTCHA and
at codes sent to a real phone unless you set up the test access package for
your own site. Do not use the service to probe, load test, or interfere
with anyone else's website.</p></section>
<section class="card legal"><h2>Limits</h2>
<p>Accounts have rate limits and daily run caps, and diagnosis calls are
capped per account per month. The service is provided as is, without a
guarantee that every failure will be caught.</p></section>"""
    body += support_contact_line()
    return page("Terms", body, active="/terms", public=True,
                subtitle="Starter terms for the Watchdog service.")


@app.get("/status", response_class=HTMLResponse)
def status_page():
    """Public status page (Phase 3). Aggregate numbers only: no
    user emails, no customer site URLs, no per user data. The state
    comes from the most recent completed run across the whole
    system, and the counts cover the last 24 hours."""
    state, state_cls = "Operational", "pass"
    latest_when = "No runs yet"
    passed = failed = 0
    db_ok = True
    try:
        store = get_store()
        runs = store.list_runs(limit=100000)
    except Exception:
        db_ok = False
        runs = []
    if not db_ok:
        state, state_cls = "Down", "fail"
    else:
        finished = [r for r in runs if r["status"] in ("pass", "fail")]
        if finished:
            latest = finished[0]
            latest_when = fmt_dt(latest["started_at"])
            if latest["status"] == "fail":
                state, state_cls = "Degraded", "running"
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(hours=24)).isoformat(timespec="seconds")
        recent = [r for r in finished if str(r["started_at"]) >= cutoff]
        passed = sum(1 for r in recent if r["status"] == "pass")
        failed = sum(1 for r in recent if r["status"] == "fail")
    body = (f"<section class='card'><h2>Website Watchdog service status</h2>"
            f"<p><span class='pill {state_cls}'>{state}</span></p>"
            f"<p class='meta'>Latest completed run: {html.escape(latest_when)}</p>"
            f"<p>In the last 24 hours, across every watched site: "
            f"{passed} journeys passed, {failed} journeys failed.</p>"
            "<p class='meta'>Operational means the most recent completed "
            "run passed. Degraded means the latest run had failures (a "
            "watched site may be broken; the Watchdog itself is working). "
            "Down means the service cannot read its own database.</p>"
            "</section>")
    body += support_contact_line()
    return page("Status", body, active="/status", public=True,
                subtitle="Is the Watchdog itself up, in aggregate.")


# ---- Phase 3: plans and billing ----

def _plan_rows(user):
    free = plans.limits({"plan": "free"})
    pro = plans.limits({"plan": "pro"})
    rows = [
        ("Sites per account", free["max_sites"], pro["max_sites"]),
        ("Manual runs per day", free["manual_runs_per_day"],
         pro["manual_runs_per_day"]),
        ("Scheduled runs per day", free["daily_run_cap"], pro["daily_run_cap"]),
    ]
    current = plans.plan_key(user)
    body_rows = ""
    for label, free_value, pro_value in rows:
        body_rows += (f"<tr><td>{label}</td><td>{free_value}</td>"
                      f"<td>{pro_value}</td></tr>")
    return (f"<div class='table-wrap'><table><tr><th>Included</th>"
            f"<th>Free{' (your plan)' if current == 'free' else ''}</th>"
            f"<th>Pro{' (your plan)' if current == 'pro' else ''}</th></tr>"
            f"{body_rows}</table></div>")


@app.get("/billing", response_class=HTMLResponse)
def billing_page(request: Request, msg: str = "", error: str = ""):
    user = current_user(request)
    if not user:
        return signin_redirect()
    note = f"<div class='notice'>{html.escape(msg)}</div>" if msg else ""
    err = f"<div class='error'>{html.escape(error)}</div>" if error else ""
    current = plans.plan_key(user)
    configured = billing.billing_configured()
    if not configured:
        action = ("<div class='notice'>Billing is not switched on yet on "
                  "this deployment. The plans below are for information; "
                  "checkout opens once the operator connects Stripe. "
                  "Nothing can be charged until then.</div>")
    elif current == plans.PRO:
        if user.get("stripe_customer_id"):
            action = ("<p>You are on the Pro plan.</p>"
                      "<form method='post' action='/billing/portal'>"
                      "<button type='submit'>Manage billing</button></form>"
                      "<p class='meta'>Manage opens the Stripe billing "
                      "portal, where you can update your card or cancel.</p>")
        else:
            action = ("<p>You are on the Pro plan.</p>"
                      "<p class='meta'>No Stripe customer is linked to this "
                      "account yet, so there is no billing portal to open.</p>")
    else:
        action = ("<form method='post' action='/billing/checkout'>"
                  "<button type='submit'>Upgrade to Pro</button></form>"
                  "<p class='meta'>Checkout runs on Stripe's own pages. "
                  "The Watchdog never sees your card number.</p>")
    inner = (f"{note}{err}"
             f"<section class='card'><h2>Your plan: "
             f"{plans.plan_label(current)}</h2>{_plan_rows(user)}{action}"
             "</section>"
             "<section class='card'><h2>If a subscription ends</h2>"
             "<p>The account returns to the Free plan. Nothing is deleted: "
             "sites beyond the Free limit stay in place with their history, "
             "new sites cannot be added until the count is under the Free "
             "limit again, and nightly runs cover your sites in their "
             "existing order until the Free daily run cap is reached.</p>"
             "</section>")
    return page("Billing", inner, active="/billing", user=user,
                subtitle="Your plan, its limits, and how to change it.")


@app.post("/billing/checkout")
def billing_checkout(request: Request):
    user = current_user(request)
    if not user:
        return signin_redirect()
    if not billing.billing_configured():
        return RedirectResponse(
            "/billing?error=Billing is not switched on yet on this deployment.",
            status_code=303)
    if plans.plan_key(user) == plans.PRO:
        return RedirectResponse("/billing?msg=You are already on the Pro plan.",
                                status_code=303)
    base = public_base_url(request)
    try:
        session = billing.create_checkout_session(
            user, f"{base}/billing/success", f"{base}/billing/cancel")
    except billing.BillingError as exc:
        return RedirectResponse(f"/billing?error={html.escape(str(exc))}",
                                status_code=303)
    return RedirectResponse(session["url"], status_code=303)


@app.post("/billing/portal")
def billing_portal(request: Request):
    user = current_user(request)
    if not user:
        return signin_redirect()
    if not billing.billing_configured() or not user.get("stripe_customer_id"):
        return RedirectResponse(
            "/billing?error=There is no Stripe billing account to manage yet.",
            status_code=303)
    base = public_base_url(request)
    try:
        session = billing.create_portal_session(
            user["stripe_customer_id"], f"{base}/billing")
    except billing.BillingError as exc:
        return RedirectResponse(f"/billing?error={html.escape(str(exc))}",
                                status_code=303)
    return RedirectResponse(session["url"], status_code=303)


@app.get("/billing/success", response_class=HTMLResponse)
def billing_success(request: Request):
    user = current_user(request)
    if not user:
        return signin_redirect()
    inner = ("<section class='card'><h2>Checkout complete</h2>"
             "<p>Thank you. Your plan updates as soon as Stripe confirms "
             "the subscription, which is normally a few seconds. If the "
             "billing page still shows Free after a minute, the "
             "confirmation is still on its way.</p>"
             "<div class='cta-row'><a class='cta' href='/billing'>"
             "Back to billing</a></div></section>")
    return page("Checkout complete", inner, active="/billing", user=user)


@app.get("/billing/cancel", response_class=HTMLResponse)
def billing_cancel(request: Request):
    user = current_user(request)
    if not user:
        return signin_redirect()
    inner = ("<section class='card'><h2>Checkout cancelled</h2>"
             "<p>No charge was made, and your plan is unchanged.</p>"
             "<div class='cta-row'><a class='cta' href='/billing'>"
             "Back to billing</a></div></section>")
    return page("Checkout cancelled", inner, active="/billing", user=user)


@app.post("/billing/webhook")
async def stripe_webhook(request: Request):
    """Stripe calls this route, so it cannot require sign in. It
    acts only on events that verify against STRIPE_WEBHOOK_SECRET
    when one is set, and it only ever changes plan fields: a
    billing event cannot touch journey data, and a webhook problem
    cannot fail a run."""
    payload = await request.body()
    if not billing.billing_configured():
        return JSONResponse({"error": "billing is not configured"},
                            status_code=400)
    secret = billing.webhook_secret()
    if secret and not billing.verify_signature(
            payload, request.headers.get("stripe-signature", ""), secret):
        return JSONResponse({"error": "signature verification failed"},
                            status_code=400)
    try:
        event = json.loads(payload.decode("utf-8") or "{}")
    except Exception:
        return JSONResponse({"error": "invalid payload"}, status_code=400)
    outcome = billing.apply_event(get_store(), event)
    print(f"[billing] webhook {event.get('type')}: {outcome}")
    return JSONResponse({"received": True})


@app.get("/signup", response_class=HTMLResponse)
def signup_form(request: Request):
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    inner = """<form method="post" action="/signup">
<label class="field">Email <input name="email" type="email" required></label>
<label class="field">Password (at least 8 characters)
<input name="password" type="password" required minlength="8"></label>
<label class="field">Timezone <input name="timezone" value="UTC"></label>
<label class="field">Nightly run hour (0 to 23, your local time)
<input name="run_hour" type="number" min="0" max="23" value="3"></label>
<button type="submit">Create account</button></form>
<p class="meta">Already have an account? <a href="/signin">Sign in</a></p>"""
    return _auth_card("Create account", inner)


@app.post("/signup", response_class=HTMLResponse)
def signup_submit(request: Request, email: str = Form(...),
                  password: str = Form(...), timezone: str = Form("UTC"),
                  run_hour: int = Form(3)):
    store = get_store()
    email = email.strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        return _auth_card("Create account", "<p>That email does not look right.</p>",
                          error="Enter a valid email address.")
    if len(password) < 8:
        return _auth_card("Create account", "<p>Password too short.</p>",
                          error="Use at least 8 characters.")
    if store.get_user_by_email(email):
        return _auth_card("Create account",
                          "<p class='meta'>Already registered? <a href='/signin'>Sign in</a></p>",
                          error="An account with this email already exists.")
    user_id = store.create_user(email, auth.hash_password(password), verified=0,
                                timezone=timezone.strip() or "UTC",
                                run_hour=max(0, min(23, run_hour)))
    user = store.get_user(user_id)
    # Every new account also watches the Watchdog itself, so the
    # product monitors its own uptime from day one (Phase 3).
    seed_self_monitor(store, user_id, billing.base_url())
    _raw, link = auth.issue_link_token(store, user, "verify",
                                       base_url=public_base_url(request))
    if notify.email_mode() == "draft":
        inner = (f"<p>Your account is created. Email is in draft mode on this "
                 f"deployment, so instead of mailing the verification link, "
                 f"here it is:</p><p><a href='{link}'>{html.escape(link)}</a></p>"
                 "<p class='meta'>The link expires in 24 hours and works once.</p>")
    else:
        inner = ("<p>Your account is created. We emailed you a verification "
                 "link. Open it, then sign in.</p>")
    return _auth_card("Check your email", inner, message="Account created")


@app.get("/verify/{token}", response_class=HTMLResponse)
def verify_email(request: Request, token: str):
    store = get_store()
    row = auth.valid_link_token(store, token, "verify")
    if not row:
        return _auth_card("Verification failed",
                          "<p>This link is invalid, already used, or expired. "
                          "Sign in to get a fresh one.</p>",
                          error="Verification link not accepted.")
    store.set_user_verified(row["user_id"])
    store.mark_auth_token_used(row["id"])
    return RedirectResponse("/signin?msg=Email verified, sign in", status_code=303)


@app.get("/signin", response_class=HTMLResponse)
def signin_form(request: Request, msg: str = ""):
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    inner = """<form method="post" action="/signin">
<label class="field">Email <input name="email" type="email" required></label>
<label class="field">Password <input name="password" type="password" required></label>
<button type="submit">Sign in</button></form>
<p class="meta"><a href="/forgot">Forgot your password?</a> |
New here? <a href="/signup">Create an account</a></p>"""
    return _auth_card("Sign in", inner, message=msg)


@app.post("/signin")
def signin_submit(request: Request, email: str = Form(...),
                  password: str = Form(...)):
    store = get_store()
    user = store.get_user_by_email(email.strip().lower())
    if not user or not auth.verify_password(password, user["password_hash"]):
        return _auth_card("Sign in", "<p>Try again.</p>",
                          error="Email or password is wrong.")
    if not user["verified"]:
        _raw, link = auth.issue_link_token(store, user, "verify",
                                           base_url=public_base_url(request))
        if notify.email_mode() == "draft":
            inner = (f"<p>Your email is not verified yet. Draft mode link:</p>"
                     f"<p><a href='{link}'>{html.escape(link)}</a></p>")
        else:
            inner = "<p>Your email is not verified yet. A fresh link was emailed.</p>"
        return _auth_card("Verify your email", inner,
                          error="Verify your email before signing in.")
    raw = auth.create_session(store, user["id"])
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(SESSION_COOKIE, raw, max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax")
    return resp


@app.post("/signout")
def signout(request: Request):
    raw = request.cookies.get(SESSION_COOKIE)
    if raw:
        get_store().delete_session(auth.hash_token(raw))
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.get("/forgot", response_class=HTMLResponse)
def forgot_form():
    inner = """<form method="post" action="/forgot">
<label class="field">Email <input name="email" type="email" required></label>
<button type="submit">Send reset link</button></form>"""
    return _auth_card("Forgot password", inner)


@app.post("/forgot", response_class=HTMLResponse)
def forgot_submit(request: Request, email: str = Form(...)):
    store = get_store()
    user = store.get_user_by_email(email.strip().lower())
    inner = ("<p>If an account exists for that email, a reset link is on its "
             "way. It expires in 2 hours.</p>")
    if user:
        _raw, link = auth.issue_link_token(store, user, "reset",
                                           base_url=public_base_url(request))
        if notify.email_mode() == "draft":
            inner += (f"<p>Draft mode link: <a href='{link}'>"
                      f"{html.escape(link)}</a></p>")
    return _auth_card("Forgot password", inner, message="Request received")


@app.get("/reset/{token}", response_class=HTMLResponse)
def reset_form(request: Request, token: str):
    store = get_store()
    if not auth.valid_link_token(store, token, "reset"):
        return _auth_card("Reset failed",
                          "<p>This link is invalid, already used, or expired.</p>",
                          error="Reset link not accepted.")
    inner = f"""<form method="post" action="/reset/{html.escape(token)}">
<label class="field">New password (at least 8 characters)
<input name="password" type="password" required minlength="8"></label>
<button type="submit">Set new password</button></form>"""
    return _auth_card("Set a new password", inner)


@app.post("/reset/{token}")
def reset_submit(request: Request, token: str, password: str = Form(...)):
    store = get_store()
    row = auth.valid_link_token(store, token, "reset")
    if not row:
        return _auth_card("Reset failed",
                          "<p>This link is invalid, already used, or expired.</p>",
                          error="Reset link not accepted.")
    if len(password) < 8:
        return _auth_card("Set a new password", "<p>Password too short.</p>",
                          error="Use at least 8 characters.")
    store.update_user_password(row["user_id"], auth.hash_password(password))
    store.mark_auth_token_used(row["id"])
    store.delete_user_sessions(row["user_id"])
    return RedirectResponse("/signin?msg=Password updated, sign in", status_code=303)


@app.get("/unsubscribe/{token}", response_class=HTMLResponse)
def unsubscribe(request: Request, token: str):
    store = get_store()
    row = store.get_auth_token(auth.hash_token(token), "unsubscribe")
    if row:
        store.update_user_settings(row["user_id"], alerts_enabled=0,
                                   summary_enabled=0, unsubscribed=1)
        body = ("<section class='card'><h2>Unsubscribed</h2>"
                "<p>Alert and summary emails are off for your account. "
                "You can turn them back on from your account page.</p></section>")
    else:
        body = ("<section class='card'><h2>Link not recognized</h2>"
                "<p>This unsubscribe link does not match an account.</p></section>")
    return page("Unsubscribe", body, active="", public=True)


TIMEZONE_HINTS = ("UTC, America/Chicago, America/New_York, America/Los_Angeles, "
                  "Europe/London, Europe/Berlin, Asia/Kolkata, Asia/Singapore, "
                  "Australia/Sydney")


@app.get("/sites/new", response_class=HTMLResponse)
def new_site_form(request: Request, error: str = ""):
    user = current_user(request)
    if not user:
        return signin_redirect()
    template_options = "".join(
        f"<option value='{key}'>{html.escape(label)}</option>"
        for key, label in onboarding.TEMPLATE_LABELS.items())
    door_options = "".join(
        f"<option value='{value}'>{label}</option>" for value, label in [
            ("none", "None, deep journeys stop at CAPTCHA"),
            ("test_keys", "CAPTCHA test keys on the site"),
            ("test_account_exempt", "Test account is exempt from CAPTCHA"),
            ("staging", "Staging URL instead of production"),
            ("allowlist", "Runner allowlisted by IP or header")])
    err = f"<div class='error'>{html.escape(error)}</div>" if error else ""
    inner = f"""{err}
<form method="post" action="/sites/new">
<section class="card"><h2><span class="step-chip">1</span>Your site</h2>
<p class="guide">Start with the basics. The name is only for your dashboard; the base URL is the front door the Watchdog visits first.</p>
<label class="field">Name <input name="name" required></label>
<label class="field">Base URL <input name="base_url" required placeholder="https://example.com"></label>
<label class="field check"><input type="checkbox" name="permission" value="yes" required>
<span>I own this website, or I have written permission from its owner to run
automated journeys against it.</span></label></section>
<section class="card"><h2><span class="step-chip">2</span>Test access package (optional)</h2>
<p class="guide">Only needed for journeys that sign in. If your site has a CAPTCHA or sends codes to a phone, a test door lets the Watchdog through without weakening security for real visitors. Skip this section if your journeys do not sign in.</p>
<label class="field">Test door
<select name="test_door">{door_options}</select></label>
<label class="field">Staging URL (when the test door is a staging URL)
<input name="staging_url" placeholder="https://staging.example.com"></label>
<label class="field">Test account username
<input name="test_username" autocomplete="off"></label>
<label class="field">Test account password
<input name="test_password" type="password" autocomplete="off"></label>
<p class="meta">Credentials are stored encrypted and used only as
env:WATCHDOG_SITE_USER and env:WATCHDOG_SITE_PASS in your journeys.
If this deployment has no encryption key configured, saving credentials is
refused rather than stored in plain text.</p></section>
<section class="card"><h2><span class="step-chip">3</span>Choose a journey template</h2>
<p class="guide">Pick the journey closest to what a customer does. Fill only the fields that template needs; each label says which template the field belongs to.</p>
<label class="field">Template <select name="template">{template_options}</select></label>
<label class="field">Sign in page path (sign in template) <input name="login_path" value="/login"></label>
<label class="field">Username field selector <input name="username_selector" placeholder="#email"></label>
<label class="field">Password field selector <input name="password_selector" placeholder="#password"></label>
<label class="field">Form page path (form template) <input name="form_path" value="/contact"></label>
<label class="field">Form fields, one per line as selector = value
<textarea name="form_fields" placeholder="#name = Watchdog Test&#10;#email = test@example.com"></textarea></label>
<label class="field">Booking start path (booking template) <input name="start_path" value="/"></label>
<label class="field">Button text to click (booking template) <input name="button_text"></label>
<label class="field">Submit button selector (sign in and form templates)
<input name="submit_selector" placeholder="button[type=submit]"></label>
<label class="field">Success text to check for <input name="success_text"></label>
</section>
<section class="card"><h2><span class="step-chip">4</span>Or write custom steps</h2>
<p class="guide">Prefer exact control? Write your own steps instead.</p>
<p class="meta">One step per line: goto | url, click | selector,
type | selector | value, assert_text | text. When this box has steps, it is
used instead of the template. Reference the test account as
env:WATCHDOG_SITE_USER and env:WATCHDOG_SITE_PASS.</p>
<label class="field">Custom steps
<textarea name="custom_steps" placeholder="goto | /login&#10;type | #email | env:WATCHDOG_SITE_USER&#10;click | #go&#10;assert_text | Welcome"></textarea></label>
<label class="field">Journey name <input name="journey_name" value="Custom journey"></label>
<div class="form-actions"><button type="submit">Add site and journey</button></div></section>
</form>"""
    return page("Add a site", inner, active="", user=user,
                subtitle="Add a website you own or have permission to test.")


@app.post("/sites/new", response_class=HTMLResponse)
def new_site_submit(request: Request, name: str = Form(...),
                    base_url: str = Form(...), permission: str = Form(""),
                    test_door: str = Form("none"), staging_url: str = Form(""),
                    test_username: str = Form(""), test_password: str = Form(""),
                    template: str = Form("load"), login_path: str = Form(""),
                    username_selector: str = Form(""),
                    password_selector: str = Form(""),
                    submit_selector: str = Form(""), success_text: str = Form(""),
                    form_path: str = Form(""), form_fields: str = Form(""),
                    start_path: str = Form(""), button_text: str = Form(""),
                    custom_steps: str = Form(""), journey_name: str = Form("")):
    user = current_user(request)
    if not user:
        return signin_redirect()
    store = get_store()

    def fail(message):
        return new_site_form(request, error=message)

    if permission != "yes":
        return fail("Confirm that you own this site or have written permission "
                    "to test it. The Watchdog does not run against sites without that.")
    ok, error = security.validate_public_url(base_url)
    if not ok:
        return fail(f"Base URL rejected: {error}")
    staging_url = staging_url.strip()
    if staging_url:
        ok, error = security.validate_public_url(staging_url)
        if not ok:
            return fail(f"Staging URL rejected: {error}")
    cap = max_sites_for(user)
    if billable_site_count(store, user["id"]) >= cap:
        return fail(f"Site limit reached ({cap} per account on the "
                    f"{plans.plan_label(plans.plan_key(user))} plan).")
    ciphertext = ""
    if test_username.strip() or test_password.strip():
        if not crypto.credentials_available():
            return fail("This deployment has no encryption key configured "
                        "(WATCHDOG_SECRET_KEY), so test account credentials "
                        "cannot be stored. Leave them blank, or ask the "
                        "operator to set the key.")
        import json as _json
        ciphertext = crypto.encrypt_credential(_json.dumps(
            {"username": test_username.strip(), "password": test_password}))
    fields = {
        "login_path": login_path, "username_selector": username_selector,
        "password_selector": password_selector, "submit_selector": submit_selector,
        "success_text": success_text, "form_path": form_path,
        "form_fields": form_fields, "start_path": start_path,
        "button_text": button_text,
    }
    try:
        if custom_steps.strip():
            steps = onboarding.parse_custom_steps(custom_steps, base_url)
            journey_label = journey_name.strip() or "Custom journey"
            payload = {"steps": steps,
                       "config": {"stop_on_real_payment": True,
                                  "stop_on_external_code": True}}
        else:
            journey_label, payload = onboarding.build_template_journey(
                template, base_url, fields)
    except ValueError as exc:
        return fail(str(exc))
    site_id = store.add_site(name.strip(), base_url.strip(), user_id=user["id"],
                             permission_confirmed=1, test_door=test_door,
                             staging_url=staging_url, cred_ciphertext=ciphertext)
    ref = "encrypted test account on file" if ciphertext else ""
    store.add_journey(site_id, journey_label, payload, ref)
    return RedirectResponse("/", status_code=303)


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request, saved: str = ""):
    user = current_user(request)
    if not user:
        return signin_redirect()
    note = "<div class='notice'>Settings saved.</div>" if saved else ""
    alerts_checked = "checked" if user["alerts_enabled"] else ""
    summary_checked = "checked" if user["summary_enabled"] else ""
    inner = f"""{note}
<section class="card"><h2>Account settings</h2>
<p class="sub">{html.escape(user['email'])}</p>
<form method="post" action="/account/settings">
<label class="field">Timezone (IANA name, for example America/Chicago)
<input name="timezone" value="{html.escape(user['timezone'] or 'UTC')}"></label>
<p class="meta">Common zones: {TIMEZONE_HINTS}</p>
<label class="field">Nightly run hour (0 to 23, your local time)
<input name="run_hour" type="number" min="0" max="23" value="{user['run_hour']}"></label>
<label class="field check"><input type="checkbox" name="alerts" value="yes" {alerts_checked}>
<span>Email me when a check fails</span></label>
<label class="field check"><input type="checkbox" name="summary" value="yes" {summary_checked}>
<span>Email me the morning summary</span></label>
<button type="submit">Save settings</button></form></section>
<section class="card"><h2>Your data</h2>
<p>Download everything the Watchdog holds for your account: sites,
journeys, runs, failures, and reports, as one JSON file.</p>
<div class="cta-row"><a class="cta ghost" href="/account/export">Export my data</a></div></section>
<section class="card danger"><h2>Delete account</h2>
<p>This removes your account, your sites, journeys, runs, failures, and
reports. It cannot be undone.</p>
<form method="post" action="/account/delete">
<label class="field">Confirm with your password
<input name="password" type="password" required></label>
<button type="submit">Delete my account and data</button></form></section>"""
    return page("Account", inner, active="/account", user=user,
                subtitle="Settings, data export, and account deletion.")


@app.post("/account/settings")
def account_settings(request: Request, timezone: str = Form("UTC"),
                     run_hour: int = Form(3), alerts: str = Form(""),
                     summary: str = Form("")):
    user = current_user(request)
    if not user:
        return signin_redirect()
    from zoneinfo import ZoneInfo
    tz = timezone.strip() or "UTC"
    try:
        ZoneInfo(tz)
    except Exception:
        tz = "UTC"
    store = get_store()
    store.update_user_settings(
        user["id"], timezone=tz, run_hour=max(0, min(23, run_hour)),
        alerts_enabled=1 if alerts == "yes" else 0,
        summary_enabled=1 if summary == "yes" else 0,
        unsubscribed=0 if (alerts == "yes" or summary == "yes") else None)
    return RedirectResponse("/account?saved=1", status_code=303)


@app.get("/account/export")
def account_export(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="sign in required")
    import json as _json
    data = get_store().export_user_data(user["id"])
    body = _json.dumps(data, indent=2, default=str)
    return Response(body, media_type="application/json", headers={
        "Content-Disposition": "attachment; filename=watchdog-export.json"})


@app.post("/account/delete", response_class=HTMLResponse)
def account_delete(request: Request, password: str = Form(...)):
    user = current_user(request)
    if not user:
        return signin_redirect()
    store = get_store()
    if not auth.verify_password(password, user["password_hash"]):
        return account_page(request)
    store.delete_user(user["id"])
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(SESSION_COOKIE)
    return resp
