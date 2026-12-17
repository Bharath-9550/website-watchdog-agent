"""File storage locations, plus an optional S3 compatible backend.

All runtime files (the local SQLite database, screenshots, report files,
and email drafts) live under one root directory. Locally that root is the
project folder. In a deployment, set the STORAGE_DIR environment variable
to a writable path.

Evidence files (run screenshots and report files) can also live in an
S3 compatible bucket, which matters on hosts whose local disk is
temporary (the Render free tier wipes it on redeploy). The backend is
chosen purely from the environment:

1. When S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY_ID, and
   S3_SECRET_ACCESS_KEY are all set, evidence writes go to that bucket
   and evidence reads try the bucket first. Keys are per run:
   screenshots/run-<id>-<stamp>.png and reports/report-run-<id>.md,
   the same names the local files use.
2. When any of them is missing, behavior is exactly the local disk
   behavior: files stay under STORAGE_DIR and reads come from disk.

Uploads are also budget capped (see the evidence budget section
below): R2 has no spending cap of its own, so the Watchdog counts its
monthly evidence uploads and pauses them well inside the free tier.

The intended provider is Cloudflare R2 (free tier, S3 compatible, no
egress fees); any S3 compatible endpoint works. The client is a small
hand written AWS Signature V4 signer over urllib, so no extra
dependency is added for two operations (PUT and GET).
"""
import hashlib
import hmac
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
STORAGE_DIR = Path(os.environ.get("STORAGE_DIR") or BASE_DIR)

DATA_DIR = STORAGE_DIR / "data"
SCREENSHOTS_DIR = STORAGE_DIR / "screenshots"
REPORTS_DIR = STORAGE_DIR / "reports"
DRAFTS_DIR = STORAGE_DIR / "drafts"

def ensure_dirs():
    for folder in (DATA_DIR, SCREENSHOTS_DIR, REPORTS_DIR, DRAFTS_DIR):
        folder.mkdir(parents=True, exist_ok=True)


# ---- S3 compatible evidence storage ----

def s3_config():
    """The S3 settings from the environment, or None when the object
    storage backend is not fully configured. Read at call time so
    tests and deploys can change it without a reload."""
    endpoint = os.environ.get("S3_ENDPOINT_URL", "").strip()
    bucket = os.environ.get("S3_BUCKET", "").strip()
    access_key = os.environ.get("S3_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("S3_SECRET_ACCESS_KEY", "").strip()
    if not (endpoint and bucket and access_key and secret_key):
        return None
    if "://" not in endpoint:
        # An endpoint pasted without its scheme would otherwise build
        # a nonsense URL and fail invisibly. R2 endpoints are https.
        endpoint = "https://" + endpoint
    return {
        "endpoint": endpoint.rstrip("/"),
        "bucket": bucket,
        "access_key": access_key,
        "secret_key": secret_key,
        # R2 signs with the literal region "auto"; AWS uses its region.
        "region": os.environ.get("S3_REGION", "").strip() or "auto",
    }


def s3_enabled():
    return s3_config() is not None


def _signing_key(secret, date_stamp, region):
    def sign(key, message):
        return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()

    key = sign(("AWS4" + secret).encode("utf-8"), date_stamp)
    key = sign(key, region)
    key = sign(key, "s3")
    return sign(key, "aws4_request")


def _s3_request(method, key, data=None, content_type=None):
    """One signed S3 request. Returns (status, body bytes). Network
    level failures raise, HTTP failures return their status."""
    cfg = s3_config()
    if cfg is None:
        raise RuntimeError("S3 storage is not configured")
    url = f"{cfg['endpoint']}/{cfg['bucket']}/{quote(key, safe='/')}"
    parsed = urlparse(url)
    payload = data or b""
    payload_hash = hashlib.sha256(payload).hexdigest()
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    headers = {
        "host": parsed.netloc,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type:
        headers["content-type"] = content_type
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
    canonical_request = "\n".join(
        [method, parsed.path, "", canonical_headers, signed_headers, payload_hash])
    scope = f"{date_stamp}/{cfg['region']}/s3/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope,
         hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()])
    signature = hmac.new(
        _signing_key(cfg["secret_key"], date_stamp, cfg["region"]),
        string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={cfg['access_key']}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}")
    request = urllib.request.Request(
        url, data=payload if method == "PUT" else None, method=method,
        headers=headers)
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def evidence_key(kind, name):
    """Bucket key for one evidence file. The name already carries the
    run id (run-<id>-<stamp>.png, report-run-<id>.md), so keys are
    prefixed per run by construction."""
    return f"{kind}/{name}"


