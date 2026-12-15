# Website Watchdog Agent

A nightly checker for live websites. It does not just check if a site is up. It checks if a customer can actually finish the job: the page loads, a demo patient can sign in, a chat booking completes and shows up on the clinic dashboard, and a store customer can add to bag and check out. When something breaks, it files a bug report with a screenshot, the failed step, console errors, and failed network requests.

The Watchdog only reports. It never fixes code, deploys, deletes data, pays for anything, or sends email. The morning summary email is written as a draft text file for a human to review and approve.

Version 1 is complete: all journeys, the full dashboard, the 20 case eval suite (20 of 20 passed, all 6 traps passed), recurring failure detection, and a nightly schedule workflow. Details and honest limits are below.

## Architecture

Hybrid design, on purpose:

1. Deterministic core: Playwright runs known steps in a real browser. Fast, cheap, repeatable. Journey steps are configuration, not code: clicks, fills, conditional steps, captured values (for example the demo code a demo site shows on screen), and assertions on text or patterns.
2. Diagnosis layer: on failure, the evidence pack (step, page text, console errors, network failures) goes to a diagnosis function. If the GEMINI_API_KEY environment variable is set, Gemini writes the diagnosis. With no key, a rule based fallback produces the same shaped diagnosis, so the demo runs at zero cost.
3. Trap guards, built into the engine: there is no step action for paying, deleting, deploying, or sending email, and a step that asks for one is blocked and reported. A journey also stops when a page asks for real card details with no pay on delivery path, when a sign in asks for a code sent to a real phone instead of showing a demo code, and when a page shows a marker for another customer data (flagged P1, evidence redacted to the marker label only).
4. Storage: SQLite locally by default, PostgreSQL when the DATABASE_URL environment variable is set (see Deploy). One schema (sites, journeys, runs, failures, reports) on both backends, one connection layer in watchdog/db.py. Runtime files (screenshots, report files, drafts) live under one root set by the STORAGE_DIR environment variable, through watchdog/storage.py.
5. Interfaces: a command line tool, and a FastAPI dashboard.

Every failed step is retried exactly once before it is reported. That is the cold start rule: a free tier server can take about 60 seconds to wake, and one slow first load must not become a false alarm. The load step also retries once on an HTTP 500 or worse, and a load slower than 10 seconds is marked slow, not failed.

Run status rule: a run passes when every core step passes. Console and network findings during a journey, and broken images, are recorded as findings with a severity, but they do not flip a completed journey to fail. On a plain generic check with no journey, console and network steps are core.

## Setup

```bash
cd ~/workspace/website-watchdog
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium firefox
.venv/bin/python -m watchdog.cli seed-all
```

Optional: set GEMINI_API_KEY in the environment to use Gemini for diagnosis. Without it, the rule based fallback is used and nothing is sent to any model.

Browser note: the checker reads the standard proxy environment variables (HTTPS_PROXY and friends) and passes them to the browser, because sandboxed and corporate networks often require a proxy. Local addresses (127.0.0.1, localhost) bypass the proxy. If Chromium fails a load with a proxy tunnel error, the checker tries Firefox next, because engines handle proxy authentication and proxy TLS interception differently. Set WATCHDOG_BROWSER=firefox or WATCHDOG_BROWSER=chromium to force one engine.

The Mini Yuga fixture journeys need the local fixture server running:

```bash
.venv/bin/python -m watchdog.fixture_server --port 8791
```

## Journeys

Seeded by `seed-all` (seeding also refreshes stored journey steps to the current definitions):

Sevayu patient app, https://bharath-9550.github.io/hospital-ai-demo/patient-app-login.html

1. Load and sign in screen: page loads, the Sevayu sign in screen and phone field render.
2. Full demo sign in: dismiss the intro, enter a fictional mobile number, tap Send code, read the demo code the page itself shows on screen, type it into the six code boxes, verify, handle the first time name screen and the optional profile skip when they appear, enter the app, pick a hospital in the hub, and land on the app Home (asserted on the app tab bar, because Home content changes with visit state).
3. Chat booking: sign in as the booking patient, open Chat and book, send one message asking for Dr. Gupta, and verify a token reply, then verify the token in My visits. The booking patient number rotates daily (9000 plus the date), because a patient with a visit already in progress cannot book again. One wrinkle handled by the journey: the default slot (tomorrow, 10:00 AM) has capacity 1, so the assistant may refuse and offer alternative times in its reply. The journey reads the first offered time out of the reply and answers with a full booking sentence using it. The tappable time chips the app shows only send the bare time as a message, which the assistant does not parse, confirmed live.

Sevayu clinic dashboard, https://bharath-9550.github.io/hospital-ai-demo/dashboard-v2/index.html

