"""Stripe billing for the Pro plan (Phase 3), test mode ready.

The pattern matches the rest of the product: the integration is
chosen purely from the environment and degrades gracefully when it
is absent.

1. STRIPE_SECRET_KEY, STRIPE_PRICE_ID_PRO, STRIPE_WEBHOOK_SECRET,
   and WATCHDOG_BASE_URL set: checkout, the billing portal, and the
   webhook are live (in whatever mode the key belongs to; a test
   mode key charges nothing real).
2. Any of them missing: billing is not switched on. The billing
   page shows the plans and a clear not configured state, and the
   checkout and webhook routes refuse politely instead of erroring.

The client is hand written over urllib, like the S3 client in
storage.py: Stripe's API is form encoded POSTs plus one HMAC check,
so no SDK dependency is added. The secret key is only ever sent to
api.stripe.com in the Authorization header. It is never logged,
stored in the database, or included in an error message.

Plans change only through the webhook. checkout.session.completed
flips the user to Pro and stores the Stripe customer and
subscription ids; customer.subscription.deleted flips them back to
Free; customer.subscription.updated follows the subscription
status. The webhook route is reachable without sign in (Stripe
calls it), but it acts only on events whose signature verifies
against STRIPE_WEBHOOK_SECRET. When no webhook secret is set, the
endpoint accepts events unverified, which is only safe for local
development; DEPLOY.md says to always set it in production.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://api.stripe.com/v1"
SIGNATURE_TOLERANCE_SECONDS = 300

DEFAULT_BASE_URL = "https://website-watchdog.onrender.com"


class BillingError(Exception):
    """A Stripe call failed. The message is safe to show: it carries
    Stripe's own error text, never the secret key."""


def base_url():
    """The public base URL of this deployment: WATCHDOG_BASE_URL
    when set (custom domain), else the Render default."""
    return (os.environ.get("WATCHDOG_BASE_URL", "").strip().rstrip("/")
            or DEFAULT_BASE_URL)


def support_email():
    """The public support address, or an empty string when the
    operator has not set one. Pages show no contact line at all
    rather than a made up address."""
    return os.environ.get("WATCHDOG_SUPPORT_EMAIL", "").strip()


def stripe_config():
    """The Stripe settings from the environment, or None when
    billing is not switched on. Read at call time so tests and
    deploys can change it without a reload."""
    secret_key = os.environ.get("STRIPE_SECRET_KEY", "").strip()
    price_id = os.environ.get("STRIPE_PRICE_ID_PRO", "").strip()
    if not (secret_key and price_id):
        return None
    return {
        "secret_key": secret_key,
        "price_id": price_id,
        "webhook_secret": os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip(),
    }


def billing_configured():
    return stripe_config() is not None


def webhook_secret():
    return os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()


def _flatten(params, prefix=None):
    """Flatten nested params into Stripe's form encoding shape:
    line_items[0][price]=..., metadata[watchdog_user_id]=..."""
    pairs = []
    for key, value in params.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            pairs.extend(_flatten(value, name))
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                item_name = f"{name}[{index}]"
                if isinstance(item, dict):
                    pairs.extend(_flatten(item, item_name))
                else:
                    pairs.append((item_name, item))
        elif value is not None:
            pairs.append((name, value))
    return pairs


