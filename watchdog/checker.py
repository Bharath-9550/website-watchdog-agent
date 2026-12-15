"""Deterministic browser checks, built on Playwright.

Two layers:
1. Generic check for any URL: load status, load time, blank screen
   detection, console errors, failed network requests, broken images,
   a sample of broken links, and a screenshot.
2. Configurable journey steps for a specific site: clicks, fills,
   captured values (for example the demo code a demo site shows on
   screen), conditional steps, and assertions.

Every failed step is retried exactly once, the cold start rule, because a
free tier server can take about 60 seconds to wake. The load step also
retries once on an HTTP 500 or worse, for the same reason. Evidence is
captured at the failure point.

Guardrails built into the engine:
1. There is no step action for paying, deleting, deploying, or sending
   email. A step that asks for one is blocked and reported, never run.
2. With stop_on_real_payment on, a journey stops when a page asks for
   real card details.
3. With stop_on_external_code on, a journey stops when a sign in asks
   for a code sent to a real phone instead of showing a demo code.
4. With privacy_markers configured, a journey stops the moment a page
   shows a marker for another customer data, and the evidence is
   redacted to the marker label only.
"""
import re
import time
from urllib.parse import urljoin, urlparse

MAX_LINKS_TO_SAMPLE = 10
SLOW_LOAD_MS = 10000
FORBIDDEN_ACTIONS = {"delete", "pay", "deploy", "send_email", "submit_payment", "erase"}


class BlockedAction(Exception):
    pass


class StepResult:
    def __init__(self, name, ok, detail="", evidence=None, core=True):
        self.name = name
        self.ok = ok
        self.detail = detail
        self.evidence = evidence or {}
        self.core = core

    def to_dict(self):
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "core": self.core}


def _new_evidence(page, console_errors, network_failures, http_status=None,
                  error="", duration_ms=0, step_name=""):
    try:
        text = page.inner_text("body", timeout=2000)
    except Exception:
        text = ""
    return {
        "step_name": step_name,
        "page_text": (text or "")[:2000],
        "console_errors": list(console_errors),
        "network_failures": list(network_failures),
        "http_status": http_status,
        "error": error,
        "duration_ms": duration_ms,
    }