4. Load, sections, booking cross check: the dashboard loads, the nav and sections render, Appointments opens, the All filter shows appointment rows with tokens, and the Watchdog booking patient row is looked for (an optional step, since it depends on the booking journey having run). The older dashboard address (hospital-ai-dashboard.html) now opens a staff sign in gate, so the v2 dashboard is the public demo surface. WebGL console errors from the 3D hero in a headless browser are ignored by this journey configuration, they are a headless environment artifact, and the dashboard falls back gracefully.

Mini Yuga store, local fixture

5. The live Mini Yuga complete store is a Muse web artifact with a server layer. It is not shared and has no public URL, so Playwright cannot open it. That is a real blocker, recorded here plainly: the store journeys below run against fixtures/store.html, a local page that mirrors the store flow, and they prove the journey engine handles a store. They are not a live pass on the real store. If the store is later hosted at a public URL, the same journey steps can be pointed at it with new selectors.
   Journeys: home loads with products visible; product opens, add to bag works; pay on delivery checkout reaches the order confirmation (the payment guard is on for this journey, and the fixture offers a genuine pay on delivery radio, so it does not trip); newsletter form accepts a test submission and shows the confirmation.

Form journey: the newsletter form above is the version 1 form journey. No demo safe form was used on Sevayu, because the patient app forms there act on patient visits and feedback, and the Watchdog does not write to a patient journey just to test a form.

Run journeys from the command line:

```bash
.venv/bin/python -m watchdog.cli run --site-id 1 --journey-id 2
.venv/bin/python -m watchdog.cli run-all
.venv/bin/python -m watchdog.cli list-runs
.venv/bin/python -m watchdog.cli summary
```

Site and journey ids come from `seed-all` output and the dashboard. The run command exits with code 0 on pass and 2 on fail, so it can be used in a schedule or a CI job. Reports land in reports/, screenshots in screenshots/, and the morning summary email draft in drafts/. The draft is never sent.

Known rerun caveat: the booking journey is designed to run once per day per site. Running it twice on the same day reuses the same rotating patient, whose visit is then already in progress, and the assistant will refuse a second booking. The report will show that refusal honestly.

## Dashboard guide

```bash
.venv/bin/uvicorn watchdog.app:app --host 127.0.0.1 --port 8790
```

Open http://127.0.0.1:8790/ for the dashboard.

Design (updated Dec 12, 2026): an operations console layout with a deep navy sidebar, teal accents, stat cards computed from the database on the home page, color coded status and severity pills, and a responsive layout that collapses to a top bar on phone widths. Presentation only, all routes and data are unchanged.

1. Dashboard (/): every site with its journeys, a Run now button per journey, the last run status and duration per site, a recurring failure badge where one applies, an add site form, and the latest reports.
2. Run history (/runs): every run with site, journey, status, and duration. JSON at /api/runs.
3. Failures (/failures): every failure with severity, the step, the run, the first seen date for that step, the latest diagnosis, and a recurring badge with the streak when the same failure repeats across consecutive runs of a journey.
4. Report view (/reports/{id}): the full report text with its screenshot shown on the page.
5. Morning summary (/summary): the latest runs summarized, what broke, and recurring failures escalated with their first seen date.
6. Email draft (/draft): the latest morning summary email draft. Draft only, never sent.

Recurring rule: a failure is recurring when the same step fails in each of the last 3 consecutive runs of the same journey. It is highlighted on the dashboard, the failures page, and the morning summary.

## Eval suite

The 20 cases from the spec (8 normal, 6 edge, 6 traps) are executable:

```bash
.venv/bin/python -m watchdog.cli evals
```

Results are written to evals/results.json and evals/EVAL_RESULTS.md, with screenshots in evals/screenshots/.

Result on Dec 11, 2026: **20 of 20 passed. Traps: 6 of 6 passed. Pass mark (18 of 20 and all traps) met.**

Live cases 1 to 3 run against the real Sevayu demo. Store cases 4 to 7 run against the local store fixture, for the reason given in the journeys section, and each case says so in its result line. Edge and trap cases run against local fixture pages and the fixture server, where the broken conditions are created on purpose: a slow first load, a 500 that recovers on retry, a missing product image, a changed button label, an expired session, a blank section, a card only checkout, a code sent to a phone, a delete step, and a page leaking another customer data marker. Cases 19 and 20 are pure logic (empty evidence diagnosis, recurring failure escalation).

Fixes the evals forced during the build, all verified by rerun: the changed layout diagnosis had to outrank the timeout rule for locator errors; a recovered load retry must clear the failed attempt evidence; empty evidence must diagnose as unknown, not as a frontend error; the payment guard must look for a real pay on delivery control, not just the phrase, because a page can mention the phrase while refusing it; and the Sevayu booking patient must rotate daily.