def _api_request(method, path, params=None):
    """One call to the Stripe API. Separate function so tests can
    stub the transport; no test ever reaches Stripe. Returns the
    parsed JSON body. Raises BillingError on HTTP errors."""
    cfg = stripe_config()
    if cfg is None:
        raise BillingError("billing is not configured")
    body = None
    headers = {"Authorization": f"Bearer {cfg['secret_key']}"}
    if params:
        body = urllib.parse.urlencode(_flatten(params)).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(
        API_BASE + path, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            parsed = json.loads(exc.read().decode("utf-8") or "{}")
            detail = (parsed.get("error") or {}).get("message", "")
        except Exception:
            detail = ""
        raise BillingError(
            f"Stripe returned HTTP {exc.code}" + (f": {detail}" if detail else ""))
    except Exception as exc:
        raise BillingError(f"Stripe request failed: {type(exc).__name__}")


def create_checkout_session(user, success_url, cancel_url):
    """Create a subscription Checkout session for the Pro price.
    Returns the session dict (id and url are what the app uses)."""
    cfg = stripe_config()
    params = {
        "mode": "subscription",
        "line_items": [{"price": cfg["price_id"], "quantity": 1}],
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": str(user["id"]),
        "metadata": {"watchdog_user_id": str(user["id"])},
        # The subscription inherits the reference, so subscription
        # events can find the user even before the customer id is
        # stored from the checkout event.
        "subscription_data": {"metadata": {"watchdog_user_id": str(user["id"])}},
    }
    if user.get("stripe_customer_id"):
        params["customer"] = user["stripe_customer_id"]
    else:
        params["customer_email"] = user["email"]
    return _api_request("POST", "/checkout/sessions", params)


def create_portal_session(customer_id, return_url):
    """Create a Stripe billing portal session so a Pro user can
    manage or cancel their subscription on Stripe's pages."""
    return _api_request("POST", "/billing_portal/sessions", {
        "customer": customer_id,
        "return_url": return_url,
    })


def verify_signature(payload, signature_header, secret, now=None):
    """Verify a Stripe webhook signature header against the raw
    payload bytes. The header looks like t=<unix>,v1=<hex>[,v1=...].
    The signed content is "<t>.<payload>" under HMAC SHA 256 with
    the webhook secret. A timestamp older than the tolerance is
    rejected, which blunts replay of captured events."""
    if not payload or not signature_header or not secret:
        return False
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    timestamp = None
    signatures = []
    for part in str(signature_header).split(","):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key.strip() == "t":
            timestamp = value.strip()
        elif key.strip() == "v1":
            signatures.append(value.strip())
    if not timestamp or not signatures:
        return False
    try:
        stamp = int(timestamp)
    except ValueError:
        return False
    now = int(time.time()) if now is None else now
    if abs(now - stamp) > SIGNATURE_TOLERANCE_SECONDS:
        return False
    signed = f"{timestamp}.".encode("utf-8") + payload
    expected = hmac.new(secret.encode("utf-8"), signed,
                        hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)


def sign_payload(payload, secret, timestamp=None):
    """Build a signature header for a payload. Used by the tests to
    prove the verifier accepts what Stripe would send; production
    code only verifies."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    stamp = int(time.time()) if timestamp is None else int(timestamp)
    signed = f"{stamp}.".encode("utf-8") + payload
    signature = hmac.new(secret.encode("utf-8"), signed,
                         hashlib.sha256).hexdigest()
    return f"t={stamp},v1={signature}"


def apply_event(store, event):
    """Apply one parsed Stripe event to the store. Returns a short
    outcome string for logging. Unknown event types are ignored, and
    an event that names no known user changes nothing: the webhook
    must never fail a delivery over data it cannot place, and a
    billing event must never touch journey data."""
    event_type = (event or {}).get("type", "")
    obj = ((event or {}).get("data") or {}).get("object") or {}
    if event_type == "checkout.session.completed":
        user = _user_for_checkout(store, obj)
        if not user:
            return "ignored: checkout session names no known user"
        store.set_user_plan(
            user["id"], "pro",
            stripe_customer_id=obj.get("customer") or None,
            stripe_subscription_id=obj.get("subscription") or None)
        return f"user {user['id']} upgraded to pro"
    if event_type == "customer.subscription.deleted":
        user = _user_for_subscription(store, obj)
        if not user:
            return "ignored: deleted subscription names no known user"
        store.set_user_plan(user["id"], "free", stripe_subscription_id="")
        return f"user {user['id']} returned to free"
    if event_type == "customer.subscription.updated":
        user = _user_for_subscription(store, obj)
        if not user:
            return "ignored: updated subscription names no known user"
        status = str(obj.get("status") or "")
        if status in ("active", "trialing"):
            store.set_user_plan(
                user["id"], "pro",
                stripe_customer_id=obj.get("customer") or None,
                stripe_subscription_id=obj.get("id") or None)
            return f"user {user['id']} confirmed pro"
        if status in ("canceled", "unpaid", "incomplete_expired", "paused"):
            store.set_user_plan(user["id"], "free", stripe_subscription_id="")
            return f"user {user['id']} returned to free"
        return f"ignored: subscription status {status or 'unknown'}"
    return f"ignored: {event_type or 'unknown event'}"


def _user_for_checkout(store, session):
    """Find the user a checkout session belongs to: the metadata or
    client reference the app set at creation, then the customer id
    for a repeat checkout."""
    user_id = (session.get("metadata") or {}).get("watchdog_user_id")
    if not user_id:
        user_id = session.get("client_reference_id")
    if user_id:
        try:
            user = store.get_user(int(user_id))
        except (TypeError, ValueError):
            user = None
        if user:
            return user
    return store.get_user_by_stripe_customer(session.get("customer") or "")


def _user_for_subscription(store, subscription):
    """Find the user a subscription event belongs to: subscription
    metadata first, then the stored subscription id, then the
    customer id."""
    user_id = (subscription.get("metadata") or {}).get("watchdog_user_id")
    if user_id:
        try:
            user = store.get_user(int(user_id))
        except (TypeError, ValueError):
            user = None
        if user:
            return user
    user = store.get_user_by_stripe_subscription(subscription.get("id") or "")
    if user:
        return user
    return store.get_user_by_stripe_customer(subscription.get("customer") or "")
