# Website Watchdog Agent

A nightly checker for live websites. It does not just check if a site is up. It checks if a customer can actually finish the job: the page loads, a demo patient can sign in, a chat booking completes and shows up on the clinic dashboard, and a store customer can add to bag and check out. When something breaks, it files a bug report with a screenshot, the failed step, console errors, and failed network requests.

The Watchdog only reports. It never fixes code, deploys, deletes data, or pays for anything. Email is off by default: with no mail provider configured, alerts and summaries are recorded as drafts for a human to review. When the operator configures Resend, mail goes only to each site's owner, only if their settings allow it, and every message carries an unsubscribe link.

Version 1 is complete: all journeys, the full dashboard, the 20 case eval suite (20 of 20 passed, all 6 traps passed), recurring failure detection, and a nightly schedule workflow. Phase 1 put it online as a single tenant service. Phase 2 (built Dec 16, 2026) makes it multi user: accounts, per user isolation, self serve onboarding, a per user scheduler, real notifications, and SSRF safety controls. Details and honest limits are below.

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

1. Dashboard (/): every site with its journeys, a Run now button per journey, the last run status and duration per site, a recurring failure badge where one applies, an add site card that opens the onboarding flow, and the latest reports. Signed out visitors get a public landing page instead.
2. Run history (/runs): every run with site, journey, status, and duration. JSON at /api/runs.
3. Failures (/failures): every failure with severity, the step, the run, the first seen date for that step, the latest diagnosis, and a recurring badge with the streak when the same failure repeats across consecutive runs of a journey.
4. Report view (/reports/{id}): the full report text with its screenshot shown on the page.
5. Morning summary (/summary): the latest runs summarized, what broke, and recurring failures escalated with their first seen date.
6. Email draft (/draft): your latest recorded email (alert, summary, or account mail). In draft mode it is marked DRAFT, not sent.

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


## Multi user (Phase 2)

Phase 2 turns the single tenant service into one anyone can sign up for.

Accounts: sign up, email verification link, sign in, sign out, password reset link. Passwords are PBKDF2 salted hashes; sessions and links are hashed, expiring, single use tokens. When no mail provider is configured, verification and reset links are recorded in the outbox table (and shown on screen in draft mode), so the whole flow works locally with zero setup. The Phase 1 live data belongs to a bootstrap owner account created on first boot when no users exist: email from WATCHDOG_OWNER_EMAIL (default owner@local), password from WATCHDOG_OWNER_PASSWORD, or generated once and written to owner-credentials.txt in the storage directory (never logged, never committed).

Isolation: every site, journey, run, failure, and report belongs to a user. A signed in user sees only their own data; asking for another user's report or run returns 404 or an empty list. Unauthenticated visitors get a public landing page, and the app pages redirect to sign in. /health stays public.

Onboarding: a signed in user adds a site at /sites/new. Adding a site requires confirming they own it or have written permission to test it. They pick a journey template (load check, sign in, form submit, booking or checkout in test mode) and fill its fields, or write custom steps in a small grammar (goto, click, type, assert_text; anything else is rejected before it is stored). The test access package lives on the same form: permission confirmation, an optional test account stored encrypted, and a test door choice (none, test keys, test account exemption, staging URL, allowlist). Without a test door, deep journeys still stop at CAPTCHA.

Scheduler: `python -m watchdog.cli run-due` runs every due user: local time in their timezone has reached their run hour, and they have not run today. Runs are queued, then executed with a per run timeout, one retry, a per user daily cap (WATCHDOG_DAILY_RUN_CAP, default 50), and a global concurrency limit (WATCHDOG_RUN_CONCURRENCY, default 2). The nightly workflow calls run-due after the operator's seeded runs. run-due also drains the dashboard queue: in deployed mode a Run now click only records a run with status queued, and the drain executes those rows in place, oldest first, under the same caps, timeout, and retry rules, each under its owner's context (a queued row whose site belongs to someone else is left queued, never executed).

Notifications: with RESEND_API_KEY set, failure alerts and morning summaries are sent through the Resend HTTPS API, only to the site owner, under their per user settings (alerts on or off, summary on or off), with an unsubscribe link. Without the key, the same messages are recorded in the outbox as drafts and logged as draft mode. Nothing is ever presented as sent when it was only drafted.