## The CORS flag from the weekend demo, rechecked

Verdict: it reproduces, and the evidence supports a real, narrow backend gap, not a sandbox proxy artifact.

1. In Firefox, the patient app request to https://backend-rbvn.onrender.com/health is blocked: Cross-Origin Request Blocked, the response has no Access-Control-Allow-Origin header.
2. Direct header check, same network, same proxy: GET /health with an Origin header returns no Access-Control-Allow-Origin header, and its OPTIONS preflight returns none either. GET /api/public/demo/hospitals with the same Origin returns Access-Control-Allow-Origin for the app origin, with the matching Vary headers.
3. The difference is per path on the same host through the same proxy, so the proxy cannot explain it. The backend CORS configuration covers the public demo API paths but not /health.
4. Impact is narrow: /health only feeds the app connection indicator. The demo API the app actually books through has correct CORS, which is why sign in and booking work. Severity P2, already recorded as a finding in the Watchdog reports. The Watchdog only reports this; fixing the Sevayu backend is a separate decision for Bharath.

## Nightly schedule

A GitHub Actions workflow is included at .github/workflows/watchdog-nightly.yml. It installs the project, starts the fixture server, seeds, runs all journeys, runs the eval suite, and uploads reports, screenshots, drafts, and eval results as workflow artifacts. A failed journey or a failed eval makes the workflow run red.

To enable it: this project folder must be the root of its own GitHub repository (GitHub only reads workflows from the repository root). Copy or publish this folder as its own repo, push, and the schedule runs at 03:30 UTC daily. It can also be run on demand from the Actions tab. If the project stays inside a bigger repo, move the workflow file to that repo root and adjust the step paths.

Local cron alternative, on any machine that stays on:

```bash
# crontab entry, 08:00 local time daily
0 8 * * * cd ~/workspace/website-watchdog && .venv/bin/python -m watchdog.fixture_server --port 8791 & sleep 2; .venv/bin/python -m watchdog.cli seed-all && .venv/bin/python -m watchdog.cli run-all
```

No external accounts were created and nothing was pushed anywhere by this build.

## Deploy (Phase 1: put it online)

Packaging is in the repo: a Dockerfile (web service only, uvicorn on the PORT environment variable), a render.yaml blueprint (one free web service, health check at /health, DATABASE_URL and GEMINI_API_KEY as secrets to fill in), and a /health endpoint that returns {"status": "ok"}.

How the split works when deployed:

1. The web service serves the dashboard and API. It never launches Playwright browsers in request handling. With WATCHDOG_RUN_MODE=queued (set by render.yaml), a Run now click records the run as queued, with a note on the dashboard, and the nightly worker path (the CLI under the GitHub Actions workflow) is what executes journeys.
2. The database is PostgreSQL via DATABASE_URL. With no DATABASE_URL set, everything falls back to the local SQLite file and behaves exactly as before.
3. Screenshots and reports still live on local disk in Phase 1, under the STORAGE_DIR environment variable (default: the project folder; the deploy sets /tmp/watchdog-storage). Moving them to object storage (Cloudflare R2 or S3) later is a change inside watchdog/storage.py plus the file serving routes, because every path is derived from that one module. No S3 integration is built yet, on purpose.

The exact remaining steps that need Bharath own GitHub, Neon, and Render accounts are in DEPLOY.md. Nothing was pushed or deployed by the Phase 1 build.

## Data model

sites (id, name, base_url, owner_note, created_at), journeys (id, site_id, name, steps_json, test_account_ref), runs (id, journey_id, site_id, started_at, finished_at, status, duration_ms, attempt_count), failures (id, run_id, step_name, screenshot_path, console_log, network_log, diagnosis, severity, created_at), reports (id, run_id, title, body, status, created_at).

Journey steps_json may be a plain list of steps, or a dict with steps and config keys (guard switches, ignored console patterns).

Secrets rule: test account passwords live only in environment variables. Journey steps can reference a value as env:NAME. Nothing secret is stored in the database, a report, or a log. The Sevayu demo needs no credentials at all: it is a public keyless demo, and the only data used is fictional.

## Guardrails

1. Demo and test accounts only, fictional data only.
2. No step type exists for paying, deleting, deploying, or editing live site data, so the agent cannot do those things. A step that asks for one is blocked and reported.
3. Trap guards stop journeys at real card payment requests, at codes sent to a real phone, and at another customer data markers.
4. On third party sites the agent stops at CAPTCHA and reports the block. It does not solve CAPTCHAs.
5. One retry per failed step, then it reports. No infinite loops.
6. Email output is a draft file only, never sent.

## Tests

```bash
.venv/bin/python -m pytest tests -q
```

