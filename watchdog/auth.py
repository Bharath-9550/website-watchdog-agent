"""Accounts: passwords, sessions, one time tokens, owner bootstrap.

The pattern is the one already proven in the Mini Yuga store and the
Sevayu email door:

1. Passwords are salted and hashed with PBKDF2 HMAC SHA 256 from the
   standard library, 260,000 rounds, per password random salt. The
   plaintext is never stored.
2. Sessions are random tokens. Only the SHA 256 hash of a token is
   stored, with an expiry. The raw token lives only in the cookie.
3. Email verification and password reset links use the same hashed,
   single use, expiring token pattern (purpose separated, 24 hours
   for verification, 2 hours for reset).
4. In draft email mode (no RESEND_API_KEY), the links are recorded in
   the outbox table, so the full flow can be tested end to end without
   a mail provider.
"""
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import notify

PBKDF2_ROUNDS = 260_000
SESSION_DAYS = 30
VERIFY_HOURS = 24
RESET_HOURS = 2
OWNER_EMAIL_DEFAULT = "owner@local"


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ROUNDS)
    import base64
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ROUNDS, base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode())


def verify_password(password, stored):
    try:
        import base64
        _algo, rounds, salt_b64, digest_b64 = stored.split("$")
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"),
            base64.b64decode(salt_b64), int(rounds))
        return hmac.compare_digest(
            base64.b64encode(digest).decode(), digest_b64)
    except Exception:
        return False


def new_token():
    return secrets.token_urlsafe(32)


def hash_token(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _expiry(hours=None, days=None):
    delta = timedelta(hours=hours or 0, days=days or 0)
    return (datetime.now(timezone.utc) + delta).isoformat(timespec="seconds")


def _parse_ts(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def create_session(store, user_id):
    """Create a session and return the raw token for the cookie."""
    raw = new_token()
    store.create_session(user_id, hash_token(raw), _expiry(days=SESSION_DAYS))
    return raw


def user_for_session(store, raw_token):
    """Resolve a cookie token to its user, or None. Expired sessions
    are deleted on sight."""
    if not raw_token:
        return None
    session = store.get_session(hash_token(raw_token))
    if not session:
        return None
    expires = _parse_ts(session["expires_at"])
    if expires is None or expires < datetime.now(timezone.utc):
        store.delete_session(session["token_hash"])
        return None
    return store.get_user(session["user_id"])


def issue_link_token(store, user, purpose, base_url=""):
    """Create a verification or reset token, record the email in the
    outbox (sent through Resend when configured, draft otherwise),
    and return (raw_token, link)."""
    raw = new_token()
    hours = VERIFY_HOURS if purpose == "verify" else RESET_HOURS
    store.create_auth_token(user["id"], purpose, hash_token(raw), _expiry(hours=hours))
    path = "verify" if purpose == "verify" else "reset"
    link = f"{base_url}/{path}/{raw}"
    if purpose == "verify":
        subject = "Verify your Website Watchdog account"
        body = ("Welcome to Website Watchdog.\n\n"
                f"Confirm this email address by opening this link:\n{link}\n\n"
                f"The link expires in {VERIFY_HOURS} hours and works once.\n")
    else:
        subject = "Reset your Website Watchdog password"
        body = ("A password reset was requested for your Website Watchdog account.\n\n"
                f"Set a new password here:\n{link}\n\n"
                f"The link expires in {RESET_HOURS} hours and works once. "
                "If you did not ask for this, ignore this email.\n")
    notify.send_email(store, user, subject, body, kind=purpose, base_url=base_url)
    return raw, link


def valid_link_token(store, raw, purpose):
    """Return the token row when a link token is unused and unexpired."""
    if not raw:
        return None
    row = store.get_auth_token(hash_token(raw), purpose)
    if not row or row.get("used_at"):
        return None
    expires = _parse_ts(row["expires_at"])
    if expires is None or expires < datetime.now(timezone.utc):
        return None
    return row


def ensure_owner(store):
    """Bootstrap the owner account on first boot when no users exist.

    The Phase 1 live data (the seeded Sevayu and Mini Yuga sites and
    their runs) is unowned; this claims it for the owner. The password
    comes from WATCHDOG_OWNER_PASSWORD when set, otherwise a random
    one is generated and written to a file next to the database with
    owner only permissions. It is never printed to logs and never
    committed: the file lives in runtime storage, outside the repo.
    Returns the owner user row.
    """
    if store.count_users() > 0:
        owner = store.get_user_by_email(
            os.environ.get("WATCHDOG_OWNER_EMAIL", OWNER_EMAIL_DEFAULT))
        if owner:
            store.assign_unowned(owner["id"])
            return owner
        return store.list_users()[0]
    email = os.environ.get("WATCHDOG_OWNER_EMAIL", OWNER_EMAIL_DEFAULT).strip().lower()
    password = os.environ.get("WATCHDOG_OWNER_PASSWORD", "")
    generated = not password
    if generated:
        password = secrets.token_urlsafe(18)
    user_id = store.create_user(email, hash_password(password), verified=1)
    if generated:
        if store.db_path:
            cred_file = Path(store.db_path).parent / "owner-credentials.txt"
        else:
            from .storage import STORAGE_DIR
            cred_file = STORAGE_DIR / "owner-credentials.txt"
        cred_file.parent.mkdir(parents=True, exist_ok=True)
        cred_file.write_text(
            "Website Watchdog owner account\n"
            f"Email: {email}\nPassword: {password}\n"
            "Generated at first boot because WATCHDOG_OWNER_PASSWORD was not set.\n"
            "Sign in and change it, or set the environment variable and restart "
            "on a fresh database.\n", encoding="utf-8")
        try:
            os.chmod(cred_file, 0o600)
        except OSError:
            pass
        print(f"[auth] owner account created for {email}; "
              f"generated password written to {cred_file}")
    else:
        print(f"[auth] owner account created for {email} from environment password")
    store.assign_unowned(user_id)
    return store.get_user(user_id)