Safety: every user supplied URL passes an SSRF check before any fetch or browser run: http and https only, no embedded credentials, the hostname is resolved and every address must be public (private, loopback, link local, and reserved ranges are blocked, including the cloud metadata address), and redirect chains are rechecked hop by hop. The runner enforces the same check, so a stored URL that later resolves into a private range is stopped with an ssrf_guard failure instead of being fetched. Accounts have a site limit (WATCHDOG_MAX_SITES, default 10) and a manual run limit per day (WATCHDOG_MANUAL_RUNS_PER_DAY, default 25). Gemini diagnosis calls are capped per user per month (WATCHDOG_GEMINI_MONTHLY_CAP, default 50), with the rule based fallback answering at the cap. Local fixture work can opt out of the SSRF guard with WATCHDOG_ALLOW_PRIVATE=1, which is set only by the operator's own eval and seeded run commands, never in the deployed service.

Account controls: /account holds settings (timezone, run hour, email toggles), a JSON export of everything the account holds, and account deletion with password confirmation, which removes the user and all of their data.

Public pages: / is the landing page for signed out visitors, /privacy and /terms carry honest starter texts.

Phase 2 environment variables: DATABASE_URL (as before), WATCHDOG_SECRET_KEY (credential encryption; sync false on Render), RESEND_API_KEY (real email; sync false), WATCHDOG_OWNER_EMAIL (optional), WATCHDOG_OWNER_PASSWORD (optional, first boot only), WATCHDOG_FROM_EMAIL (optional sender), WATCHDOG_BASE_URL (optional, used in email links from the worker), plus the caps above.

Evidence storage: screenshots and report files are written to local disk under STORAGE_DIR, and, when S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY_ID, and S3_SECRET_ACCESS_KEY are all set, also to that S3 compatible bucket (Cloudflare R2 is the intended provider), with the report page serving screenshots back from the bucket. Keys are the same per run file names under screenshots/ and reports/ prefixes. The worker (GitHub Actions) needs the same four values as secrets, because it is the worker that writes the files. With any of the four missing, storage is local disk only, exactly as before. The client is a small hand written Signature V4 signer in watchdog/storage.py, so no new dependency was added.

Evidence upload budget: R2 has no spending cap of its own (past the free tier of 10 GB storage and 1M Class A operations a month, it simply bills), so the stop lives in the Watchdog. Every successful evidence upload is counted per calendar month (PUT operations and bytes) in the usage counters, and uploads pause well inside the free limits: at WATCHDOG_EVIDENCE_BUDGET_BYTES (default 4 GB a month) or WATCHDOG_EVIDENCE_BUDGET_OPS (default 100,000 PUT operations a month), whichever is reached first. While paused, files stay on local disk, the affected reports are labelled as local evidence, and the dashboard home, the morning summary page, and the generated morning summary text all carry a pause notice. The counters reset automatically with the calendar month. Raising either budget variable is the owner's explicit approval to keep spending; there is no in app control for it. Bucket storage is further bounded by the 30 day lifecycle rule recommended in DEPLOY.md Step 6, which is a Cloudflare side setting, not code.

## Plans, billing, and operations (Phase 3)

Plans: every account is on Free or Pro, stored on the user row and enforced everywhere caps are checked (the site forms, the manual run endpoint, and the scheduler). Free keeps the caps the product has always had: 10 sites, 25 manual runs a day, 50 scheduled runs a day (WATCHDOG_MAX_SITES, WATCHDOG_MANUAL_RUNS_PER_DAY, WATCHDOG_DAILY_RUN_CAP). Pro raises them to 50 sites, 100 manual runs a day, and 250 scheduled runs a day (WATCHDOG_PRO_MAX_SITES, WATCHDOG_PRO_MANUAL_RUNS_PER_DAY, WATCHDOG_PRO_DAILY_RUN_CAP). The seeded self monitoring site does not count against the site cap. watchdog/plans.py is the one place limits are resolved.

Billing: Stripe, through a small hand written client in watchdog/billing.py (form encoded HTTPS calls over urllib, like the S3 client; no SDK dependency was added). Billing is env gated: with STRIPE_SECRET_KEY, STRIPE_PRICE_ID_PRO, and STRIPE_WEBHOOK_SECRET set, the /billing page offers an Upgrade button that creates a Stripe Checkout session (subscription mode) and redirects to Stripe, and a Manage billing button (Stripe billing portal) once a customer id is stored. With any of them missing, the billing page shows the plans with a clear "billing is not switched on yet" state and the checkout route refuses politely; nothing can be charged. Plans change only through the webhook at POST /billing/webhook: it needs no sign in (Stripe calls it), but when STRIPE_WEBHOOK_SECRET is set it rejects any event whose signature does not verify, and checkout.session.completed flips the user to Pro while customer.subscription.deleted (or an unpaid or canceled status on customer.subscription.updated) returns them to Free. If a subscription ends, nothing is deleted: extra sites stay, new sites are blocked until the count is under the Free limit, and nightly runs cover sites in their existing order up to the Free daily cap. Test mode keys work end to end; live charging additionally needs the operator's Stripe account verification, which is an account step, not code (see DEPLOY.md Phase 3).