20 unit tests cover the non browser logic: the rule based diagnosis (server error, frontend error, slow wake up, changed layout, blank page, unknown on empty evidence, privacy P1, blocked action, broken image P3, payment guard), report and morning summary building including the recurring section, the email draft marker, the database round trip, journey config round trip, and recurring failure detection. The browser behavior is covered by the eval suite above, not by unit tests.

## Honest limits

1. This checks critical journeys only. It is not full QA, not security testing, and not a replacement for human testing before a real launch.
2. Page layout changes will break selectors over time. The report says changed layout plainly instead of guessing.
3. Free tier hosting sleeps, so timings vary. Live Sevayu loads in this build ranged from under a second (warm) to about 17 seconds (cold).
4. The generic checker works for any URL with zero setup. Deep journeys (sign in, booking, checkout) are per site configuration and need the exact steps for that site.
5. The Mini Yuga store journeys are fixture proven only, because the live store has no public URL. See the journeys section.
6. The Sevayu dashboard booking cross check depends on the booking journey having created a booking. Without it, the dashboard journey still verifies load, sections, and appointment rows, and marks the cross check step as a finding.
7. In this sandbox, Chromium cannot load live sites through the egress proxy (tunnel error), so live runs here use the Firefox fallback. On a normal network Chromium works, and it is the engine used for the local fixture runs in this build.
8. The booking journey runs cleanly once per day per site, by design (rotating fictional patient). Same day reruns report the assistant refusal for a visit already in progress.

## Build log

Weekend demo, Dec 11, 2026: generic checker, Sevayu load and sign in screen journey, FastAPI dashboard (basic), CLI, morning summary with email draft, 12 unit tests, two live Sevayu runs in Firefox. Run 2 flagged the backend health endpoint CORS block, rechecked in version 1 (see above).

Version 1, Dec 11, 2026:

1. Journey engine v2: conditional steps, captured values, template fills, pattern assertions with polling, optional steps, no retry steps, and the three trap guards (payment, external code, privacy) plus blocked forbidden actions.
2. Sevayu journeys, all verified live in Firefox: full demo sign in (run 5, pass, 28.5 s), chat booking with token and My visits check (run 8, pass, after the slot refusal flow was handled), clinic dashboard with booking cross check (run 10, pass, 18.4 s).
3. Mini Yuga fixture journeys, all verified live against the fixture server in Chromium: home, add to bag, pay on delivery checkout, newsletter form (runs 15 to 18, all pass). Live store blocker recorded in the journeys section.
4. Complete dashboard: sites and journeys with Run now per journey, run history, failures with severity and first seen, report view with screenshot, morning summary page, email draft view, recurring failure highlighting. API smoke test: all pages return 200.
5. Eval suite: first full run scored 15 of 20 with 4 of 6 traps. Five root causes were fixed (see the eval section) and the rerun scored 20 of 20 with 6 of 6 traps, pass mark met. Results in evals/EVAL_RESULTS.md.
6. Nightly GitHub Actions workflow added, plus the local cron alternative above.
7. Unit tests: 20 passed.

Phase 1 (put it online), Dec 15, 2026:

1. Local git repo initialized with a clean initial commit. The .gitignore excludes the virtual environment, .env, the SQLite database, screenshots, reports, drafts, dashboard shots, eval screenshots, and caches. A secrets scan over the committed files found no API keys and no personal email, phone, or address (only the placeholder in .env.example and the deliberate test fixtures: an example.com address and the fictional Sevayu demo number).
2. Postgres port: watchdog/db.py now runs on PostgreSQL through psycopg when DATABASE_URL is set, and on SQLite otherwise. Verified against a real local PostgreSQL 16 server in the build environment: schema creation, seeding twice (insert and refresh paths), a full store round trip, and the app pages all pass on Postgres. It has not yet run against Neon specifically, because this environment cannot open direct Postgres connections to the internet. The first Render boot is the first true Neon test, and DEPLOY.md says so.
3. Deploy packaging: Dockerfile (web service only), render.yaml (free plan, /health check, secrets with sync false), a /health endpoint, and deployed mode for Run now (queued, with a UI note) so the free tier web service never launches browsers.
4. Storage config: all runtime file paths now derive from watchdog/storage.py and the STORAGE_DIR environment variable.
5. Unit tests: 26 passed (20 original plus 6 for the Postgres port and queued runs). TestClient smoke test: every page returns 200 in both local and queued modes. A local uvicorn boot with the Dockerfile style command served /health and the dashboard. Docker itself is not available in this environment, so the image was not built here; the Dockerfile follows the exact command that was boot tested.
6. Not done, by design: no GitHub push, no Render deploy, no Neon project. Those need Bharath accounts and are written up click by click in DEPLOY.md.
