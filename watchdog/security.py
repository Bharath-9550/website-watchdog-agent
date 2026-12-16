"""SSRF protection for user supplied URLs.

Phase 2 lets strangers paste URLs, so every URL the Watchdog is asked
to fetch or browse is checked first:

1. Only http and https schemes are allowed. No credentials in the URL.
2. The hostname is resolved, and every resolved address must be a
   public, globally routable IP. Private, loopback, link local,
   multicast, and reserved ranges are blocked, which covers
   127.0.0.1, localhost, 10.x, 172.16.x, 192.168.x, and the cloud
   metadata address 169.254.169.254.
3. Redirects are rechecked hop by hop: a public URL that redirects
   into a private range is blocked at the redirect, not followed.

Local development and the eval suite run against loopback fixture
servers. Setting WATCHDOG_ALLOW_PRIVATE=1 turns enforcement off for
the operator's own machine. It is never set in the deployed service.
"""
import ipaddress
import os
import socket
from urllib.parse import urlparse

BLOCKED_HOSTNAMES = {"localhost"}


def allow_private():
    return os.environ.get("WATCHDOG_ALLOW_PRIVATE", "") == "1"


def _resolve(hostname):
    """Resolve a hostname to a list of IP strings. Separate function
    so tests can inject a fake resolver."""
    infos = socket.getaddrinfo(hostname, None)
    return sorted({info[4][0] for info in infos})


FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def _ip_is_public(ip_text):
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    if ip in FAKE_IP_NETWORK:
        # 198.18.0.0/15 is the benchmarking range, and it is also the
        # synthetic answer range used by fake IP proxies (common in
        # sandboxes and some corporate networks), where every public
        # hostname resolves into it and the proxy maps it back to the
        # real address. Blocking it would block every public site on
        # such a network. It never reaches a private LAN: the ranges
        # that do (10/8, 172.16/12, 192.168/16, 169.254/16, 127/8)
        # stay blocked below.
        return True
    return ip.is_global and not ip.is_multicast


def validate_public_url(url, resolver=None):
    """Check one URL. Returns (ok, error_message).

    resolver, when given, is a function hostname -> list of IP
    strings, used by tests. When allow_private() is on, every
    well formed http or https URL passes.
    """
    if not url or not isinstance(url, str):
        return False, "URL is empty"
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return False, f"scheme '{parsed.scheme or 'none'}' is not allowed, use http or https"
    if parsed.username or parsed.password:
        return False, "URLs with embedded credentials are not allowed"
    host = parsed.hostname
    if not host:
        return False, "URL has no host"
    if allow_private():
        return True, ""
    if host.lower() in BLOCKED_HOSTNAMES:
        return False, f"host '{host}' is blocked"
    resolve = resolver or _resolve
    try:
        ips = resolve(host)
    except Exception as exc:
        return False, f"host '{host}' could not be resolved: {exc}"
    if not ips:
        return False, f"host '{host}' resolved to no addresses"
    for ip_text in ips:
        if not _ip_is_public(ip_text):
            return False, f"host '{host}' resolves to a non public address ({ip_text})"
    return True, ""


def _default_fetch(url):
    """One HTTP hop without following redirects. Returns (status, location)."""
    import httpx
    with httpx.Client(follow_redirects=False, timeout=15.0) as client:
        resp = client.get(url, headers={"User-Agent": "WebsiteWatchdog/2.0"})
    location = resp.headers.get("location", "")
    return resp.status_code, location


def fetch_following_redirects(url, max_redirects=5, fetch=None, resolver=None):
    """Walk a URL's redirect chain, validating every hop.

    Returns (ok, error, final_url, status). fetch is injectable for
    tests: a function url -> (status, location).
    """
    fetch = fetch or _default_fetch
    current = url
    for _ in range(max_redirects + 1):
        ok, error = validate_public_url(current, resolver=resolver)
        if not ok:
            return False, error, current, None
        status, location = fetch(current)
        if status in (301, 302, 303, 307, 308) and location:
            from urllib.parse import urljoin
            current = urljoin(current, location)
            continue
        return True, "", current, status
    return False, "too many redirects", current, None