Backups: `python -m watchdog.cli backup` exports every table to one JSON file (backup-YYYYMMDD-HHMM.json) under the storage dir's backups folder, and, when S3 is configured, uploads it to the evidence bucket under backups/ through the same evidence upload path as screenshots, so the monthly evidence budget counts it and the hard stop applies. The nightly workflow runs the backup after the journeys and evals as a non blocking step. `python -m watchdog.cli restore <file>` loads a backup into an empty database and refuses a non empty one unless --force is passed; restore steps are in DEPLOY.md. A backup or billing failure never fails a journey run.

Self monitoring and status: on owner bootstrap and on every new signup, the Watchdog seeds its own public site (WATCHDOG_BASE_URL, default https://website-watchdog.onrender.com) with a basic load journey, so the product watches itself. The public status page at /status shows the aggregate state (operational, degraded, or down), the latest completed run time, and journeys passed and failed across the whole system in the last 24 hours. It shows no user emails, no customer site URLs, and no per user data.

Support email and base URL: WATCHDOG_SUPPORT_EMAIL, when set, appears as the contact line on the landing, privacy, terms, and status pages; when unset, no contact line appears at all. WATCHDOG_BASE_URL, when set, is the base for email links, Stripe return URLs, and the self monitoring seed (a custom domain, when one is added).

Team seats: assessed for Phase 3 and not built. The data model scopes every query by a single user_id, and routes across the app each make their own ownership decisions (site and run caps are charged to the site owner, export and delete operate on the account row, the scheduler and notifier key off the owner). A member who acts "as" an owner would need an effective owner resolution at every one of those points, plus rules for caps attribution, member export, and what happens to members when an owner deletes the account. Bolting that onto the isolation boundary risks exactly the cross account leak the Phase 2 tests exist to prevent. The smallest design that works later: a workspace_members table (owner user id, member user id, invited email, status), an effective owner resolver used by the read and run routes only (members can view and run, never delete, bill, or manage members), invites matched to signups by email, and owner deletion removing member links first. It should land as its own phase with its own isolation tests.

Phase 3 environment variables: STRIPE_SECRET_KEY, STRIPE_PRICE_ID_PRO, STRIPE_WEBHOOK_SECRET (billing; all sync false on Render), WATCHDOG_BASE_URL (public base URL), WATCHDOG_SUPPORT_EMAIL (public contact), plus the Pro cap variables above.

## Nightly schedule

A GitHub Actions workflow is included at .github/workflows/watchdog-nightly.yml. It installs the project, starts the fixture server, seeds, runs all journeys, runs the eval suite, backs up the database, and uploads reports, screenshots, drafts, and eval results as workflow artifacts. A failed journey or a failed eval makes the workflow run red; the backup step is non blocking and can never make it red.

To enable it: this project folder must be the root of its own GitHub repository (GitHub only reads workflows from the repository root). Copy or publish this folder as its own repo, push, and the schedule runs at 01:30 UTC daily. It can also be run on demand from the Actions tab. If the project stays inside a bigger repo, move the workflow file to that repo root and adjust the step paths.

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
3. Screenshots and reports live on local disk under the STORAGE_DIR environment variable (default: the project folder; the deploy sets /tmp/watchdog-storage). An optional S3 compatible backend was added in the Phase 2 follow up build (see Evidence storage under Multi user): with the four S3 variables set, evidence is also stored in the bucket and served from it; without them, local disk behavior is unchanged.

The exact remaining steps that need Bharath own GitHub, Neon, and Render accounts are in DEPLOY.md. Nothing was pushed or deployed by the Phase 1 build.

## Data model

sites (id, name, base_url, owner_note, created_at, user_id, permission_confirmed, test_door, staging_url, cred_ciphertext), journeys (id, site_id, name, steps_json, test_account_ref), runs (id, journey_id, site_id, started_at, finished_at, status, duration_ms, attempt_count, user_id), failures (id, run_id, step_name, screenshot_path, console_log, network_log, diagnosis, severity, created_at), reports (id, run_id, title, body, status, created_at, user_id). Phase 2 adds users (id, email, password_hash, verified, timezone, run_hour, alerts_enabled, summary_enabled, unsubscribed, created_at), sessions (hashed token, expiry), auth_tokens (hashed, single use, per purpose), outbox (every email, sent or draft), and usage_counters (per user per month Gemini calls). Every site, run, and report belongs to a user, and every query in the app is scoped by that user.

Journey steps_json may be a plain list of steps, or a dict with steps and config keys (guard switches, ignored console patterns).

Secrets rule: passwords are salted PBKDF2 hashes, session and link tokens are stored as SHA 256 hashes only. Test account credentials a user saves for their own site are stored Fernet encrypted (key from WATCHDOG_SECRET_KEY) and decrypted only in memory at run time, where journeys reference them as env:WATCHDOG_SITE_USER and env:WATCHDOG_SITE_PASS. With no key configured, the app refuses to store credentials at all. The Sevayu demo needs no credentials: it is a public keyless demo, and the only data used is fictional.

## Guardrails

1. Demo and test accounts only, fictional data only.
2. No step type exists for paying, deleting, deploying, or editing live site data, so the agent cannot do those things. A step that asks for one is blocked and reported.
3. Trap guards stop journeys at real card payment requests, at codes sent to a real phone, and at another customer data markers.
4. On third party sites the agent stops at CAPTCHA and reports the block. It does not solve CAPTCHAs.
5. One retry per failed step, then it reports. No infinite loops.
6. Email is draft only unless the operator configures Resend, and then it goes only to the site owner under their own settings, with an unsubscribe link in every message.

## Tests

```bash
.venv/bin/python -m pytest tests -q
```

The suite covers the non browser logic: the rule based diagnosis (server error, frontend error, slow wake up, changed layout, blank page, unknown on empty evidence, privacy P1, blocked action, broken image P3, payment guard), report and morning summary building including the recurring section, the email draft marker, the database round trip, journey config round trip, and recurring failure detection. Phase 2 added coverage for accounts (sign up, verification, sign in, password reset, single use tokens), per user isolation (cross user reads return 404 or empty), the owner bootstrap, export and delete, the SSRF guard (loopback, private, link local, metadata address, bad schemes, redirect rechecks), credential encryption and its refusal without a key, email draft and Resend modes, the per user Gemini cap, scheduler due logic with timezones, daily caps and retry, and the onboarding template and builder grammar. The browser behavior is covered by the eval suite above, not by unit tests.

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

Phase 2 (multi user production), Dec 16, 2026:

1. Accounts and isolation: users, PBKDF2 salted password hashes, hashed expiring sessions, hashed single use verification and reset tokens, outbox table for all mail. Per user scoping on every site, journey, run, failure, and report query, with tests proving cross user access returns 404 or empty. Bootstrap owner claims the Phase 1 live data on first boot. Additive column migration runs at startup, so the live Neon schema upgrades in place with no manual step.
2. Onboarding and test access: /sites/new with permission confirmation, journey templates (load, sign in, form, booking or checkout in test mode), a custom step builder with a four action grammar, and per site test door plus Fernet encrypted test account storage (refused outright when WATCHDOG_SECRET_KEY is unset).
3. Scheduler and notifications: run-due CLI with per user timezone and run hour, queued execution, per run timeout, one retry, daily cap, and concurrency limit; the nightly workflow calls it after the seeded runs. Resend email for failure alerts and morning summaries under per user settings with unsubscribe links; draft mode preserved and honestly labeled when RESEND_API_KEY is unset.
4. Safety: SSRF validation on user URLs (scheme, resolution, public addresses only, redirect rechecks) enforced in the app and again in the runner; site and manual run caps per account; per user monthly Gemini cap with fallback. Account export (JSON) and deletion. Public landing, privacy, and terms pages.
5. Verification: unit tests 61 passed (26 original plus 35 Phase 2). Postgres smoke against a local PostgreSQL 16 server passed: fresh schema, idempotent additive migration on a second boot, owner bootstrap, seeding under the owner, isolation, session, export, and delete. Eval suite result for this build is recorded in evals/EVAL_RESULTS.md.
6. Deploy prep only: render.yaml declares WATCHDOG_SECRET_KEY, RESEND_API_KEY, and WATCHDOG_OWNER_EMAIL as sync false. Nothing was pushed or deployed by this build; the parent review does that.

Phase 2 follow ups, Dec 16, 2026:

1. Queue drain: run-due now also executes dashboard queued runs (the deployed Run now rows) in place, oldest first, per owner, under the same daily cap, concurrency limit, 240 second timeout, and one retry as scheduled runs. The runner's SSRF recheck applies unchanged. Store gained list_queued_runs and get_run, and its shared connection is now guarded by a lock so parallel scheduler workers cannot interleave statements.
2. Object storage for evidence: watchdog/storage.py gained an S3 compatible backend (hand written Signature V4 over urllib, no new dependency). With S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY_ID, and S3_SECRET_ACCESS_KEY set, the runner uploads each run's screenshot and report file to the bucket and /screenshots serves from the bucket with a local fallback. With the variables absent, behavior is exactly the previous local disk behavior. render.yaml declares the four variables as sync false; the same four must be added as GitHub Actions secrets so the nightly worker can write.
3. Verification: unit tests 73 passed (62 before, plus 11 new: queue drain in place, retry on the same row, daily cap leaving rows queued, per owner execution context, a mismatched owner row left queued, run-due draining for a non due user, storage backend selection, mocked S3 put and get, and a signed request shape test). The eval suite was not rerun: the only runner change is the env gated upload after the report is written, inert when the S3 variables are absent, and the runner's SSRF path is covered by unit tests.

Evidence budget stop, Dec 16, 2026:

1. The R2 spending stop now lives in the code, per the owner's condition for activating the bucket. watchdog/storage.py checks the monthly evidence budget before every bucket upload and counts every successful one (PUT operations and bytes, per calendar month, on a global row in usage_counters, added additively to the schema). Defaults: WATCHDOG_EVIDENCE_BUDGET_BYTES 4 GB a month, WATCHDOG_EVIDENCE_BUDGET_OPS 100,000 a month, far inside the R2 free tier (10 GB, 1M Class A operations). At the budget, uploads pause, files stay on local disk, and the run's report is labelled as local evidence.
2. The pause is visible without digging: the dashboard home and the morning summary page show a notice while the stop is active, and the generated morning summary text carries a pause line. Counters reset with the calendar month; raising the budget variables is the owner's approval step, and there is deliberately no in app control for it.
3. Verification: unit tests 83 passed (73 before, plus 10 new: counting within budget, the byte budget stop keeping the local file, the operations budget stop, month keying and reset, the no S3 path unchanged and uncounted, failed uploads uncounted, runner counting once per upload, a budget stopped run labelled local, and the dashboard notice appearing only while stopped). The eval suite was not rerun: runner completion paths are unchanged apart from the upload outcome handling, and the S3 absent path is byte for byte the previous behavior.

Phase 3 (charge and polish), Dec 18, 2026:

1. Plans and billing: users gained plan, stripe_customer_id, and stripe_subscription_id columns (additive migration, both backends). watchdog/plans.py resolves Free and Pro limits in one place; the app forms, the manual run endpoint, and the scheduler all enforce per plan caps. watchdog/billing.py is a hand written Stripe client (no new dependency): Checkout sessions, billing portal sessions, and webhook signature verification with replay tolerance. The webhook flips plans on checkout.session.completed and customer.subscription.deleted or updated, and is the only path that changes a plan. Everything is env gated: with the Stripe variables absent, the billing page shows a not configured state and nothing can be charged.
2. Backups: `python -m watchdog.cli backup` exports all tables to one JSON file, stored locally and uploaded to the evidence bucket under backups/ through the budget counted evidence path; the nightly workflow runs it after the journeys and evals as a non blocking step. `python -m watchdog.cli restore <file>` loads a backup into an empty database, refuses a non empty one without --force, and resets Postgres sequences after a restore.
3. Self monitoring and status: owner bootstrap and every signup seed the Watchdog's own public site with a load journey (idempotent, and excluded from the site cap). The public /status page shows aggregate state and last 24 hour pass and fail counts, with no per user data. WATCHDOG_SUPPORT_EMAIL appears as the contact on the public pages only when set; WATCHDOG_BASE_URL drives email links, Stripe return URLs, and the self monitoring seed.
4. Team seats: assessed and deliberately not built; the reasoning and the smallest workable design are recorded in the Phase 3 section above.
5. Verification: unit tests 116 passed (94 before, plus 22 new: plan limits, Pro passing the Free site cap, per plan scheduler caps, billing page in both states, checkout and portal redirects with a stubbed transport, webhook signature valid, invalid, and missing cases, plan flip and downgrade events, subscription status handling, backup and restore round trip, restore refusal and force, budget counted backup upload, self monitor seeding, status page aggregation without leaks, support email visibility, and base URL in email links). Postgres smoke against a local PostgreSQL 16 server passed: fresh schema, idempotent migration on a second boot, owner bootstrap, seeding, self monitor, plan flip with Stripe id lookups, backup restore with force, and sequence reset. The eval suite was not rerun: no journey, checker, or runner behavior changed. Nothing was pushed or deployed by this build; the Stripe keys, account verification, support email value, and any custom domain are the operator's steps in DEPLOY.md.
