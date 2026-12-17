# Website Watchdog: Deploy Steps (Phase 1)

Everything that can be done without Bharath accounts is done and verified
locally (see the Phase 1 entry in the README build log). What remains
needs his GitHub, Neon, and Render accounts. No one else should do these
steps with his credentials.

## Step 1: GitHub repo and push

1. On github.com, create a new public repository named
   website-watchdog-agent. Do not add a README or .gitignore there, the
   project already has both.
2. From this folder, connect and push:

```bash
cd ~/workspace/website-watchdog
git remote add origin https://github.com/Bharath-9550/website-watchdog-agent.git
git push -u origin main
```

3. Check the repo page: no .venv, no database file, no screenshots
   folders should be visible. The .gitignore handles that.

## Step 2: Neon Postgres

1. On neon.tech, create a free project (name it website-watchdog).
2. Open the project dashboard, choose Connection Details, and copy the
   pooled connection string. It starts with postgresql:// and includes
   sslmode=require.
3. Keep it for Step 3. Do not paste it into any file or chat.

## Step 3: Render web service

1. On render.com, choose New, then Blueprint, and connect the
   website-watchdog-agent repo. Render reads render.yaml from the repo
   root and proposes one free web service named website-watchdog.
2. When prompted for the env vars marked sync false, paste:
   DATABASE_URL: the Neon connection string from Step 2.
   GEMINI_API_KEY: optional. Leave it unset to run at zero cost with
   the rule based diagnosis fallback.
3. Create the service and watch the first deploy log. The start command
   is uvicorn on the port Render assigns, health check path is /health.

## Step 4: First boot checks

1. Open https://website-watchdog.onrender.com/health (use the real
   service URL Render shows). It must return {"status": "ok"}.
2. Open the service URL root. The dashboard must load with the three
   seeded sites and their journeys.
3. The dashboard runs in deployed mode: Run now records a queued run
   instead of launching a browser on the free tier. That is by design.
   Journeys execute from the CLI under the GitHub Actions nightly
   workflow (Step 5), which writes to the same Neon database when
   DATABASE_URL is set there too. Since the Phase 2 follow up build,
   the nightly run-due also drains those queued Run now rows and
   executes them, so a manual click is finished by the next nightly
   run instead of waiting forever.
4. Free tier note: the service sleeps when idle, so the first load can
   take about a minute. The Watchdog own cold start rule already treats
   slow first loads of watched sites the same way.

## Step 5: Nightly workflow on GitHub

1. In the GitHub repo, go to Settings, Secrets and variables, Actions,
   and add a repository secret named DATABASE_URL with the same Neon
   connection string, so nightly runs and the deployed dashboard share
   one database. Without it, workflow runs use a throwaway local
   database and their results will not appear on the live dashboard.
2. Go to the Actions tab and enable workflows if asked. The
   watchdog-nightly workflow runs at 03:30 UTC daily and can also be
   started by hand from the Actions tab.

## Known risks, stated plainly

1. First true cloud Postgres test: the Postgres code path was verified
   locally against a real PostgreSQL 16 server in the build environment
   (schema, seeding twice, full store round trip, app pages on
   Postgres). It has NOT yet run against Neon specifically, because this
   environment cannot open direct Postgres connections to the internet.
   The first Render boot is therefore the first true Neon test. If the
   dashboard fails to load, check the Render deploy log for a database
   connection error first, and confirm the DATABASE_URL value is the
   pooled Neon string with sslmode=require.
2. Free tier disk is temporary: screenshots and report files live under
   STORAGE_DIR on the service disk and can be lost on a redeploy. The
   database (sites, journeys, runs, failures, report text) is in Neon
   and is safe. The fix is built: when the four S3 variables below are
   set, evidence files are stored in an S3 compatible bucket (the
   runner uploads them, the web service serves screenshots from the
   bucket). Until the bucket exists and the variables are set, the
   temporary disk behavior above still applies.

## Step 6 (optional): Cloudflare R2 evidence bucket

Do this when you want screenshots and report files to survive
redeploys. About ten minutes, free tier, your Cloudflare account.

1. Sign in at dash.cloudflare.com (create the free account first if
   you do not have one). In the left sidebar choose R2 Object Storage.
   If Cloudflare asks you to enable R2 with a payment method on file,
   that is its standard free plan gate; the free tier includes 10 GB
   of storage and the Watchdog uses a tiny fraction.
2. Click Create bucket. Name it watchdog-evidence. Leave the location
   automatic and click Create.
3. Back on the R2 overview page, click Manage R2 API Tokens, then
   Create API Token. Choose the Object Read and Write permission,
   apply it to the watchdog-evidence bucket only, and create it.
4. The token page shows four values, once. Copy each one straight
   into the matching setting; never paste them into a file or chat:
   - Access Key ID: this is S3_ACCESS_KEY_ID.
   - Secret Access Key: this is S3_SECRET_ACCESS_KEY.
   - The endpoint shown for your account, shaped like
     https://<account-id>.r2.cloudflarestorage.com : this is
     S3_ENDPOINT_URL.
   - The bucket name, watchdog-evidence: this is S3_BUCKET.
5. Set the four values in two places:
   - Render: the website-watchdog service, Environment tab, fill the
     four S3 variables (they are declared in render.yaml as sync
     false). Save; the service redeploys.
   - GitHub: the website-watchdog-agent repo, Settings, Secrets and
     variables, Actions, add four repository secrets with the same
     names and values. The nightly worker needs them because it is
     the worker that writes the files.
6. Check: after the next nightly run, open a report with a screenshot
   on the live dashboard. The screenshot now comes from the bucket.
   Old screenshots from before the bucket existed stay on the old
   disk only and may already be gone; new ones are durable.
   To test the bucket directly, run:
   python -m watchdog.cli storage-check
   It needs the four S3 values in the environment of the machine
   running it (locally, export them in your shell; do not paste them
   into any file). It writes one small probe object
   (watchdog-probe.txt), reads it back, deletes it, and prints each
   step with the HTTP status and, on failure, the server's own error
   code and message. That error is the first thing to look at when
   uploads fail. With any value missing it prints "not configured"
   and exits cleanly.
   Every run also records its evidence outcome now: the run's
   evidence note and the report say whether evidence went to the
   bucket, how many uploads succeeded, and the last upload error
   when one failed, and the morning summary names a failure in the
   latest run. A storage failure still never fails a run.
7. Recommended: add a lifecycle rule on the bucket (bucket Settings,
   Object lifecycle rules) that deletes objects 30 days after
   creation. This bounds bucket storage at about a month of evidence.
   It is a Cloudflare side setting; the code does not manage it.

Spending safety: R2 has no spending cap of its own. Past the free
tier (10 GB storage, 1M Class A operations a month) it simply bills
the payment method on file; nothing asks first. The Watchdog
therefore carries its own stop in code: evidence uploads are counted
per calendar month, and they pause at WATCHDOG_EVIDENCE_BUDGET_BYTES
(default 4 GB a month) or WATCHDOG_EVIDENCE_BUDGET_OPS (default
100,000 PUT operations a month), far inside the free tier. While
paused, evidence stays on local disk, reports say so, and the
dashboard and morning summary show a pause notice. The counters
reset automatically each month. Raising either budget variable (in
Render and in the GitHub Actions secrets, so both the web service
and the worker agree) is the owner's explicit approval to spend
more; there is no in app control for it, by design.
3. Seeded demo data: the dashboard seeds the Sevayu and Mini Yuga
   fixture sites on first boot, same as locally. That is expected for
   this single tenant phase.