# ---- Evidence upload budget (the R2 spending stop) ----
#
# Cloudflare R2 has no native spending cap: past the free tier (10 GB
# storage, 1M Class A operations a month) it simply bills. So the stop
# lives here. Successful evidence uploads are counted per calendar
# month in the store's usage counters, and once either monthly budget
# below is reached, uploads pause: files stay on local disk, exactly
# as when S3 is off, until the owner raises the budget or the month
# resets. Both defaults sit far inside the free limits, and bucket
# storage is further bounded by the 30 day lifecycle rule recommended
# in DEPLOY.md.

DEFAULT_EVIDENCE_BUDGET_BYTES = 4 * 1024 * 1024 * 1024  # 4 GB a month
DEFAULT_EVIDENCE_BUDGET_OPS = 100000  # PUT operations a month


def _budget_env(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(value, 0)


def evidence_budget_bytes():
    return _budget_env("WATCHDOG_EVIDENCE_BUDGET_BYTES",
                       DEFAULT_EVIDENCE_BUDGET_BYTES)


def evidence_budget_ops():
    return _budget_env("WATCHDOG_EVIDENCE_BUDGET_OPS",
                       DEFAULT_EVIDENCE_BUDGET_OPS)


def evidence_budget_status(store):
    """Current month's evidence usage against the budgets. The
    stopped flag is the persistent signal the dashboard shows; it is
    derived from the stored counters, so it survives restarts and is
    only ever active while S3 is configured."""
    usage = store.get_evidence_usage() if store is not None else {"puts": 0, "bytes": 0}
    budget_bytes = evidence_budget_bytes()
    budget_ops = evidence_budget_ops()
    stopped = bool(s3_enabled() and (
        usage["puts"] >= budget_ops or usage["bytes"] >= budget_bytes))
    return {
        "puts": usage["puts"],
        "bytes": usage["bytes"],
        "budget_bytes": budget_bytes,
        "budget_ops": budget_ops,
        "stopped": stopped,
    }


def evidence_upload(kind, local_path, store=None):
    """Upload one local evidence file to the bucket, with the monthly
    budget enforced and counted. Returns one of:

    "uploaded"  the file is in the bucket (and counted, when a store
                is given)
    "stopped"   the monthly evidence budget is reached; no upload was
                attempted and the file stays on local disk
    "local"     S3 is not configured; local disk behavior, unchanged
    "missing"   the local file is gone; a quiet no-op
    "failed"    the upload was attempted and failed; never fatal

    With no store, no budget is enforced and nothing is counted (the
    legacy helper path). Callers that run uploads in production pass
    their store so every upload is counted exactly once. Callers that
    need the failure reason use evidence_upload_detailed instead.
    """
    return evidence_upload_detailed(kind, local_path, store=store)["outcome"]


def _redact(text, cfg=None):
    """Make an error string safe to store and show: cap the length and
    strip anything that looks like a credential or a signature."""
    text = " ".join(str(text or "").split())[:300]
    if cfg and cfg.get("secret_key"):
        text = text.replace(cfg["secret_key"], "[redacted]")
    if cfg and cfg.get("access_key"):
        text = text.replace(cfg["access_key"], "[redacted]")
    if "Signature=" in text:
        text = text.split("Signature=")[0] + "Signature=[redacted]"
    return text


def parse_s3_error(body):
    """Short "Code: Message" text from an S3 XML error body, or an
    empty string when the body is not a parseable S3 error."""
    if not body:
        return ""
    try:
        text = body.decode("utf-8", "replace")
    except Exception:
        return ""
    import re
    code = re.search(r"<Code>([^<]+)</Code>", text)
    message = re.search(r"<Message>([^<]+)</Message>", text)
    if code and message:
        return f"{code.group(1)}: {message.group(1)}"
    if code:
        return code.group(1)
    return ""


def evidence_upload_detailed(kind, local_path, store=None):
    """evidence_upload with the failure reason attached. Returns a
    dict: outcome (the evidence_upload vocabulary), error (a short
    redacted reason when outcome is "failed", else an empty string),
    and bytes (the file size when an upload was attempted or made).
    A storage failure still never raises."""
    path = Path(local_path)
    if not s3_enabled():
        return {"outcome": "local", "error": "", "bytes": 0}
    if not path.exists():
        return {"outcome": "missing", "error": "", "bytes": 0}
    try:
        data = path.read_bytes()
    except OSError:
        return {"outcome": "missing", "error": "", "bytes": 0}
    if store is not None:
        usage = store.get_evidence_usage()
        if (usage["puts"] >= evidence_budget_ops()
                or usage["bytes"] + len(data) > evidence_budget_bytes()):
            return {"outcome": "stopped", "error": "", "bytes": len(data)}
    ok, error = put_evidence_detailed(kind, path.name, data)
    if not ok:
        return {"outcome": "failed", "error": error, "bytes": len(data)}
    if store is not None:
        store.record_evidence_upload(len(data))
    return {"outcome": "uploaded", "error": "", "bytes": len(data)}


def put_evidence_detailed(kind, name, data):
    """Store evidence bytes in the bucket, with the reason on failure.
    Returns (True, "") on success, (False, reason) otherwise. The
    reason carries the HTTP status and the server's error code and
    message when it sent one, or the network exception class. It
    never contains credentials or signed URLs."""
    cfg = s3_config()
    if cfg is None:
        return False, "S3 storage is not configured"
    content_type = "image/png" if name.endswith(".png") else "text/markdown"
    try:
        status, body = _s3_request("PUT", evidence_key(kind, name),
                                   data=data, content_type=content_type)
    except Exception as exc:
        return False, _redact(f"{type(exc).__name__}: {exc}", cfg)
    if 200 <= status < 300:
        return True, ""
    detail = parse_s3_error(body)
    reason = f"HTTP {status}" + (f" {detail}" if detail else "")
    return False, _redact(reason, cfg)


def put_evidence(kind, name, data):
    """Store evidence bytes in the bucket. Returns True on success,
    False when S3 is not configured or the write failed."""
    ok, _error = put_evidence_detailed(kind, name, data)
    return ok


def delete_evidence(key):
    """Delete one object by full bucket key. Returns (status, body),
    like _s3_request. Used by the storage-check diagnostic probe."""
    return _s3_request("DELETE", key)


PROBE_KEY = "watchdog-probe.txt"
PROBE_BODY = b"website watchdog storage check probe\n"


def storage_check():
    """One shot live test of the evidence bucket: PUT, GET, and DELETE
    a small probe object, reporting each step on its own. Returns
    (configured, steps) where steps is a list of dicts with name, ok,
    and detail (HTTP status plus the server error code and message
    when there is one). configured is False when any of the four S3
    variables is missing, and no request is attempted then. Never
    raises."""
    cfg = s3_config()
    if cfg is None:
        return False, []
    steps = []

    def run_step(name, method, data=None):
        try:
            status, body = _s3_request(method, PROBE_KEY, data=data,
                                       content_type="text/plain")
        except Exception as exc:
            steps.append({"name": name, "ok": False,
                          "detail": _redact(
                              f"{type(exc).__name__}: {exc}", cfg)})
            return None, b""
        detail = f"HTTP {status}"
        error = parse_s3_error(body)
        if error and status >= 300:
            detail += f" {error}"
        steps.append({"name": name, "ok": 200 <= status < 300,
                      "detail": _redact(detail, cfg)})
        return status, body

    run_step("PUT", "PUT", data=PROBE_BODY)
    status, body = run_step("GET", "GET")
    if status == 200 and body != PROBE_BODY:
        steps[-1] = {"name": "GET", "ok": False,
                     "detail": "HTTP 200 but the probe body did not match"}
    run_step("DELETE", "DELETE")
    return True, steps


def save_evidence_file(kind, local_path):
    """Upload one local evidence file to the bucket under its file
    name. A no-op returning False when S3 is off or the file is gone,
    so a storage problem can never fail a run. Thin wrapper over
    evidence_upload without a store, so nothing is budget counted;
    production callers pass a store to evidence_upload instead."""
    return evidence_upload(kind, local_path) == "uploaded"


def get_evidence(kind, name):
    """Evidence bytes for one file, or None. With S3 configured the
    bucket is tried first (the worker that wrote the file usually ran
    on a different machine than the web service); a bucket miss or
    error falls back to the local file, and without S3 only the local
    file is read, exactly as before."""
    if s3_enabled():
        try:
            status, body = _s3_request("GET", evidence_key(kind, name))
            if status == 200:
                return body
        except Exception:
            pass
    folder = {"screenshots": SCREENSHOTS_DIR, "reports": REPORTS_DIR}.get(kind)
    if folder is not None:
        path = folder / name
        if path.exists():
            try:
                return path.read_bytes()
            except OSError:
                return None
    return None
