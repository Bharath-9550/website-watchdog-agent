"""Local fixture server for evals and journey development.

Serves the static fixture pages in fixtures/, plus two dynamic routes
used by the edge case evals:

1. /flaky500: the first request returns HTTP 500, later requests
   return a normal page. Proves the load retry rule.
2. /slowfirst: the first request sleeps about 12 seconds before
   answering, later requests are fast. Proves the slow load rule:
   a slow first load is marked slow, not failed.

Run standalone: python -m watchdog.fixture_server --port 8791
"""
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"

_state = {"flaky500_hits": 0, "slowfirst_hits": 0}
_lock = threading.Lock()

PAGE = ("<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<title>{title}</title></head><body><h1>{title}</h1>"
        "<p>{body}</p></body></html>")


class FixtureHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FIXTURES_DIR), **kwargs)

    def log_message(self, *args):
        pass

    def _send_page(self, status, title, body):
        data = PAGE.format(title=title, body=body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.startswith("/flaky500"):
            with _lock:
                _state["flaky500_hits"] += 1
                hits = _state["flaky500_hits"]
            if hits == 1:
                self._send_page(500, "Server error",
                                "Something broke on the first hit.")
            else:
                self._send_page(200, "Recovered page",
                                "The server recovered after the first failure. "
                                "This page loaded fine on the retry.")
            return
        if self.path.startswith("/slowfirst"):
            with _lock:
                _state["slowfirst_hits"] += 1
                hits = _state["slowfirst_hits"]
            if hits == 1:
                time.sleep(12)
            self._send_page(200, "Slow first load page",
                            "This page is readable text for the Watchdog. "
                            "The first load was slow, later loads are fast.")
            return
        super().do_GET()


def start_fixture_server(port=0):
    """Start the fixture server in a thread. Returns (server, base_url)."""
    server = ThreadingHTTPServer(("127.0.0.1", port), FixtureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(prog="fixture-server")
    parser.add_argument("--port", type=int, default=8791)
    args = parser.parse_args(argv)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), FixtureHandler)
    print(f"Serving fixtures on http://127.0.0.1:{args.port}/ (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
