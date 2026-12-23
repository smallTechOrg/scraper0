"""Failure evidence on real pages (spec/local-runner.md P5.9; roadmap Phase 5 "Slice A"), and a local write run by
`LocalBrowser.run_plan(write=…)` end to end: headless Chromium against small pages served from 127.0.0.1. Never a
real website: every LocalBrowser here is given `allow=lambda _u: False` with the local server as its only
`--allow-host`."""
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scraper0.agent import evidence
from scraper0.agent.browser import LocalBrowser, RenderError
from scraper0.core.action_plans import LocalStop
from scraper0.core.redact import Redactor

pytestmark = pytest.mark.browser

SECRET = "AQEDAR9xK2mPq7Lw4Zt8Vb3NcYh6JfGd"            # planted as if it were the site's session cookie value
CSRF = "ajax:5839201746381920"

DIALOG = f"""<html><head><title>Compose</title><style>.x{{color:red}}</style></head><body>
<main><h1>Feed</h1><p>main text that is not in the dialog</p></main>
<div role="dialog"><h2>Create a post</h2><p>Draft   for   smallTech</p><p>session {SECRET}</p>
<input type="hidden" name="csrfToken" value="{CSRF}">
<img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==">
<script>var leaked = "script-body-{SECRET}";</script><svg><path d="M0 0L10 10"/></svg></div>
<div id="msg-overlay" style="position:fixed;bottom:0;right:0;width:300px;height:300px;background:#00f">chat</div>
</body></html>"""

NOISY = """<html><body style="margin:0"><canvas id="c" width="1280" height="2000"></canvas><script>
const c = document.getElementById('c').getContext('2d'); const img = c.createImageData(1280, 2000);
let s = 12345; for (let i = 0; i < img.data.length; i++) { s = (s * 1103515245 + 12345) & 0x7fffffff;
img.data[i] = (i % 4 === 3) ? 255 : (s >> 16) & 255; } c.putImageData(img, 0, 0);
</script></body></html>"""

FONTS = """<html><head><style>@font-face { font-family: Slow; src: url('/hang.woff2'); }
body { font-family: Slow, sans-serif; }</style></head><body><main><p>waiting for a font</p></main></body></html>"""

COMPOSE = """<html><head><title>New note</title></head><body><nav><span id="me">Asha</span></nav>
<main><div id="editor" contenteditable="true" style="min-height:40px;border:1px solid"></div>
<button id="schedule" onclick="fetch('/commit', {method: 'POST'}).then(function(){
  document.getElementById('done').style.display = 'block'; })">Schedule</button>
<p id="done" style="display:none">Scheduled</p></main></body></html>"""


class Site(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.commits = 0
        self.release = threading.Event()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"

    @property
    def url(self) -> str:
        return f"http://{self.host}"

    def stop(self):
        self.release.set()
        self.shutdown()
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body: str, ctype="text/html; charset=utf-8"):
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/hang.woff2":
            self.server.release.wait(30)           # a font that never arrives: the screenshot waits for it
            return
        page = {"/dialog": DIALOG, "/noisy": NOISY, "/fonts": FONTS, "/compose": COMPOSE}.get(path)
        if page is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._send(page)

    def do_POST(self):  # noqa: N802
        if self.path == "/commit":
            self.server.commits += 1
        self._send("{}", "application/json")


@pytest.fixture
def site():
    s = Site()
    yield s
    s.stop()


@pytest.fixture
def page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        yield ctx.new_page()
        ctx.close()
        browser.close()


class Watched:
    """The page, with what the screenshot saw of the overlay recorded (is `evidence.hide` applied at that moment)."""
    def __init__(self, page):
        self._page = page
        self.overlay_at_shot: list[str] = []

    def __getattr__(self, name):
        return getattr(self._page, name)

    def screenshot(self, **kw):
        self.overlay_at_shot.append(self._page.evaluate(
            "() => getComputedStyle(document.getElementById('msg-overlay')).visibility"))
        return self._page.screenshot(**kw)


def test_capture_reads_the_dialog_hides_the_overlay_and_redacts_on_the_machine(site, page):
    page.goto(site.url + "/dialog?csrfToken=" + CSRF)
    watched = Watched(page)
    spec = {"scope": ["[role='alertdialog']", "[role='dialog']", "main", "body"], "hide": ["#msg-overlay"]}
    cap = evidence.capture(watched, spec, Redactor([SECRET]), "submit", "plan_failed", f"failed near {SECRET}")
    blob = json.dumps(cap)
    assert SECRET not in blob and CSRF not in blob and "script-body" not in blob
    assert cap["page_text"].startswith("Create a post\nDraft for smallTech") and "main text" not in cap["page_text"]
    assert cap["dom_excerpt"].startswith('<div role="dialog">') and "<script></script>" in cap["dom_excerpt"]
    assert "data:image" not in cap["dom_excerpt"] and "M0 0" not in cap["dom_excerpt"]
    assert cap["dom_truncated"] is False and cap["title"] == "Compose" and cap["step"] == "submit"
    assert cap["url"].startswith(site.url + "/dialog?csrfToken=") and SECRET not in cap["message"]
    shot = cap["screenshot"]
    raw = base64.b64decode(shot["data_b64"])
    assert raw.startswith(b"\xff\xd8\xff") and len(raw) <= evidence.MAX_SHOT_BYTES
    assert (shot["width"], shot["height"]) == (1280, 900)                    # the viewport, never the full page
    assert watched.overlay_at_shot == ["hidden"]
    assert page.evaluate("() => document.getElementById('msg-overlay').style.visibility") == ""    # restored