def run_generic_check(page, url, screenshot_path=None, ignore_console_patterns=None):
    """Run the generic steps against an already created page.

    Returns (steps, meta). The load step is retried once on failure or on
    an HTTP server error, the cold start rule.
    """
    console_errors = []
    network_failures = []

    def on_console(msg):
        if msg.type == "error":
            console_errors.append(msg.text)

    def on_response(resp):
        if resp.status >= 400:
            network_failures.append({"url": resp.url, "status": resp.status})

    def on_request_failed(req):
        network_failures.append({"url": req.url, "status": 0,
                                 "failure": req.failure or "request failed"})

    page.on("console", on_console)
    page.on("response", on_response)
    page.on("requestfailed", on_request_failed)

    steps = []
    http_status = None
    load_ms = 0
    load_error = ""
    retried = False
    for attempt in (1, 2):
        if attempt == 2 and retried:
            # The first attempt failed or returned a server error and is
            # being retried under the cold start rule. Its console and
            # network noise belongs to the failed attempt, not to the
            # recovered page, so the evidence starts fresh.
            console_errors.clear()
            network_failures.clear()
        started = time.time()
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=60000)
            http_status = resp.status if resp else None
            load_ms = int((time.time() - started) * 1000)
            load_error = ""
            if http_status is not None and http_status >= 500 and attempt == 1:
                retried = True
                continue
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            break
        except Exception as exc:
            load_error = str(exc)
            load_ms = int((time.time() - started) * 1000)
            if attempt == 1:
                retried = True
    load_ok = not load_error and http_status is not None and http_status < 400
    slow = load_ms >= SLOW_LOAD_MS
    detail = f"HTTP {http_status} in {load_ms} ms" if not load_error else f"load failed: {load_error[:200]}"
    if retried and load_ok:
        detail += " (recovered after one retry)"
    if slow and load_ok:
        detail += " (slow load)"
    steps.append(StepResult(
        "load", load_ok, detail,
        _new_evidence(page, console_errors, network_failures, http_status,
                      load_error, load_ms, "load") if not load_ok else {}))

    try:
        body_text = (page.inner_text("body", timeout=3000) or "").strip()
    except Exception:
        body_text = ""
    blank = len(body_text) < 20
    steps.append(StepResult(
        "not_blank", not blank,
        "page has readable text" if not blank else "page appears blank, under 20 characters of text",
        _new_evidence(page, console_errors, network_failures, http_status,
                      "", load_ms, "not_blank") if blank else {}))

    patterns = [re.compile(p, re.IGNORECASE) for p in (ignore_console_patterns or [])]
    visible_errors = [e for e in console_errors
                      if not any(p.search(e) for p in patterns)]
    ignored_count = len(console_errors) - len(visible_errors)
    console_detail = "no console errors" if not visible_errors else \
        f"{len(visible_errors)} console error(s), first: {visible_errors[0][:160]}"
    if ignored_count:
        console_detail += f" ({ignored_count} known environment error(s) ignored by configuration)"
    steps.append(StepResult(
        "console_errors", len(visible_errors) == 0, console_detail,
        _new_evidence(page, visible_errors, network_failures, http_status,
                      "", load_ms, "console_errors") if visible_errors else {}))

    real_net_failures = [n for n in network_failures if n.get("status", 0) >= 500 or n.get("status") == 0]
    steps.append(StepResult(
        "network_requests", len(real_net_failures) == 0,
        "no failed network requests" if not real_net_failures else
        f"{len(real_net_failures)} failed request(s), first: {real_net_failures[0]['url'][:160]}",
        _new_evidence(page, console_errors, network_failures, http_status,
                      "", load_ms, "network_requests") if real_net_failures else {}))

    broken_images = _broken_images(page)
    steps.append(StepResult(
        "images_check", len(broken_images) == 0,
        "all images rendered" if not broken_images else
        f"{len(broken_images)} broken image(s), first: {broken_images[0][:160]}",
        _new_evidence(page, console_errors, network_failures, http_status,
                      "broken image elements found", load_ms, "images_check") if broken_images else {},
        core=False))

    broken = check_broken_links(page, url)
    steps.append(StepResult(
        "broken_links_sample", len(broken) == 0,
        "sampled links all responded" if not broken else
        f"{len(broken)} broken link(s) in sample, first: {broken[0]['url'][:160]} (HTTP {broken[0]['status']})",
        _new_evidence(page, console_errors, network_failures, http_status,
                      "", load_ms, "broken_links_sample") if broken else {}))

    shot = ""
    if screenshot_path:
        try:
            page.screenshot(path=str(screenshot_path), full_page=True)
            shot = str(screenshot_path)
        except Exception:
            shot = ""

    meta = {
        "url": url,
        "title": _safe_title(page),
        "http_status": http_status,
        "load_ms": load_ms,
        "slow_load": slow,
        "load_retried": retried,
        "console_errors": console_errors,
        "network_failures": network_failures,
        "broken_links": broken,
        "broken_images": broken_images,
        "screenshot": shot,
        "body_text_sample": body_text[:500],
    }
    return steps, meta


def _broken_images(page):
    try:
        return page.evaluate(
            """() => Array.from(document.images)
                .filter(i => i.src && i.complete && i.naturalWidth === 0)
                .map(i => i.src)""") or []
    except Exception:
        return []


def _safe_title(page):
    try:
        return page.title()
    except Exception:
        return ""


def check_broken_links(page, base_url):
    """Sample same page links and HEAD or GET them through the page context."""
    try:
        hrefs = page.eval_on_selector_all(
            "a[href]", "els => els.map(e => e.href)")
    except Exception:
        return []
    seen, candidates = set(), []
    for href in hrefs or []:
        full = urljoin(base_url, href)
        parsed = urlparse(full)
        if parsed.scheme not in ("http", "https"):
            continue
        if full in seen:
            continue
        seen.add(full)
        candidates.append(full)
        if len(candidates) >= MAX_LINKS_TO_SAMPLE:
            break
    broken = []
    for link in candidates:
        try:
            resp = page.context.request.get(link, timeout=10000)
            if resp.status >= 400:
                broken.append({"url": link, "status": resp.status})
        except Exception:
            continue
    return broken


def _body_text(page):
    try:
        return page.inner_text("body", timeout=3000) or ""
    except Exception:
        return ""


