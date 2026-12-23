"""`scraper0 agent demo-page`: a harmless local page for testing a runner. The page shows the text
"scraper0 local runner demo", fetches /data.json and writes it into the DOM, and counts visits in a cookie (so a
test can see that the Chrome profile persists). For testing only: it listens on 127.0.0.1."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEMO_TEXT = "scraper0 local runner demo"
DEMO_DATA = {"hello": "runner"}
DEFAULT_PORT = 8765

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>scraper0 local runner demo</title></head>
<body>
<h1>scraper0 local runner demo</h1>
<p id="visits"></p>
<pre id="data">loading</pre>
<script>
  var seen = /(?:^|; )s0_demo_visits=(\\d+)/.exec(document.cookie);
  var visits = (seen ? parseInt(seen[1], 10) : 0) + 1;
  document.cookie = "s0_demo_visits=" + visits + "; path=/; max-age=86400; SameSite=Lax";
  document.getElementById("visits").textContent = "visit " + visits;
  fetch("/data.json").then(function (r) { return r.json(); }).then(function (d) {
    document.getElementById("data").textContent = JSON.stringify(d);
  });
</script>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 — http.server's name
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE.encode())
        elif path == "/data.json":
            self.server.data_cookies.append(self.headers.get("Cookie") or "")
            self._send(200, "application/json", json.dumps(DEMO_DATA).encode())
        else:
            self._send(404, "text/plain; charset=utf-8", b"not found")

    def _send(self, status: int, ctype: str, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # quiet: the agent prints its own events
        pass


class DemoServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int = DEFAULT_PORT):
        super().__init__(("127.0.0.1", port), _Handler)
        self.data_cookies: list[str] = []      # the Cookie header of each /data.json call (tests)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def start(self) -> DemoServer:
        """Serve on a background thread (tests); stop with stop()."""
        threading.Thread(target=self.serve_forever, name="agent-demo-page", daemon=True).start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


def serve(port: int = DEFAULT_PORT) -> None:
    """Serve until interrupted (the `demo-page` command)."""
    server = DemoServer(port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
