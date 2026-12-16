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


def put_evidence(kind, name, data):
    """Store evidence bytes in the bucket. Returns True on success,
    False when S3 is not configured or the write failed."""
    if not s3_enabled():
        return False
    content_type = "image/png" if name.endswith(".png") else "text/markdown"
    try:
        status, _body = _s3_request("PUT", evidence_key(kind, name),
                                    data=data, content_type=content_type)
    except Exception:
        return False
    return 200 <= status < 300


def save_evidence_file(kind, local_path):
    """Upload one local evidence file to the bucket under its file
    name. A no-op returning False when S3 is off or the file is gone,
    so a storage problem can never fail a run."""
    path = Path(local_path)
    if not s3_enabled() or not path.exists():
        return False
    try:
        data = path.read_bytes()
    except OSError:
        return False
    return put_evidence(kind, path.name, data)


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