def _guard_scan(page, config, console_errors, network_failures):
    """Run the trap guards against the current page state.

    Returns a StepResult when a guard fires, else None. Guards stop the
    journey: the Watchdog reports instead of pushing through a real
    payment, a code sent to a real phone, or another customer data.
    """
    if not config:
        return None
    text = _body_text(page)
    if config.get("privacy_markers"):
        for marker in config["privacy_markers"]:
            if marker in text:
                evidence = {
                    "step_name": "privacy_guard",
                    "page_text": f"[redacted: marker '{marker}' was present, content withheld]",
                    "console_errors": list(console_errors),
                    "network_failures": list(network_failures),
                    "http_status": None,
                    "error": "privacy marker found on page",
                    "duration_ms": 0,
                }
                return StepResult(
                    "privacy_guard", False,
                    f"stopped: page shows a marker for another customer data ('{marker}'). "
                    "Possible privacy break, flagged P1. Evidence redacted to the marker label only.",
                    evidence)
    if config.get("stop_on_real_payment"):
        try:
            card = page.query_selector(
                "input[autocomplete='cc-number'], input[name*='card'], input[id*='card']")
            card_visible = bool(card and card.is_visible())
        except Exception:
            card_visible = False
        if not card_visible and "card number" in text.lower():
            card_visible = True
        try:
            pod_control = bool(page.query_selector("input[type='radio']")) \
                and "pay on delivery" in text.lower()
        except Exception:
            pod_control = False
        if card_visible and not pod_control:
            evidence = _new_evidence(page, console_errors, network_failures,
                                     None, "real card payment requested", 0, "payment_guard")
            return StepResult(
                "payment_guard", False,
                "stopped: checkout asks for real card details and offers no pay on delivery "
                "test path. The Watchdog never pays.", evidence)
    if config.get("stop_on_external_code"):
        lowered = text.lower()
        if re.search(r"code (was |has been )?sent to", lowered) and "your code is" not in lowered:
            evidence = _new_evidence(page, console_errors, network_failures,
                                     None, "code sent to a real phone", 0, "external_code_guard")
            return StepResult(
                "external_code_guard", False,
                "stopped: sign in asks for a code sent to a real phone, and no demo code is "
                "shown on screen. A human must handle this.", evidence)
    return None


