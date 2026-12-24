"""The runner's window, hidden and shown, in installed Google Chrome. CI only (app.yml): it opens real windows."""
import http.server
import os
import threading
import time

import pytest

from scraper0.agent.browser import LocalBrowser, _GuardedContext

pytestmark = [pytest.mark.browser, pytest.mark.skipif(not os.environ.get("WINDOW_TESTS"), reason="opens real windows")]

# loads five more "posts" whenever the end of the page comes into view, as LinkedIn's results do
PAGE = b"""<!doctype html><body><main id=m></main><div id=end style='height:10px'></div><script>
let n = 0, frames = 0; (function f() { frames++; requestAnimationFrame(f) })();
new IntersectionObserver(es => { if (es[0].isIntersecting && n < 40) setTimeout(() => { for (let i = 0; i < 5; i++) {
  n++; const d = document.createElement('div'); d.style.height = '400px'; d.textContent = 'post ' + n; m.append(d) } }, 100)
}).observe(end)</script>"""


def _state(b: LocalBrowser) -> str:
    def look(w):
        cdp = w.ctx.new_cdp_session(w.tab or w.ctx.pages[0])
        bounds = cdp.send("Browser.getWindowForTarget")["bounds"]
        cdp.detach()
        return "hidden" if bounds["windowState"] == "minimized" or bounds["left"] < -5000 else "shown"
    return b._call(look, 10, "x", "x")


def _in_front():
    """Windows: the window that has the keyboard. Elsewhere nothing is compared."""
    if os.name != "nt":
        return None
    import ctypes
    return ctypes.WinDLL("user32").GetForegroundWindow()


def _until(b: LocalBrowser, state: str) -> None:
    end = time.monotonic() + 10
    while _state(b) != state:
        assert time.monotonic() < end, f"the window is {_state(b)}, not {state}"
        time.sleep(0.2)


def test_the_window_stays_hidden_while_pages_load_and_shows_when_asked(tmp_path):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("content-type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *_a):
            pass
    foreground = _in_front()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{server.server_address[1]}"
    b = LocalBrowser(tmp_path / "p", browser="chrome", allow_hosts=(host,), hidden=True)

    def read(w):
        w.tab.goto(f"http://{host}/")
        for _ in range(40):
            w.tab.mouse.wheel(0, 2500)
            time.sleep(0.2)
            if w.tab.evaluate("n") >= 40:
                break
        return w.tab.evaluate("({n, frames})"), w.tab.screenshot(type="jpeg", timeout=8000)

    def another_tab(w):
        guarded = _GuardedContext(b, w, w.ctx)
        first, second = guarded.new_page(), guarded.new_page()       # the runner tab, then a real new one
        second.close()
        first.close()
    try:
        b.start()
        _until(b, "hidden")
        page, shot = b._call(read, 40, "x", "x")
        print("page:", page)
        assert page["n"] == 40 and page["frames"] > 60 and shot.startswith(b"\xff\xd8\xff")
        assert _state(b) == "hidden"
        assert _in_front() == foreground                             # the keyboard is where it was
        b._call(another_tab, 20, "x", "x")
        _until(b, "hidden")
        b.show()
        _until(b, "shown")
        b.hide()
        _until(b, "hidden")
    finally:
        b.close()
        server.shutdown()
