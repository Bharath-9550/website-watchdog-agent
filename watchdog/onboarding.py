"""Self serve onboarding: journey templates and a simple builder.

A signed in user adds a site, then either picks a template and fills
its fields, or writes simple custom steps. Everything produced here is
plain journey data (steps plus config) executed by the existing
checker engine. The engine's trap guards are switched on by the
templates that need them: sign in journeys stop when a code goes to a
real phone, booking and checkout journeys stop at real payment.

Custom steps use one line per step in this shape:

  goto | https://example.com/login
  click | #login-button
  type | #email | env:WATCHDOG_SITE_USER
  assert_text | Welcome back

Allowed actions are goto, click, type, and assert_text only. There is
no way to express a payment, delete, deploy, or send step, and any
other action word is rejected at parse time, before anything is
stored. Stored test account values are referenced as
env:WATCHDOG_SITE_USER and env:WATCHDOG_SITE_PASS, which the runner
fills from the site's encrypted credentials at run time. Raw secrets
are never written into journey data.
"""
from urllib.parse import urljoin

TEMPLATE_KEYS = ("load", "signin", "form", "booking")

TEMPLATE_LABELS = {
    "load": "Load check: the page loads and renders",
    "signin": "Sign in with a test account",
    "form": "Form submit with test values",
    "booking": "Booking or checkout in test mode",
}


def _clean(value):
    return (value or "").strip()


def build_template_journey(template, base_url, fields):
    """Build (name, payload) for a template. payload is the journey
    dict shape the store already supports: steps plus config.
    Raises ValueError with a user readable message on bad input."""
    fields = fields or {}
    if template == "load":
        return "Load check", {"steps": [], "config": {}}
    if template == "signin":
        login_path = _clean(fields.get("login_path")) or "/"
        user_sel = _clean(fields.get("username_selector"))
        pass_sel = _clean(fields.get("password_selector"))
        submit_sel = _clean(fields.get("submit_selector"))
        success = _clean(fields.get("success_text"))
        if not (user_sel and pass_sel and submit_sel and success):
            raise ValueError(
                "Sign in template needs the username field, password field, "
                "submit button, and a success text to check for.")
        steps = [
            {"action": "goto", "url": urljoin(base_url, login_path),
             "name": "open_sign_in"},
            {"action": "fill", "selector": user_sel, "value": "env:WATCHDOG_SITE_USER",
             "name": "fill_test_username"},
            {"action": "fill", "selector": pass_sel, "value": "env:WATCHDOG_SITE_PASS",
             "name": "fill_test_password"},
            {"action": "click", "selector": submit_sel, "name": "submit_sign_in"},
            {"action": "assert_text", "text": success, "name": "sign_in_succeeded"},
        ]
        return "Sign in (test account)", {
            "steps": steps, "config": {"stop_on_external_code": True}}
    if template == "form":
        form_path = _clean(fields.get("form_path")) or "/"
        submit_sel = _clean(fields.get("submit_selector"))
        success = _clean(fields.get("success_text"))
        pairs = parse_field_pairs(fields.get("form_fields", ""))
        if not (submit_sel and success and pairs):
            raise ValueError(
                "Form template needs at least one field line, the submit "
                "button, and a success text to check for.")
        steps = [{"action": "goto", "url": urljoin(base_url, form_path),
                  "name": "open_form"}]
        for i, (selector, value) in enumerate(pairs, start=1):
            steps.append({"action": "fill", "selector": selector, "value": value,
                          "name": f"fill_field_{i}"})
        steps.append({"action": "click", "selector": submit_sel, "name": "submit_form"})
        steps.append({"action": "assert_text", "text": success,
                      "name": "form_succeeded"})
        return "Form submit (test values)", {"steps": steps, "config": {}}
    if template == "booking":
        start_path = _clean(fields.get("start_path")) or "/"
        button = _clean(fields.get("button_text"))
        success = _clean(fields.get("success_text"))
        if not (button and success):
            raise ValueError(
                "Booking template needs the button text to click and a "
                "success text to check for.")
        steps = [
            {"action": "goto", "url": urljoin(base_url, start_path),
             "name": "open_booking"},
            {"action": "click_text", "text": button, "name": "click_booking_button"},
            {"action": "assert_text", "text": success, "name": "booking_succeeded"},
        ]
        return "Booking or checkout (test mode)", {
            "steps": steps, "config": {"stop_on_real_payment": True}}
    raise ValueError(f"unknown template: {template}")


def parse_field_pairs(text):
    """Parse 'selector = value' lines for the form template."""
    pairs = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "=" not in line:
            raise ValueError(f"form field line needs the shape 'selector = value': {line}")
        selector, value = line.split("=", 1)
        selector, value = selector.strip(), value.strip()
        if not selector:
            raise ValueError("form field line has an empty selector")
        pairs.append((selector, value))
    return pairs


BUILDER_ACTIONS = {"goto", "click", "type", "assert_text"}


def parse_custom_steps(text, base_url):
    """Parse builder lines into engine steps. Raises ValueError on any
    line that does not fit the small, safe grammar."""
    steps = []
    for lineno, line in enumerate((text or "").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        action = parts[0].lower() if parts else ""
        if action not in BUILDER_ACTIONS:
            raise ValueError(
                f"line {lineno}: action '{parts[0]}' is not allowed. "
                "Use goto, click, type, or assert_text.")
        if action == "goto":
            if len(parts) != 2 or not parts[1]:
                raise ValueError(f"line {lineno}: goto needs one URL")
            steps.append({"action": "goto", "url": urljoin(base_url, parts[1]),
                          "name": f"custom_goto_{len(steps) + 1}"})
        elif action == "click":
            if len(parts) != 2 or not parts[1]:
                raise ValueError(f"line {lineno}: click needs one selector")
            steps.append({"action": "click", "selector": parts[1],
                          "name": f"custom_click_{len(steps) + 1}"})
        elif action == "type":
            if len(parts) != 3 or not parts[1]:
                raise ValueError(f"line {lineno}: type needs a selector and a value")
            steps.append({"action": "fill", "selector": parts[1], "value": parts[2],
                          "name": f"custom_type_{len(steps) + 1}"})
        elif action == "assert_text":
            if len(parts) != 2 or not parts[1]:
                raise ValueError(f"line {lineno}: assert_text needs the text to find")
            steps.append({"action": "assert_text", "text": parts[1],
                          "name": f"custom_assert_{len(steps) + 1}"})
    if not steps:
        raise ValueError("add at least one step line")
    return steps