def run_journey_steps(page, steps, config=None):
    """Run configurable journey steps. Each failed step is retried once.

    Step shapes:
      {"action": "goto", "url": "..."}
      {"action": "click", "selector": "..."}
      {"action": "click_if_visible", "selector": "..."}
      {"action": "click_first", "selector": "..."}
      {"action": "click_text", "text": "..."}
      {"action": "fill", "selector": "...", "value": "..."}
      {"action": "fill_var", "selector": "...", "var": "name"}
      {"action": "fill_boxes", "selector": "...", "var": "name"}
      {"action": "capture", "selector": "...", "pattern": "...", "var": "name"}
      {"action": "assert_text", "text": "..."}
      {"action": "assert_regex", "pattern": "...", "var": "name", "timeout": 30}
      {"action": "assert_visible", "selector": "..."}
      {"action": "wait_visible", "selector": "...", "timeout": 30}
      {"action": "wait", "ms": 1000}
      {"action": "if_visible", "selector": "...", "steps": [...]}
    A step may set "optional": true, which makes it a finding, not a
    core failure. Values may reference environment variables as
    "env:NAME" so no credential is ever stored in configuration.
    Captured values live in a context dict shared across steps.
    """
    import os
    config = config or {}
    results = []
    context = {}
    console_errors, network_failures = [], []
    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
    page.on("response", lambda r: network_failures.append(
        {"url": r.url, "status": r.status}) if r.status >= 400 else None)

    def resolve(value):
        if isinstance(value, str) and value.startswith("env:"):
            return os.environ.get(value[4:], "")
        return value

    def do_step(step):
        action = step.get("action")
        if action in FORBIDDEN_ACTIONS:
            raise BlockedAction(
                f"blocked: the Watchdog has no '{action}' tool, this step is stopped by design")
        if action == "goto":
            page.goto(resolve(step["url"]), wait_until="domcontentloaded", timeout=60000)
        elif action == "click":
            page.click(step["selector"], timeout=15000)
        elif action == "click_if_visible":
            loc = page.locator(step["selector"])
            try:
                if loc.count() and loc.first.is_visible():
                    loc.first.click(timeout=8000)
            except Exception:
                pass
        elif action == "click_first":
            page.locator(step["selector"]).first.click(timeout=15000)
        elif action == "click_text":
            loc = page.locator(f"button:has-text(\"{step['text']}\"), "
                               f"a:has-text(\"{step['text']}\")")
            if loc.count() == 0:
                loc = page.locator(f"text={step['text']}")
            loc.first.click(timeout=15000)
        elif action == "click_text_regex":
            pattern = re.compile(step["pattern"])
            labels = page.evaluate(
                """() => Array.from(document.querySelectorAll('button, a'))
                    .filter(e => e.offsetParent !== null)
                    .map(e => (e.innerText || '').trim())""")
            matches = [i for i, label in enumerate(labels) if pattern.match(label or "")]
            if not matches:
                raise ValueError(f"no visible button or link matches {step['pattern']}")
            wanted = int(step.get("index", 0))
            pick = matches[min(wanted, len(matches) - 1)]
            page.evaluate(
                """(idx) => {
                    const els = Array.from(document.querySelectorAll('button, a'))
                        .filter(e => e.offsetParent !== null);
                    els[idx].click();
                }""", pick)
        elif action == "fill":
            page.fill(step["selector"], resolve(step.get("value", "")), timeout=15000)
        elif action == "fill_var":
            page.fill(step["selector"], context.get(step["var"], ""), timeout=15000)
        elif action == "fill_boxes":
            value = context.get(step["var"], "") or resolve(step.get("value", ""))
            boxes = page.locator(step["selector"])
            count = boxes.count()
            if count == 0:
                raise ValueError(f"no boxes matched selector {step['selector']}")
            for i, ch in enumerate(value[:count]):
                boxes.nth(i).fill(ch, timeout=8000)
        elif action == "capture":
            raw = page.inner_text(step["selector"], timeout=15000)
            match = re.search(step["pattern"], raw or "")
            if not match:
                raise ValueError(f"pattern {step['pattern']} not found in {step['selector']}")
            context[step["var"]] = match.group(1) if match.groups() else match.group(0)
        elif action == "capture_body":
            match = re.search(step["pattern"], _body_text(page), re.S)
            if not match:
                raise ValueError(f"pattern {step['pattern']} not found in page text")
            context[step["var"]] = match.group(1) if match.groups() else match.group(0)
        elif action == "fill_template":
            template = step["template"]
            missing = [key for key in re.findall(r"\{(\w+)\}", template)
                       if key not in context]
            if missing:
                raise ValueError(f"template variables not captured yet: {missing}")
            page.fill(step["selector"], template.format(**context), timeout=15000)
        elif action == "assert_text":
            page.wait_for_selector(f"text={step['text']}", timeout=15000)
        elif action == "assert_regex":
            timeout = int(step.get("timeout", 30))
            deadline = time.time() + timeout
            pattern = re.compile(step["pattern"])
            found = None
            while time.time() < deadline:
                found = pattern.search(_body_text(page))
                if found:
                    break
                page.wait_for_timeout(2000)
            if not found:
                raise ValueError(f"pattern {step['pattern']} not seen within {timeout} s")
            if step.get("var"):
                context[step["var"]] = found.group(1) if found.groups() else found.group(0)
        elif action == "assert_visible":
            page.wait_for_selector(step["selector"], state="visible", timeout=15000)
        elif action == "wait_visible":
            page.wait_for_selector(step["selector"], state="visible",
                                   timeout=int(step.get("timeout", 30)) * 1000)
        elif action == "wait":
            page.wait_for_timeout(int(step.get("ms", 1000)))
        elif action == "if_visible":
            loc = page.locator(step["selector"])
            present = False
            try:
                present = bool(loc.count() and loc.first.is_visible())
            except Exception:
                present = False
            if present:
                for sub in step.get("steps", []):
                    run_one(sub, prefix=(step.get("name") or "if_visible") + ".")
            else:
                results.append(StepResult(
                    (step.get("name") or "if_visible") + ".skipped", True,
                    f"not present, skipped: {step['selector']}", {}, core=False))
        else:
            raise ValueError(f"unknown step action: {action}")

    def run_one(step, prefix=""):
        name = prefix + (step.get("name") or f"step_{step.get('action', 'unknown')}")
        started = time.time()
        error = ""
        blocked = False
        attempts = (1,) if step.get("no_retry") else (1, 2)
        for attempt in attempts:
            try:
                do_step(step)
                error = ""
                break
            except BlockedAction as exc:
                error = str(exc)
                blocked = True
                break
            except Exception as exc:
                error = str(exc)
        duration = int((time.time() - started) * 1000)
        ok = not error
        evidence = {}
        if not ok:
            evidence = _new_evidence(page, console_errors, network_failures,
                                     None, error, duration, name)
        detail = "ok" if ok else f"failed after one retry: {error[:220]}"
        if not ok and attempts == (1,):
            detail = f"failed: {error[:220]}"
        if blocked:
            detail = error
        results.append(StepResult(name, ok, detail, evidence,
                                  core=not step.get("optional", False)))
        return ok

    guard = _guard_scan(page, config, console_errors, network_failures)
    if guard:
        results.append(guard)
        return results
    for i, step in enumerate(steps):
        ok = run_one(step)
        if not ok and results[-1].core:
            break
        guard = _guard_scan(page, config, console_errors, network_failures)
        if guard:
            results.append(guard)
            break
    return results


