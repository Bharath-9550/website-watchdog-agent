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
import os
import threading
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

from .db import Store
from .runner import DATA_DIR, DRAFTS_DIR, SCREENSHOTS_DIR, morning_summary, run_site_check
from .seeding import seed_all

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


def page(title, body, active="/", subtitle=""):
    nav = "".join(
        f"<a href='{href}'{' class=active' if href == active else ''}>{label}</a>"
        for href, label in NAV_ITEMS)
    sub = f"<p>{html.escape(subtitle)}</p>" if subtitle else ""
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{html.escape(title)} | Website Watchdog</title>{STYLE}</head>"
        "<body><div class='layout'>"
        "<aside class='sidebar'>"
        "<div class='brand'><span class='mark'>&#9679;</span> Website Watchdog</div>"
        "<div class='status-line'>Nightly checks for live websites</div>"
        f"<nav class='side-nav'>{nav}</nav>"
        "<div class='side-foot'>The Watchdog only reports. It never fixes, "
        "deploys, deletes, pays, or sends email.</div>"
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


@app.on_event("startup")
def seed():
    seed_all(get_store())


@app.get("/", response_class=HTMLResponse)
def dashboard():
    store = get_store()
    sites = store.list_sites()
    reports = store.list_reports()
    journeys_all = store.list_journeys()
    runs_all = store.list_runs(limit=100000)
    failures_all = store.list_all_failures(limit=100000)
    recurring = {(r["journey_id"], r["step_name"]) for r in store.recurring_failures()}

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
        for journey in store.list_journeys(site["id"]):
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
<form class="add-form" method="post" action="/sites">
<label>Name <input name="name" required></label>
<label>URL <input name="base_url" required size="42"></label>
<button type="submit">Add site</button>
</form></section>"""
    body = (f"<div class='stats'>{stat_cards}</div>"
            + "".join(blocks) + add_form
            + "<section class='card'><h2>Recent reports</h2>"
            f"<ul class='reports-list'>{report_items}</ul></section>")
    subtitle = ("Nightly checks for live websites. "
                "The Watchdog only reports, it never fixes, deploys, "
                "deletes, pays, or sends email.")
    if DEPLOYED_MODE:
        subtitle += (" Deployed mode: Run now queues the run for the "
                     "nightly worker instead of running a browser here.")
    return page("Website Watchdog", body, active="/", subtitle=subtitle)


@app.post("/sites")
def add_site(name: str = Form(...), base_url: str = Form(...), owner_note: str = Form("")):
    store = get_store()
    site_id = store.add_site(name, base_url, owner_note)
    return {"id": site_id}


@app.post("/runs")
def trigger_run(site_id: int = Form(...), journey_id: int = Form(None)):
    store = get_store()
    site = store.get_site(site_id)
    if not site:
        raise HTTPException(status_code=404, detail="site not found")
    if DEPLOYED_MODE:
        run_id = store.queue_run(site_id, journey_id)
        return {"status": "queued", "run_id": run_id, "site_id": site_id,
                "journey_id": journey_id,
                "note": "Deployed mode: the run is queued for the nightly worker. "
                        "The web service does not launch browsers."}

    def work():
        s = get_store()
        journey = s.get_journey(journey_id) if journey_id else None
        run_site_check(s, site, journey)

    threading.Thread(target=work, daemon=True).start()
    return {"status": "started", "site_id": site_id, "journey_id": journey_id}


@app.get("/runs", response_class=HTMLResponse)
def runs_page():
    store = get_store()
    sites = {s["id"]: s["name"] for s in store.list_sites()}
    journeys = {j["id"]: j["name"] for j in store.list_journeys()}
    rows = []
    for run in store.list_runs(limit=100):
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
    return page("Run history", body, active="/runs",
                subtitle="Every check the Watchdog has run, newest first.")


@app.get("/api/runs")
def list_runs():
    return get_store().list_runs()


@app.get("/failures", response_class=HTMLResponse)
def failures_page():
    store = get_store()
    failures = store.list_all_failures()
    recurring = {(r["journey_id"], r["step_name"]): r for r in store.recurring_failures()}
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
    return page("Failures", body, active="/failures",
                subtitle="What broke, where, and how serious it is.")


@app.get("/reports/{report_id}", response_class=HTMLResponse)
def view_report(report_id: int):
    store = get_store()
    report = store.get_report(report_id)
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
    return page(report["title"], body, active="")


@app.get("/screenshots/{name}")
def view_screenshot(name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(status_code=400, detail="bad name")
    path = SCREENSHOTS_DIR / name
    if not path.exists():
        raise HTTPException(status_code=404, detail="screenshot not found")
    return FileResponse(path)


@app.get("/summary", response_class=HTMLResponse)
def view_summary():
    text, draft_path, _report_id = morning_summary(get_store())
    body = (f"<div class='doc'><pre>{html.escape(text)}</pre></div>"
            f"<p class='meta'>Email draft file: {html.escape(draft_path)} "
            "(draft only, never auto sent). <a href='/draft'>View the draft</a></p>")
    return page("Morning summary", body, active="/summary",
                subtitle="What ran last night, what passed, and what broke.")


@app.get("/draft", response_class=PlainTextResponse)
def view_draft():
    drafts = sorted(DRAFTS_DIR.glob("morning-summary-*.txt"))
    if not drafts:
        return "No email draft yet. Open the morning summary page to generate one."
    return drafts[-1].read_text(encoding="utf-8")
