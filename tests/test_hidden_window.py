"""The runner's window, hidden and shown, in installed Google Chrome. CI only (app.yml): it opens real windows."""
import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from scraper0.agent import browser as agent_browser
from scraper0.agent.browser import LocalBrowser, _GuardedContext, _mac_chromes

pytestmark = [pytest.mark.browser, pytest.mark.skipif(not os.environ.get("WINDOW_TESTS"), reason="opens real windows")]

# loads five more "posts" whenever the end of the page comes into view, as LinkedIn's results do
PAGE = b"""<!doctype html><body><main id=m></main><div id=end style='height:10px'></div><script>
let n = 0, frames = 0; (function f() { frames++; requestAnimationFrame(f) })();
new IntersectionObserver(es => { if (es[0].isIntersecting && n < 40) setTimeout(() => { for (let i = 0; i < 5; i++) {
  n++; const d = document.createElement('div'); d.style.height = '400px'; d.textContent = 'post ' + n; m.append(d) } }, 100)
}).observe(end)</script>"""


# the programs that have a window on the screen (macOS); a minimised window, or one of a hidden app, is not on it
WINDOWS = """ObjC.import('CoreGraphics');
JSON.stringify(ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1, 0)))
  .filter(w => w.kCGWindowLayer === 0).map(w => w.kCGWindowOwnerPID))"""


def _state(b: LocalBrowser) -> str:
    if sys.platform == "darwin":         # Chrome itself may go on saying "minimized" about a window that is back
        out = subprocess.run(["osascript", "-l", "JavaScript", "-e", WINDOWS], capture_output=True, text=True, check=True)
        if not b._w.browser_pids & set(json.loads(out.stdout)):
            return "hidden"
        return "shown" if any(front and pid in b._w.browser_pids for pid, front in _mac_chromes()) else "behind others"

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
        height = second.evaluate("innerHeight")
        second.close()
        first.close()
        return height
    try:
        b.start()
        _until(b, "hidden")
        page, shot = b._call(read, 40, "x", "x")
        print("page:", page)
        assert page["n"] == 40 and page["frames"] > 30 and shot.startswith(b"\xff\xd8\xff")
        assert _state(b) == "hidden"
        assert _in_front() == foreground                             # the keyboard is where it was
        assert b._call(another_tab, 20, "x", "x") > 300              # a page with room to click, though out of sight
        assert _in_front() == foreground
        _until(b, "hidden")
        b.show()
        _until(b, "shown")
        b.hide()
        _until(b, "hidden")
        if sys.platform == "darwin":
            time.sleep(4)
            print("Chromes:", _mac_chromes(), "ours:", b._w.browser_pids)
            assert len(_mac_chromes()) == 1                          # nothing above was taken for a click
    finally:
        b.close()
        server.shutdown()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS gives clicks to the Chrome that started first")
def test_the_person_reaches_their_own_chrome(tmp_path, monkeypatch):
    """After a restart the runner's Chrome is the first one open, so a click on Chrome's icon arrives there."""
    monkeypatch.setattr(agent_browser, "LINGER_S", 0)
    b = LocalBrowser(tmp_path / "p", browser="chrome", hidden=True)

    def pids():
        return [pid for pid, _ in _mac_chromes()]

    def wait(check):
        end = time.monotonic() + 30
        while not check():
            assert time.monotonic() < end, f"never happened: {_mac_chromes()}, ours {b._w and b._w.browser_pids}"
            time.sleep(0.3)
    theirs = None
    try:
        assert pids() == [] and b.in_the_way()
        b.start()
        ours = pids()
        assert len(ours) == 1 and set(ours) <= b._w.browser_pids and b.in_the_way()
        time.sleep(5)
        assert pids() == ours                                        # its own start is not taken for a click
        subprocess.run(["open", "-a", "Google Chrome"], check=True)  # what a click on the icon does
        wait(lambda: len(pids()) == 2)                               # their own Chrome opened
        [theirs] = set(pids()) - set(ours)
        wait(lambda: dict(_mac_chromes())[theirs])                   # and it is the one in front
        _until(b, "hidden")
        wait(lambda: dict(_mac_chromes())[theirs])                   # putting ours away took nothing from it
        b.make_way()
        assert pids() == [theirs]                                    # from now on every click is theirs
        b.start()
        assert pids()[0] == theirs and not b.in_the_way()
        b.make_way()
        assert len(pids()) == 2                                      # and the runner's stays open
    finally:
        b.close()
        if theirs:
            os.kill(theirs, signal.SIGKILL)