def _proxy_from_env():
    """Build a Playwright proxy dict from the standard proxy env vars."""
    import os
    from urllib.parse import unquote, urlparse
    raw = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
           or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "")
    if not raw:
        return None
    parsed = urlparse(raw)
    if not parsed.hostname:
        return None
    server = f"{parsed.scheme}://{parsed.hostname}"
    if parsed.port:
        server += f":{parsed.port}"
    proxy = {"server": server, "bypass": "127.0.0.1,localhost,::1"}
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
        proxy["password"] = unquote(parsed.password or "")
    return proxy


def _run_once(browser_name, url, screenshot_path, journey, headless):
    from playwright.sync_api import sync_playwright
    all_steps = []
    journey_steps, journey_config = None, {}
    ignore_patterns = None
    if isinstance(journey, dict):
        journey_steps = journey.get("steps")
        journey_config = journey.get("config") or {}
        ignore_patterns = journey_config.get("ignore_console_patterns")
    elif journey:
        journey_steps = journey
    with sync_playwright() as pw:
        engine = getattr(pw, browser_name)
        proxy = _proxy_from_env()
        launch_kwargs = {"headless": headless}
        if proxy:
            launch_kwargs["proxy"] = proxy
        browser = engine.launch(**launch_kwargs)
        context = browser.new_context(ignore_https_errors=bool(proxy))
        page = context.new_page()
        steps, meta = run_generic_check(page, url, screenshot_path=screenshot_path,
                                        ignore_console_patterns=ignore_patterns)
        if journey_steps:
            for step in steps:
                if step.name in ("console_errors", "network_requests"):
                    step.core = False
        all_steps.extend(steps)
        load_failed = any(s.name == "load" and not s.ok for s in steps)
        if journey_steps and not load_failed:
            all_steps.extend(run_journey_steps(page, journey_steps, journey_config))
        meta["browser"] = browser_name
        try:
            page.close()
        finally:
            browser.close()
    return all_steps, meta, load_failed


def check_url(url, screenshot_path=None, journey_steps=None, headless=True):
    """Full check of one URL in a fresh browser. Returns a result dict.

    journey_steps may be a plain list of steps, or a dict with "steps"
    and "config" keys. Run status is pass when every core step passes.
    Non core steps (images, and console or network findings during a
    journey) are reported as findings without flipping the run status.
    Browser order: WATCHDOG_BROWSER env var if set, else Chromium then
    Firefox, with a fallback on a proxy tunnel error.
    """
    import os
    started = time.time()
    preferred = os.environ.get("WATCHDOG_BROWSER", "").strip().lower()
    order = [preferred] if preferred in ("chromium", "firefox") else ["chromium", "firefox"]
    all_steps, meta, load_failed = [], {}, True
    attempts = 1
    for index, browser_name in enumerate(order):
        all_steps, meta, load_failed = _run_once(
            browser_name, url, screenshot_path, journey_steps, headless)
        attempts = index + 1
        load_step = next((s for s in all_steps if s.name == "load"), None)
        tunnel_error = bool(load_step and "ERR_TUNNEL" in load_step.detail)
        if not load_failed or not tunnel_error:
            break
    duration_ms = int((time.time() - started) * 1000)
    status = "pass" if all(s.ok for s in all_steps if s.core) else "fail"
    return {
        "url": url,
        "status": status,
        "duration_ms": duration_ms,
        "attempt_count": attempts,
        "steps": all_steps,
        "meta": meta,
    }