def test_capture_falls_back_to_main_then_body(site, page):
    page.goto(site.url + "/compose")
    cap = evidence.capture(page, {"scope": ["[role='dialog']", "main"]}, Redactor(), None, "plan_failed", "")
    assert cap["dom_excerpt"].startswith("<main>") and "Schedule" in cap["page_text"]


def test_a_screenshot_over_400_kb_is_reencoded_or_left_out(site, page):
    page.set_viewport_size({"width": 1280, "height": 2000})
    page.goto(site.url + "/noisy")
    page.wait_for_timeout(200)
    first = page.screenshot(type="jpeg", quality=60, full_page=False)
    assert len(first) > evidence.MAX_SHOT_BYTES                              # the page is what the test needs
    cap = evidence.capture(page, None, Redactor(), None, "plan_failed", "")
    if cap["screenshot"] is None:
        assert cap["screenshot_omitted"] == "too_large"
    else:
        assert len(base64.b64decode(cap["screenshot"]["data_b64"])) <= evidence.MAX_SHOT_BYTES
    tight = evidence.capture(page, None, Redactor(), None, "plan_failed", "", max_shot_bytes=10_000)
    assert tight["screenshot"] is None and tight["screenshot_omitted"] == "too_large"


def test_capture_keeps_to_its_5_second_bound(site, page):
    page.goto(site.url + "/fonts", wait_until="commit")
    page.wait_for_selector("main")
    t0 = time.monotonic()
    cap = evidence.capture(page, None, Redactor(), None, "plan_failed", "")
    took = time.monotonic() - t0
    assert took < evidence.CAPTURE_S + 1.5, took
    assert cap["page_text"] == "waiting for a font"
    assert cap["screenshot"] is None and cap["screenshot_omitted"] == "timeout"


# ------------------------------------------------------------------ LocalBrowser.run_plan(write=…), for real

def write_plan(base_target="#schedule") -> dict:
    return {
        "plan_version": 1, "kind": "action", "mode": "write", "name": "schedule a note",
        "pace": {"min_ms": 3000, "max_ms": 9000},
        "safety": {"same_site": "origin", "rate_limit_statuses": [429]},
        "evidence": {"scope": ["main", "body"], "hide": ["#msg-overlay"]},
        "inputs": {"text": {"type": "string", "required": True, "max_length": 300, "text_rules": True}},
        "steps": [
            {"id": "open", "type": "browser", "do": "goto", "url": "{site.base_url}/compose"},
            {"id": "session", "type": "session", "key": "fixture",
             "sign_in": {"url": "{site.base_url}/login", "check_url": "{site.base_url}/compose"},
             "logged_in": {"visible": [{"css": "#me"}], "timeout_ms": 3000}},
            {"id": "write", "type": "browser", "do": "type", "target": {"css": "#editor"}, "value": "{input.text}",
             "delay_ms": [10, 20]},
            {"id": "submit", "type": "browser", "do": "click", "target": {"css": base_target}, "commit": True,
             "timeout_ms": 1500},
            {"id": "check", "type": "verify", "steps": [
                {"id": "listed", "type": "browser", "do": "wait_for", "target": {"css": "#done"},
                 "timeout_ms": 3000}]},
        ],
        "dry_run": {"show": {"fields": {"text": {"css": "#editor"}}}},
        "output": {"text": {"from": "input.text"}},
    }


@pytest.fixture
def local_browser(site, tmp_path):
    b = LocalBrowser(tmp_path / "home" / "profile", browser="chromium", headless=True, allow_hosts=(site.host,),
                     allow=lambda _u: False, pace_scale=0.01)
    yield b
    b.close()


def test_a_write_calls_on_commit_before_the_click_and_verifies(site, local_browser):
    from scraper0.core import action_plans
    plan = write_plan()
    assert action_plans.local_write_problem(plan) is None
    seen = []

    def on_commit():
        seen.append(site.commits)                   # nothing clicked yet
    run = local_browser.run_plan(plan, {"text": "Hello smallTech"}, site.url, timeout_s=60,
                                 write={"dry_run": False, "on_commit": on_commit})
    assert seen == [0] and site.commits == 1 and run.output == {"text": "Hello smallTech"} and run.capture is None


def test_on_commit_refusing_means_no_click_and_a_capture(site, local_browser):
    def refuse():
        raise LocalStop("commit_unconfirmed", "the server did not confirm the commit step; nothing was clicked")
    with pytest.raises(RenderError) as e:
        local_browser.run_plan(write_plan(), {"text": "Hello"}, site.url, timeout_s=60,
                               write={"dry_run": False, "on_commit": refuse})
    assert e.value.code == "commit_unconfirmed" and e.value.committed is False and site.commits == 0
    assert e.value.capture is not None and e.value.capture["screenshot"]["mime"] == "image/jpeg"


def test_a_missing_commit_target_fails_cleanly_with_evidence(site, local_browser):
    called = []
    with pytest.raises(RenderError) as e:
        local_browser.run_plan(write_plan("#nope"), {"text": "Hello"}, site.url, timeout_s=60,
                               write={"dry_run": False, "on_commit": lambda: called.append(1)})
    assert e.value.code == "plan_failed" and e.value.committed is False and called == [] and site.commits == 0
    cap = e.value.capture
    assert cap["dom_excerpt"].startswith("<main>") and "Schedule" in cap["page_text"]


def test_a_dry_run_never_clicks_and_returns_its_capture(site, local_browser):
    called = []
    run = local_browser.run_plan(write_plan(), {"text": "Dry hello"}, site.url, timeout_s=60,
                                 write={"dry_run": True, "on_commit": lambda: called.append(1)})
    assert called == [] and site.commits == 0
    assert run.output["dry_run"] is True and run.output["stopped_at"] == "submit"
    assert run.output["shown"]["text"] == "Dry hello"
    assert run.capture is not None and run.capture["code"] == "dry_run"
