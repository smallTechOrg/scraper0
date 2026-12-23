"""The local runner's browser, for real: headless Chromium on a persistent profile against pages served from
127.0.0.1 (the agent's demo page and a small site below). Never a real website."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from runner_fake import BASE_URL, TOKEN, FakeRunnerServer, render_job

from scraper0.agent import browser as browser_mod
from scraper0.agent import demo, loop, wire
from scraper0.agent.browser import LocalBrowser, RenderError, profile_pids
from scraper0.agent.client import AgentClient
from scraper0.core.redact import GENERIC

pytestmark = pytest.mark.browser


class Site(ThreadingHTTPServer):
    """A local site: `/` shows an image and calls `other` (another origin); `/go?to=URL` redirects."""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _SiteHandler)
        self.hits: list[str] = []
        self.other = ""
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"

    @property
    def url(self) -> str:
        return f"http://{self.host}"

    def stop(self):
        self.shutdown()
        self.server_close()


PAGES = {
    # a script that never returns: page.evaluate / page.content block for ever behind it
    "/busy": "<html><head><title>busy</title></head><body><h1>busy page</h1>"
             "<script>setTimeout(function(){while(true){}},300)</script></body></html>",
    "/popup": "<html><body><h1>popup page</h1><script>window.open('/popped'); window.open('OTHER/secret.json');"
              "</script></body></html>",
    "/popped": "<html><body><h1>popped</h1><script>setInterval(function(){ fetch('/tick'); }, 100);</script>"
               "</body></html>",
    "/sw": "<html><body><h1>sw page</h1><p id='out'>waiting</p><script>"
           "navigator.serviceWorker.register('/sw.js').then(function(r){"
           "document.getElementById('out').textContent = r ? 'registered' : 'not registered'; })"
           ".catch(function(){ document.getElementById('out').textContent = 'not registered'; });"
           "</script></body></html>",
    "/ws": "<html><body><h1>ws page</h1><p id='near'>waiting</p><p id='far'>waiting</p><script>"
           "function go(u, id){ var s = new WebSocket(u);"
           " s.onclose = function(){ document.getElementById(id).textContent = id + ' closed'; }; }"
           "go('ws://SELF_HOST/socket', 'near'); go('ws://OTHER_HOST/socket', 'far');"
           "</script></body></html>",
    "/away": "<html><body><h1>leaving</h1><script>location.href = 'OTHER/';</script></body></html>",
    "/titled": "<html><head><title>Titled &amp; loaded</title></head><body><h1>titled</h1></body></html>",
}


class _SiteHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.server.hits.append(self.path)
        path, _, query = self.path.partition("?")
        if path == "/go":
            self.send_response(302)
            self.send_header("Location", query.removeprefix("to="))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/sub":                 # a call to this site that the site redirects to the other origin
            body = ('<html><body><h1>sub page</h1><p id="out">waiting</p><script>'
                    f'fetch("/go?to={self.server.other}/secret.json").then(r => r.text())'
                    '.then(t => { document.getElementById("out").textContent = "got " + t; })'
                    '.catch(() => { document.getElementById("out").textContent = "refused"; });'
                    '</script></body></html>').encode()
            ctype = "text/html"
        elif path == "/":
            body = ('<html><body><h1>local site</h1><img src="/pixel.png"><p id="out">waiting</p><script>'
                    f'fetch("{self.server.other}/secret.json").then(r => r.text())'
                    '.then(t => { document.getElementById("out").textContent = "got " + t; })'
                    '.catch(() => { document.getElementById("out").textContent = "refused"; });'
                    '</script></body></html>').encode()
            ctype = "text/html"
        elif path in PAGES:
            body = PAGES[path].replace("OTHER_HOST", self.server.other.removeprefix("http://")).replace(
                "OTHER", self.server.other).replace("SELF_HOST", self.server.host).encode()
            ctype = "text/html"
        elif path == "/sw.js":
            body, ctype = b"self.addEventListener('fetch', function () {});", "text/javascript"
        elif path == "/secret.json":
            body, ctype = b'{"internal": "router-admin"}', "application/json"
        elif path == "/pixel.png":
            body, ctype = b"\x89PNG\r\n\x1a\n", "image/png"
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def demo_page():
    srv = demo.DemoServer(0).start()
    yield srv
    srv.stop()


@pytest.fixture
def sites():
    a, b = Site(), Site()
    a.other = b.url
    yield a, b
    a.stop()
    b.stop()


@pytest.fixture
def opened():
    """Browsers made by a test, closed whatever happens."""
    made = []

    def make(profile, *allow_hosts, **kw):
        browser = LocalBrowser(profile, browser="chromium", headless=True, allow_hosts=tuple(allow_hosts), **kw)
        made.append(browser)
        return browser
    yield make
    for browser in made:
        browser.close()


def host_of(srv) -> str:
    return f"127.0.0.1:{srv.server_address[1]}"


def test_renders_the_demo_page_and_captures_its_call(demo_page, opened, tmp_path):
    browser = opened(tmp_path / "profile", host_of(demo_page))
    browser.start()
    assert browser.channel == "chromium"
    result = browser.render(demo_page.url + "/")
    assert "scraper0 local runner demo" in result.html
    assert '{"hello":"runner"}' in result.html and "visit 1" in result.html      # the script ran and wrote the data
    assert result.final_url == demo_page.url + "/" and result.opened == []
    [call] = result.requests
    assert (call.method, call.url, call.status) == ("GET", demo_page.url + "/data.json", 200)
    assert call.response == '{"hello": "runner"}' and call.content_type == "application/json"
    assert result.json_responses == [(demo_page.url + "/data.json", '{"hello": "runner"}')]
    sent = wire.to_wire(result)
    # what is sent is the redacted page (spec/local-runner.md P2.1): the demo script's `cookie = "s0_demo_visits=…"`
    # is a secret name-value pair, so it leaves the machine as [redacted]; everything else is the page as rendered
    assert wire.from_wire(json.loads(json.dumps(sent))).html == GENERIC.html(result.html)
    assert "scraper0 local runner demo" in sent["html"] and '{"hello":"runner"}' in sent["html"]
    assert '"s0_demo_visits="' in result.html and '"s0_demo_visits="' not in sent["html"]
    assert 'document.cookie = "[redacted]"' in sent["html"]
    assert len(browser._ctx.pages) == 1                                # the job's tab was closed; the window stays


def test_the_profile_persists_and_no_cookie_leaves_the_machine(demo_page, opened, tmp_path):
    profile = tmp_path / "profile"
    browser = opened(profile, host_of(demo_page))
    first = browser.render(demo_page.url + "/")                        # render() starts the browser when needed
    second = browser.render(demo_page.url + "/")
    assert "visit 1" in first.html and "visit 2" in second.html        # the cookie set by render 1 was there
    assert "s0_demo_visits=2" in demo_page.data_cookies[1]             # …and the browser really sent it
    for result in (first, second):
        [call] = result.requests
        assert "cookie" not in {k.lower() for k in call.headers}       # but it is not in the captured call
        assert "cookie" in call.secret_headers                         # only the fact that one was sent
        assert "cookie" not in call.raw_secret_values
        sent = wire.to_wire(result)["requests"][0]
        assert "cookie" not in sent["headers"] and "s0_demo_visits" not in json.dumps(sent)
        assert not [h for h in sent["response_headers"] if h.startswith("set-cookie")]
    browser.close()

    again = opened(profile, host_of(demo_page))                        # a new process would find the same profile
    assert "visit 3" in again.render(demo_page.url + "/").html
    assert (profile / "Default").exists() or any(profile.iterdir())


def test_a_local_address_is_blocked_without_allow_host(demo_page, opened, tmp_path):
    browser = opened(tmp_path / "profile")
    with pytest.raises(RenderError) as e:
        browser.render(demo_page.url + "/")
    assert e.value.code == "url_blocked" and demo_page.data_cookies == []
    assert browser._ctx is None                                        # the browser was not even started for it


def test_a_redirect_to_a_blocked_address_is_url_blocked(sites, opened, tmp_path):
    a, b = sites
    browser = opened(tmp_path / "profile", a.host)                     # only site a is exempt
    with pytest.raises(RenderError) as e:
        browser.render(f"{a.url}/go?to={b.url}/secret.json")
    assert e.value.code == "url_blocked"
    assert b.hits == []                                                # the blocked address was never requested
    assert "router-admin" not in str(e.value) and e.value.evidence == {"url": f"{a.url}/go?to={b.url}/secret.json"}
    assert len(browser._ctx.pages) == 1                                # the failed tab was closed too


def test_a_sub_request_redirected_to_a_blocked_address_is_aborted(sites, opened, tmp_path):
    a, b = sites
    browser = opened(tmp_path / "profile", a.host)
    result = browser.render(a.url + "/sub")                            # the page itself is fine: the job succeeds
    assert "sub page" in result.html and "refused" in result.html and "router-admin" not in result.html
    assert b.hits == [] and "router-admin" not in json.dumps(wire.to_wire(result))


def test_a_page_cannot_reach_a_blocked_address_and_resources_are_skipped(sites, opened, tmp_path):
    a, b = sites
    browser = opened(tmp_path / "profile", a.host)
    result = browser.render(a.url + "/")
    assert "local site" in result.html and "refused" in result.html and "router-admin" not in result.html
    assert b.hits == [] and result.requests == []                      # the sub-request was aborted on the runner
    assert "/pixel.png" not in a.hits                                  # images are skipped by default

    a.hits.clear()
    browser.render(a.url + "/", block_resources=False)
    assert "/pixel.png" in a.hits and b.hits == []


def test_a_page_that_does_not_load_is_render_failed(sites, opened, tmp_path):
    a, _ = sites
    closed = Site()
    host, url = closed.host, closed.url
    closed.stop()                                                      # nothing listens there any more
    browser = opened(tmp_path / "profile", a.host, host)
    with pytest.raises(RenderError) as e:
        browser.render(url + "/")
    assert e.value.code == "render_failed" and e.value.evidence == {"url": url + "/"}
    assert "local site" in browser.render(a.url + "/", block_resources=False).html      # and the browser is still usable


def test_the_window_is_reopened_after_it_was_closed(demo_page, opened, tmp_path):
    browser = opened(tmp_path / "profile", host_of(demo_page))
    assert "visit 1" in browser.render(demo_page.url + "/").html
    browser._submit(lambda: browser._ctx.close(), 30, "render_failed", "close")      # the person closes the window
    assert "visit 2" in browser.render(demo_page.url + "/").html       # the next job opens it again, same profile


def test_a_render_past_its_deadline_is_job_timeout(demo_page, opened, tmp_path):
    browser = opened(tmp_path / "profile", host_of(demo_page))
    browser.start()
    with pytest.raises(RenderError) as e:
        browser.render(demo_page.url + "/", timeout_s=0.01)
    assert e.value.code == "job_timeout"
    assert "scraper0 local runner demo" in browser.render(demo_page.url + "/").html   # the next job still runs


def test_a_missing_browser_is_browser_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "no-browsers"))
    browser = LocalBrowser(tmp_path / "profile", browser="chromium", headless=True)
    try:
        with pytest.raises(RenderError) as e:
            browser.start()
        assert e.value.code == "browser_unavailable" and "playwright install chromium" in e.value.message
    finally:
        browser.close()


def test_the_loop_runs_a_job_in_the_real_browser(demo_page, opened, tmp_path):
    server = FakeRunnerServer().paired()
    server.add_job(render_job(url=demo_page.url + "/"))
    browser = opened(tmp_path / "profile", host_of(demo_page))
    client = AgentClient(BASE_URL, TOKEN, http=server.http())
    assert loop.run_once(client, browser, heartbeat_s=0.2) == "job1"
    job = server.jobs["job1"]
    assert job["status"] == "succeeded", job["error"]
    out = job["result"]
    assert "scraper0 local runner demo" in out["html"] and out["final_url"] == demo_page.url + "/"
    [call] = out["requests"]
    assert (call["method"], call["url"], call["status"], call["response"]) == (
        "GET", demo_page.url + "/data.json", 200, '{"hello": "runner"}')
    assert "cookie" not in call["headers"] and "set-cookie" not in call["response_headers"]
    assert len(job["progress"]) >= 2                                   # heartbeats while the page rendered
    assert TOKEN not in json.dumps(out)

    server.add_job(render_job("job2", url="http://127.0.0.1:9/"))      # not exempt: refused on the runner
    loop.run_once(client, browser)
    assert server.jobs["job2"]["status"] == "failed" and server.jobs["job2"]["error"]["code"] == "url_blocked"


def test_the_cloud_renderer_still_renders_through_the_shared_implementation(demo_page, sites):
    """core.render.Renderer._render_one is now a wrapper around render_in_context: same result as before."""
    from scraper0.core.render import Renderer
    a, b = sites
    renderer = Renderer(headless=True, allow=lambda url: not url.startswith(b.url))
    result = renderer.render(demo_page.url + "/")
    assert "scraper0 local runner demo" in result.html and '{"hello":"runner"}' in result.html
    assert result.final_url == demo_page.url + "/" and result.opened == []
    assert result.json_responses == [(demo_page.url + "/data.json", '{"hello": "runner"}')]
    [call] = result.requests
    assert (call.method, call.status, call.response) == ("GET", 200, '{"hello": "runner"}')
    assert "cookie" not in call.headers

    blocked = renderer.render(a.url + "/")                             # images skipped, the other origin aborted
    assert "refused" in blocked.html and "/pixel.png" not in a.hits and b.hits == []
    assert renderer.render(b.url + "/") is None                        # a refused URL is not rendered at all
    assert Renderer(headless=True).render(demo_page.url + "/") is None  # the real guard refuses 127.0.0.1
    renderer._q.put((lambda browser, allowed: browser.close(), {}, threading.Event(), []))     # stop its Chromium


# ------------------------------------------------------------------ audit fixes (SMA-187 slice C)

def worker_threads() -> list:
    return [t for t in threading.enumerate() if t.name == "agent-browser" and t.is_alive()]


def test_a_page_that_never_returns_costs_the_browser_not_the_runner(sites, demo_page, opened, tmp_path):
    a, _ = sites
    profile = tmp_path / "profile"
    browser = opened(profile, a.host, host_of(demo_page))
    assert "visit 1" in browser.render(demo_page.url + "/").html
    first = profile_pids(profile)
    assert first                                                       # the browser of this profile is running

    t0 = time.monotonic()
    with pytest.raises(RenderError) as e:
        browser.render(a.url + "/busy", timeout_s=4)
    took = time.monotonic() - t0
    assert e.value.code == "job_timeout" and e.value.evidence == {"url": a.url + "/busy"}
    assert 4 <= took < 4 + 2 * browser_mod.KILL_WAIT_S, took           # at the job's timeout, plus a bounded kill
    assert "/busy" in a.hits and browser.restarts == 1
    assert profile_pids(profile) == set()                              # the wedged browser is gone, helpers included
    assert worker_threads() == [] and browser._ctx is None             # and its worker ended: nothing is left wedged
    assert not [n for n in browser_mod._PROFILE_LOCKS if (profile / n).is_symlink() or (profile / n).exists()]

    result = browser.render(demo_page.url + "/")                       # the NEXT job runs: a new window, same profile
    assert "scraper0 local runner demo" in result.html and '{"hello":"runner"}' in result.html
    second = profile_pids(profile)
    assert second and not (second & first)
    with pytest.raises(RenderError) as again:                          # and a second wedge is survived the same way
        browser.render(a.url + "/busy", timeout_s=3)
    assert again.value.code == "job_timeout" and browser.restarts == 2
    assert "scraper0 local runner demo" in browser.render(demo_page.url + "/").html

    t0 = time.monotonic()
    browser.close()
    assert time.monotonic() - t0 < 5
    assert profile_pids(profile) == set() and worker_threads() == []


def test_close_is_prompt_while_a_page_is_wedged(sites, opened, tmp_path, monkeypatch):
    monkeypatch.setattr(browser_mod, "CLOSE_WAIT_S", 1)
    a, _ = sites
    profile = tmp_path / "profile"
    browser = opened(profile, a.host)
    browser.start()
    outcome = {}

    def render():
        try:
            browser.render(a.url + "/busy", timeout_s=120)             # Ctrl-C arrives long before this deadline
        except RenderError as e:
            outcome["code"] = e.code
    thread = threading.Thread(target=render, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while "/busy" not in a.hits and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(1.5)                                                    # the script is spinning now

    t0 = time.monotonic()
    browser.close()
    assert time.monotonic() - t0 < 1 + 2 * browser_mod.KILL_WAIT_S
    thread.join(10)
    assert not thread.is_alive() and outcome == {"code": "render_failed"}      # the waiting job got an answer
    assert profile_pids(profile) == set() and worker_threads() == []


def test_tabs_a_page_opens_are_closed_with_the_job_and_guarded_from_their_first_request(sites, opened, tmp_path):
    a, b = sites
    browser = opened(tmp_path / "profile", a.host)
    result = browser.render(a.url + "/popup")
    assert "popup page" in result.html and "/popped" in a.hits         # the popup really opened
    assert len(browser._ctx.pages) == 1                                # …and was closed when the job ended
    assert b.hits == []                                                # a popup aimed at a blocked address sent nothing
    time.sleep(0.4)
    ticks = a.hits.count("/tick")
    time.sleep(0.5)
    assert a.hits.count("/tick") == ticks                              # nothing of the job keeps running in the window
    assert "local site" in browser.render(a.url + "/", block_resources=False).html
    assert len(browser._ctx.pages) == 1


def test_service_workers_are_not_registered_in_the_profile(sites, opened, tmp_path):
    a, _ = sites
    browser = opened(tmp_path / "profile", a.host)
    result = browser.render(a.url + "/sw")
    assert "sw page" in result.html and "not registered" in result.html
    assert "/sw.js" not in a.hits                                      # the worker script was never fetched
    assert browser._ctx.service_workers == []


def test_a_websocket_to_a_blocked_address_is_refused_and_an_allowed_one_connects(sites, opened, tmp_path):
    a, b = sites
    browser = opened(tmp_path / "profile", a.host)                     # only site a is exempt
    result = browser.render(a.url + "/ws")
    assert "ws page" in result.html and "far closed" in result.html    # the page saw its socket refused
    assert b.hits == []                                                # no handshake reached the blocked address
    assert "/socket" in a.hits                                         # the allowed one was really sent


def test_a_page_that_ends_on_another_host_or_port_is_off_site_redirect(sites, opened, tmp_path):
    a, b = sites
    port = a.server_address[1]
    by_name = f"http://localhost:{port}"
    browser = opened(tmp_path / "profile", a.host, f"localhost:{port}", b.host)        # all three pass the guard

    with pytest.raises(RenderError) as e:                              # 127.0.0.1 → localhost: another host
        browser.render(f"{a.url}/go?to={by_name}/titled")
    assert e.value.code == "off_site_redirect"
    assert e.value.evidence == {"url": f"{a.url}/go?to={by_name}/titled", "final_url": f"{by_name}/titled"}
    assert f"127.0.0.1:{port}" in e.value.message and f"localhost:{port}" in e.value.message
    assert "Titled" not in e.value.message + json.dumps(e.value.evidence)      # nothing of the other page is returned
    assert len(browser._ctx.pages) == 1

    with pytest.raises(RenderError) as e:                              # the same host on another port
        browser.render(f"{a.url}/go?to={b.url}/titled")
    assert e.value.code == "off_site_redirect" and e.value.evidence["final_url"] == f"{b.url}/titled"

    with pytest.raises(RenderError) as e:                              # a script that leaves is no different
        browser.render(a.url + "/away")
    assert e.value.code == "off_site_redirect" and e.value.evidence["final_url"] == b.url + "/"

    stay = browser.render(f"{a.url}/go?to={a.url}/titled")             # a redirect within the site is a result
    assert "<h1>titled</h1>" in stay.html and stay.final_url == a.url + "/titled"


def test_the_loop_reports_an_off_site_redirect_and_sends_no_html(sites, opened, tmp_path):
    a, b = sites
    server = FakeRunnerServer().paired()
    server.add_job(render_job(url=f"{a.url}/go?to={b.url}/titled"))
    browser = opened(tmp_path / "profile", a.host, b.host)
    loop.run_once(AgentClient(BASE_URL, TOKEN, http=server.http()), browser, heartbeat_s=0.2)
    job = server.jobs["job1"]
    assert job["status"] == "failed" and job["result"] is None and server.bodies("/complete") == []
    assert job["error"]["code"] == "off_site_redirect" and job["error"]["step"] == "goto"
    assert job["error"]["evidence"] == {"url": f"{a.url}/go?to={b.url}/titled", "final_url": f"{b.url}/titled"}
    assert "titled</h1>" not in json.dumps(server.calls)


def test_failure_evidence_has_the_title_of_a_page_that_loaded(sites, opened, tmp_path, monkeypatch):
    a, _ = sites
    browser = opened(tmp_path / "profile", a.host)
    monkeypatch.setattr(wire, "MAX_HTML_BYTES", 10)
    with pytest.raises(RenderError) as e:
        wire.to_wire(browser.render(a.url + "/titled"))
    assert e.value.code == "result_too_large"
    assert e.value.evidence == {"url": a.url + "/titled", "title": "Titled & loaded"}


def test_every_job_runs_in_the_one_runner_tab_and_leaves_it_idle(sites, opened, tmp_path):
    """Opening a tab brings Chrome to the front on macOS, so jobs reuse the window's own tab: no tab is opened for a
    job, what a job registered on the tab is removed with it, and the tab is left on the idle page."""
    a, _ = sites
    browser = opened(tmp_path / "profile", a.host)
    browser.start()
    [tab] = browser._ctx.pages
    opened_tabs = []
    browser._submit(lambda: browser._ctx.on("page", lambda p: opened_tabs.append(p)), 10, "x", "x")
    for _ in range(3):
        assert "local site" in browser.render(a.url + "/", block_resources=False).html
        assert browser._ctx.pages == [tab]
    assert opened_tabs == []
    assert browser._submit(lambda: tab.title(), 10, "x", "x") == "scraper0 runner · idle"
    hits = len(a.hits)
    time.sleep(0.3)
    assert len(a.hits) == hits                                         # nothing of the last job runs on in the tab
    routes = browser._submit(lambda: len(getattr(tab._impl_obj, "_routes", [])), 10, "x", "x")
    assert routes == 0                                                 # each job's route went with it


def test_a_closed_runner_tab_is_replaced_by_the_next_job(sites, opened, tmp_path):
    a, _ = sites
    browser = opened(tmp_path / "profile", a.host)
    browser.start()
    [tab] = browser._ctx.pages
    browser._submit(lambda: browser._ctx.new_page(), 10, "x", "x")     # the person keeps one tab of their own open
    browser._submit(lambda: tab.close(), 10, "x", "x")                 # …and closes the runner tab
    assert "local site" in browser.render(a.url + "/", block_resources=False).html
    assert "local site" in browser.render(a.url + "/", block_resources=False).html
    assert len(browser._ctx.pages) == 2                                # theirs and one new runner tab, reused
