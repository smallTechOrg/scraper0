"""The Phase 5 engine in a real headless Chromium (spec/local-runner.md P5.3, P5.6, P5.7, P5.9): `type` into a
contenteditable (newlines, `clear`, `check_text`, `dismiss`), the local commit order around `on_commit`, a dry run,
`verify` after the click, `on_failure`, click `all`, `pick`, the `datetime` step and field in two zones, and an
image `upload` through an injected download hook.

Every test runs `ActionRunner.run_in_context` in a persistent context on a temporary profile, against small pages
served by http.server on 127.0.0.1 (run with `-m browser`); the run's `allowed` admits only that local server.
Nothing here contacts a real site."""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from scraper0.core import action_plans as ap
from scraper0.core.plans import PlanError

pytestmark = pytest.mark.browser

COOKIE = "zq_at"
COOKIE_VALUE = "s3ss10nv4lu3" * 3
SAFETY = {"session_cookie": COOKIE, "same_site": "domain", "rate_limit_statuses": [429, 999],
          "url_rules": [{"kind": "captcha", "segment_contains": "captcha"},
                        {"kind": "checkpoint", "first_segment": ["checkpoint"]}],
          "markers": {"captcha": ["iframe[src*='captcha' i]"]}, "http_error": "continue"}
PACE = {"min_ms": 500, "max_ms": 600}
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")

EDITOR_JS = """
const ed = document.getElementById('ed'), lb = document.getElementById('lb');
window.picked = 0;
function lastWord() { const t = ed.innerText.replace(/\\u00a0/g, ' '); return t.split(/\\s/).pop(); }
ed.addEventListener('input', () => { lb.style.display = lastWord().startsWith('@') ? 'block' : 'none'; });
ed.addEventListener('keydown', e => {
  if (DROP && e.key === 'q') { e.preventDefault(); return; }
  if (lb.style.display !== 'block') return;
  if (e.key === 'Enter') {            // a typeahead picks its suggestion on Enter
    e.preventDefault(); window.picked += 1;
    document.execCommand('insertText', false, 'Mention Person ');
    lb.style.display = 'none'; fetch('/api/picked');
  } else if (e.key === 'Escape') { e.preventDefault(); lb.style.display = 'none'; }
});
"""

ROWS_HTML = """
<main><ul aria-label="Scheduled posts">
 <li role="listitem" data-urn="urn:li:share:1"><div data-testid="post-text">Our new product launches today with a
   long description …see more</div><p>Scheduled for Wed, Jan 6, 2027 at 10:00 AM</p><p>Created by Asha</p>
   <img alt="post image" src="data:,"></li>
 <li role="listitem" data-urn="urn:li:share:2"><div data-testid="post-text">Second post</div>
   <p>Scheduled for Jan 7 at 9:15 PM</p></li>
 <li role="listitem"><div data-testid="post-text">a row without an id is dropped</div></li>
</ul></main>
"""


class Site:
    """Small pages on 127.0.0.1; every hit is recorded."""

    def __init__(self):
        self.hits: list[str] = []
        site = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                site.hits.append(self.path)
                path = urlsplit(self.path).path
                status, ctype = 200, "text/html; charset=utf-8"
                if path == "/api/throttled":
                    status, ctype, body = 429, "application/json", "{}"
                elif path.startswith("/api/"):
                    ctype, body = "application/json", "{}"
                else:
                    body = site.page(path)
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def api(self, name: str, wait_s: float = 0.0) -> int:
        """How many times /api/<name> was hit (waiting up to wait_s for the first)."""
        end = time.monotonic() + wait_s
        while True:
            n = sum(1 for p in self.hits if p == f"/api/{name}")
            if n or time.monotonic() >= end:
                return n
            time.sleep(0.05)

    def page(self, path: str) -> str:
        if path in ("/editor", "/editor-drop"):
            drop = "true" if path == "/editor-drop" else "false"
            return ("<html><head><title>Editor</title></head><body><main>"
                    "<div id='ed' contenteditable='true' role='textbox' aria-label='Text editor'>OLD text</div>"
                    "<div id='lb' role='listbox' style='display:none'><div role='option'>Mention Person</div></div>"
                    f"</main><script>const DROP = {drop};{EDITOR_JS}</script></body></html>")
        if path in ("/commit", "/bg429"):
            bg = "<script>fetch('/api/throttled').catch(() => null);</script>" if path == "/bg429" else ""
            return ("<html><head><title>Composer</title></head><body><main>"
                    "<div role='dialog'><p class='author'>Posting as SmallTech Test</p>"
                    "<div role='textbox' contenteditable='true'>Hello there</div>"
                    "<p class='when'>Scheduled for Jan 6, 2027 at 10:00 AM</p>"
                    "<button id='go' onclick=\"fetch('/api/clicked');"
                    "document.getElementById('done').style.display='block'\">Schedule</button>"
                    "<button id='cancel' onclick=\"fetch('/api/discarded')\">Cancel</button></div>"
                    "<div id='done' style='display:none'>Post scheduled</div>"
                    f"</main>{bg}</body></html>")
        if path == "/list":
            return f"<html><head><title>Scheduled</title></head><body>{ROWS_HTML}</body></html>"
        if path == "/toggles":
            buttons = "".join(f"<p id='t{i}'>text {i} <button class='more' onclick=\"fetch('/api/more{i}');"
                              "this.remove()\">see more</button></p>" for i in range(5))
            return ("<html><head><title>Toggles</title></head><body><main>"
                    "<a href='/elsewhere'><button class='more' onclick=\"fetch('/api/link')\">see more</button></a>"
                    f"{buttons}<button class='more' style='display:none' onclick=\"fetch('/api/hidden')\">see more"
                    "</button></main></body></html>")
        if path == "/form":
            return ("<html><head><title>Scheduler</title></head><body><main>"
                    "<label>Date <input aria-label='Date' id='d'></label>"
                    "<label>Time <input aria-label='Time' id='t'></label>"
                    "<p id='shown'></p>"
                    "<button id='show' onclick=\"document.getElementById('shown').innerText="
                    "'Scheduled for ' + document.getElementById('d').value + ' ' + document.getElementById('t').value\">"
                    "Next</button></main></body></html>")
        if path == "/upload":
            return ("<html><head><title>Upload</title></head><body><main>"
                    "<input type='file' id='f' onchange=\"const f = this.files[0];"
                    "fetch('/api/file?name=' + encodeURIComponent(f.name) + '&size=' + f.size)\"></main></body></html>")
        return (f"<html><head><title>Page {path}</title></head><body><main><h1>Hello</h1>"
                "<p id='ok'>ok</p></main></body></html>")

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def site():
    s = Site()
    yield s
    s.close()


@pytest.fixture
def context(tmp_path):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(tmp_path / "profile"), headless=True,
                                                    viewport={"width": 1000, "height": 800})
        try:
            yield ctx
        finally:
            ctx.close()


def only(site):
    return lambda url: url.startswith(site.base + "/")


def signed_in(context, site) -> None:
    context.add_cookies([{"name": COOKIE, "value": COOKIE_VALUE, "url": site.base}])


def goto(sid: str, path: str, **kw) -> dict:
    return {"id": sid, "type": "browser", "do": "goto", "url": "{site.base_url}" + path,
            "wait_until": "domcontentloaded", **kw}


def lookup(steps, output=None, inputs=None, **over) -> dict:
    p = {"plan_version": 1, "kind": "action", "mode": "lookup", "pace": dict(PACE),
         "inputs": inputs or {"text": {"type": "string"}}, "steps": steps,
         "output": output or {"loads": {"from": "usage.page_loads", "type": "int"}}}
    p.update(over)
    return p


def write(steps, output=None, inputs=None, **over) -> dict:
    p = lookup(steps, output, inputs, **over)
    p["mode"] = "write"
    return p


def runner(p, site, input=None, **kw) -> ap.ActionRunner:
    kw.setdefault("pace_scale", 0.01)
    return ap.ActionRunner(p, input or {}, site={"base_url": site.base}, login="report", **kw)


TYPE_ED = {"id": "type", "type": "browser", "do": "type", "value": "{input.text}",
           "target": [{"css": "[contenteditable='true'][role='textbox']"}], "delay_ms": [10, 20]}
READ_ED = {"id": "read", "type": "extract", "target": {"css": "#ed"},
           "fields": {"text": {"text": True, "whitespace": "lines"}}}


# ------------------------------------------------------------------ type

def test_type_into_a_contenteditable_with_newlines_clears_and_checks(site, context):
    p = lookup([goto("open", "/editor"), TYPE_ED, READ_ED], output={"text": {"from": "vars.read.text"}})
    r = runner(p, site, {"text": "Hello world\nsecond line\n\nfourth"})
    out = r.run_in_context(context, only(site))
    assert out["text"] == "Hello world\nsecond line\nfourth"          # OLD text cleared; lines kept
    assert "OLD" not in out["text"]


def test_type_with_clear_false_appends_after_the_existing_text(site, context):
    st = dict(TYPE_ED, clear=False, check_text=False, value="\n\n{input.text}")
    p = lookup([goto("open", "/editor"), st, READ_ED], output={"text": {"from": "vars.read.text"}})
    out = runner(p, site, {"text": "https://example.com/x"}).run_in_context(context, only(site))
    assert out["text"] == "OLD text\nhttps://example.com/x"


def test_check_text_fails_on_an_editor_that_drops_a_character(site, context):
    p = lookup([goto("open", "/editor-drop"), TYPE_ED, READ_ED], output={"text": {"from": "vars.read.text"}})
    with pytest.raises(PlanError, match="the field does not hold the typed text"):
        runner(p, site, {"text": "a quick note"}).run_in_context(context, only(site))
    # the same text without the dropped letter goes through
    out = runner(p, site, {"text": "a fine note"}).run_in_context(context, only(site))
    assert out["text"] == "a fine note"


def test_dismiss_never_picks_a_typeahead_suggestion(site, context):
    p = lookup([goto("open", "/editor"), dict(TYPE_ED, dismiss="[role='listbox']"), READ_ED],
               output={"text": {"from": "vars.read.text"}})
    out = runner(p, site, {"text": "Hi @ann\nnext line @bob"}).run_in_context(context, only(site))
    assert out["text"] == "Hi @ann\nnext line @bob"
    assert site.api("picked", 0.3) == 0
    # control: without dismiss, the page's typeahead picks a suggestion on Enter
    q = lookup([goto("open", "/editor"), dict(TYPE_ED, check_text=False), READ_ED],
               output={"text": {"from": "vars.read.text"}})
    out = runner(q, site, {"text": "Hi @ann\nnext"}).run_in_context(context, only(site))
    assert "Mention Person" in out["text"]
    assert site.api("picked", 2.0) == 1


def test_type_newline_shift_enter_and_a_datetime_value(site, context):
    p = lookup([goto("open", "/form"),
                {"id": "when", "type": "datetime", "from": "{input.at}",
                 "formats": {"date": "MM/DD/YYYY", "time": "h:mm A"}},
                {"id": "date", "type": "browser", "do": "type", "value": "{vars.when.date}",
                 "target": [{"label": "Date"}], "delay_ms": [10, 10]},
                {"id": "time", "type": "browser", "do": "type", "value": "{vars.when.time}",
                 "target": [{"label": "Time"}], "delay_ms": [10, 10], "newline": "shift_enter"},
                {"id": "next", "type": "browser", "do": "click", "target": {"css": "#show"}},
                {"id": "read", "type": "extract", "target": {"css": "main"},
                 "fields": {"shown": {"css": "#shown"},
                            "at": {"css": "#shown", "datetime": {"formats": ["MM/DD/YYYY h:mm A"],
                                                                 "regex": "Scheduled for (.+)"}}}}],
               inputs={"at": {"type": "string"}},
               output={"shown": {"from": "vars.read.shown"}, "at": {"from": "vars.read.at"},
                       "iso": {"from": "vars.when.iso"}})
    out = runner(p, site, {"at": "2027-01-06T04:30:00Z"}, local_tz="Asia/Kolkata").run_in_context(context, only(site))
    assert out["shown"] == "Scheduled for 01/06/2027 10:00 AM"
    assert out["at"] == out["iso"] == "2027-01-06T10:00:00+05:30"
    out = runner(p, site, {"at": "2027-01-06T04:30:00Z"}, local_tz="America/New_York").run_in_context(
        context, only(site))
    assert out["shown"] == "Scheduled for 01/05/2027 11:30 PM"
    assert out["at"] == out["iso"] == "2027-01-05T23:30:00-05:00"


# ------------------------------------------------------------------ the commit order (P5.6)

COMMIT = {"id": "commit", "type": "browser", "do": "click", "commit": True,
          "target": [{"css": "#missing"}, {"role": "button", "name": "Schedule"}]}
VERIFY_OK = {"id": "verify", "type": "verify", "steps": [
    {"id": "seen", "type": "browser", "do": "wait_for", "target": {"text": "Post scheduled"}, "timeout_ms": 3000}]}


def test_on_commit_is_called_after_the_target_is_found_and_before_the_click(site, context):
    events = []
    r = None

    def on_commit():
        # the target was found (the page is open), nothing was clicked yet, stats.committed is not set yet
        events.append(("on_commit", site.api("clicked"), r.stats.committed, r.committed_click))
    p = write([goto("open", "/commit"), COMMIT, {"id": "rest", "type": "pace"}, VERIFY_OK],
              output={"ok": {"value": True, "type": "bool"}})
    r = runner(p, site, on_commit=on_commit)
    assert r.run_in_context(context, only(site)) == {"ok": True}
    assert events == [("on_commit", 0, False, False)]
    assert site.api("clicked", 2.0) == 1
    assert r.committed_click is True and r.stats.committed is True
    assert r.stats.targets.get("commit") == 1                     # the second alternative matched


def test_a_missing_commit_target_fails_cleanly_without_on_commit(site, context):
    calls = []
    p = write([goto("open", "/a/"), dict(COMMIT, target={"css": "#go"}, timeout_ms=500)])
    r = runner(p, site, on_commit=lambda: calls.append(1))
    with pytest.raises(PlanError, match="step commit: no element matched"):
        r.run_in_context(context, only(site))
    assert calls == [] and r.committed_click is False and r.stats.committed is False


def test_on_commit_raising_means_nothing_was_clicked(site, context):
    def refuse():
        raise ap.LocalStop("commit_unconfirmed", "the server did not confirm the commit step; nothing was clicked")
    p = write([goto("open", "/commit"), COMMIT, VERIFY_OK])
    r = runner(p, site, on_commit=refuse)
    with pytest.raises(ap.LocalStop) as ei:
        r.run_in_context(context, only(site))
    assert ei.value.code == "commit_unconfirmed" and ei.value.step == "commit"
    assert r.committed_click is False and r.stats.committed is False
    assert site.api("clicked", 0.5) == 0


def test_on_commit_raising_a_plain_error_still_clicks_nothing(site, context):
    def boom():
        raise RuntimeError("network down")
    r = runner(write([goto("open", "/commit"), COMMIT]), site, on_commit=boom)
    with pytest.raises(RuntimeError):
        r.run_in_context(context, only(site))
    assert r.committed_click is False and site.api("clicked", 0.5) == 0


def test_a_latch_set_before_the_commit_step_stops_without_on_commit(site, context):
    signed_in(context, site)
    calls = []
    p = write([goto("open", "/bg429"), {"id": "settle", "type": "browser", "do": "wait", "ms": 800}, COMMIT],
              safety=SAFETY)
    r = runner(p, site, on_commit=lambda: calls.append(1))
    with pytest.raises(ap.LocalStop) as ei:
        r.run_in_context(context, only(site))
    assert ei.value.code == "site_rate_limited"
    assert calls == [] and r.committed_click is False
    assert site.api("clicked", 0.3) == 0


def test_a_cancel_after_the_click_is_ignored_and_verify_still_runs(site, context):
    r = None

    def on_commit():
        r.cancelled = True                     # the cancel lands at the handshake; the click goes on
    p = write([goto("open", "/commit"), COMMIT, {"id": "rest", "type": "pace"}, VERIFY_OK],
              output={"ok": {"value": True, "type": "bool"}})
    r = runner(p, site, on_commit=on_commit)
    assert r.run_in_context(context, only(site)) == {"ok": True}
    assert r.stats.outcomes["verify"] == "ok" and site.api("clicked", 2.0) == 1


def test_verify_failing_after_the_click_is_verify_failed_with_committed_click(site, context):
    p = write([goto("open", "/commit"), COMMIT, {"id": "verify", "type": "verify", "steps": [
        {"id": "listed", "type": "browser", "do": "wait_for", "target": {"text": "Never there"}, "timeout_ms": 600,
         "message": "the post was submitted but is not in the scheduled list"}]}])
    r = runner(p, site, on_commit=lambda: None)
    with pytest.raises(ap.LocalStop) as ei:
        r.run_in_context(context, only(site))
    assert isinstance(ei.value, PlanError)
    assert ei.value.code == "verify_failed" and ei.value.step == "listed"
    assert "the post was submitted but is not in the scheduled list" in ei.value.message
    assert r.committed_click is True and r.stats.committed is True
    assert site.api("clicked", 2.0) == 1


@pytest.mark.parametrize("check", [
    {"id": "still_admin", "type": "expect", "code": "not_page_admin", "timeout_ms": 300, "visible": {"css": "#nope"},
     "message": "the scheduled list did not show up"},
    {"id": "still_admin", "type": "pick", "code": "identity_mismatch", "from": "vars.none", "required": True,
     "where": {"x": "y"}, "message": "the scheduled list did not show up"}])
def test_a_plan_stop_code_inside_verify_is_verify_failed(site, context, check):
    p = write([goto("open", "/commit"), COMMIT,
               {"id": "verify", "type": "verify", "steps": [
                   {"id": "none", "type": "extract", "target": {"css": "main"}, "each": "li.none",
                    "fields": {"x": {"text": True}}}, check]}])
    r = runner(p, site, on_commit=lambda: None)
    with pytest.raises(ap.LocalStop) as ei:
        r.run_in_context(context, only(site))
    assert ei.value.code == "verify_failed" and ei.value.step == "still_admin"
    assert "the scheduled list did not show up" in ei.value.message
    assert r.committed_click is True and site.api("clicked", 2.0) == 1
    # before the click the same check keeps its own code
    q = write([goto("open", "/commit"), check, COMMIT])
    with pytest.raises(ap.LocalStop) as ei:
        runner(q, site, on_commit=lambda: None).run_in_context(context, only(site))
    assert ei.value.code == check["code"]


def test_verify_is_skipped_when_the_commit_step_was_skipped_by_its_when(site, context):
    never = {"id": "verify", "type": "verify", "steps": [
        {"id": "listed", "type": "browser", "do": "wait_for", "target": {"text": "Never there"}, "timeout_ms": 300}]}
    p = write([goto("open", "/commit"), dict(COMMIT, when={"input": "text"}), {"id": "rest", "type": "pace"}, never],
              output={"absent": {"value": True, "type": "bool"}})
    calls = []
    r = runner(p, site, {}, on_commit=lambda: calls.append(1))
    assert r.run_in_context(context, only(site)) == {"absent": True}
    assert r.stats.outcomes["commit"] == "skipped" and r.stats.outcomes["verify"] == "skipped"
    assert calls == [] and r.committed_click is False and site.api("clicked", 0.3) == 0
    # with the commit step run, the same verify runs (and fails here)
    with pytest.raises(ap.LocalStop) as ei:
        runner(p, site, {"text": "go"}, on_commit=lambda: None).run_in_context(context, only(site))
    assert ei.value.code == "verify_failed"


def test_verify_with_pick_after_the_click(site, context):
    """verify re-reads a list and picks the new row (prefix + same_minute); absent and max_rows refusals."""
    rows = {"id": "posts", "type": "extract", "target": {"css": "main"}, "each": "[role='listitem']", "max": 100,
            "fields": {"post_id": {"css": "[data-urn]", "attr": "data-urn"},
                       "text": {"css": "[data-testid='post-text']", "whitespace": "collapse",
                                "drop_re": "(?:…|\\.\\.\\.)\\s*see more\\s*$"},
                       "at": {"datetime": {"formats": ["ddd, MMM D, YYYY [at] h:mm A", "MMM D [at] h:mm A"],
                                           "regex": "Scheduled for (.+)"}}}}

    def plan_with(pick):
        return write([goto("open", "/commit"), COMMIT, {"id": "verify", "type": "verify", "steps": [
            goto("relist", "/list"), rows, pick]}],
            inputs={"text": {"type": "string"}, "at": {"type": "string"}},
            output={"post_id": {"from": "vars.mine.row.post_id"}, "at": {"from": "vars.mine.row.at"}})
    mine = {"id": "mine", "type": "pick", "from": "vars.posts", "required": True,
            "where": {"text": "{input.text}", "at": "{input.at}"}, "match": {"text": "prefix", "at": "same_minute"}}
    given = {"text": "Our new product launches today with a long description and an ending", "at": "2027-01-06T04:30:00Z"}
    out = runner(plan_with(mine), site, given, local_tz="Asia/Kolkata", on_commit=lambda: None).run_in_context(
        context, only(site))
    assert out == {"post_id": "urn:li:share:1", "at": "2027-01-06T10:00:00+05:30"}
    gone = {"id": "gone", "type": "pick", "from": "vars.posts", "absent": True, "where": {"post_id": "urn:li:share:2"},
            "message": "the delete was submitted but the post is still listed"}
    with pytest.raises(ap.LocalStop) as ei:
        runner(plan_with(gone), site, given, on_commit=lambda: None).run_in_context(context, only(site))
    assert ei.value.code == "verify_failed" and "still listed" in ei.value.message
    cut = {"id": "cut", "type": "pick", "from": "vars.posts", "max_rows": 2, "where": {"post_id": "urn:li:share:9"}}
    with pytest.raises(ap.LocalStop, match="the list was cut at 2 rows"):
        runner(plan_with(cut), site, given, on_commit=lambda: None).run_in_context(context, only(site))


# ------------------------------------------------------------------ dry run (P5.7)

DRY = {"show": {"target": {"css": "[role='dialog']"},
                "fields": {"identity": {"css": ".author"}, "text": {"css": "[role='textbox']", "max_chars": 500},
                           "scheduled": {"css": ".when"}, "nothing": {"css": ".absent", "required": True}}},
       "discard": [{"id": "esc", "type": "browser", "do": "press", "key": "Escape"},
                   {"id": "cancel", "type": "browser", "do": "click", "target": {"css": "#cancel"}},
                   {"id": "maybe", "type": "browser", "do": "click", "optional": True, "timeout_ms": 300,
                    "target": {"css": "#not-there"}}]}


def test_a_dry_run_reads_show_runs_discard_and_never_commits(site, context):
    commits, failures = [], []
    p = write([goto("open", "/commit"),
               {"id": "info", "type": "extract", "target": {"css": "main"}, "fields": {"who": {"css": ".author"}}},
               COMMIT, VERIFY_OK],
              output={"who": {"from": "vars.info.who"}, "post_id": {"from": "vars.mine.row.post_id",
                                                                    "required": True}},
              dry_run=DRY)

    def on_failure(page, sid, code):
        failures.append((sid, code, page.is_closed(), page.url))
        return {"step": sid, "code": code}
    r = runner(p, site, dry_run=True, on_commit=lambda: commits.append(1), on_failure=on_failure)
    out = r.run_in_context(context, only(site))
    assert out["dry_run"] is True and out["stopped_at"] == "commit"
    assert out["would_commit"] == 'clicks button "Schedule"'
    assert out["shown"] == {"identity": "Posting as SmallTech Test", "text": "Hello there",
                            "scheduled": "Scheduled for Jan 6, 2027 at 10:00 AM", "nothing": None}
    assert out["discarded"] is True
    assert out["output_so_far"] == {"who": "Posting as SmallTech Test", "post_id": None}
    assert commits == [] and r.committed_click is False and r.stats.committed is False
    assert site.api("discarded", 2.0) == 1 and site.api("clicked", 0.3) == 0
    assert failures == [("commit", "dry_run", False, site.base + "/commit")]
    assert r.capture == {"step": "commit", "code": "dry_run"}


def test_a_dry_run_whose_discard_fails_says_so(site, context):
    dr = {"discard": [{"id": "cancel", "type": "browser", "do": "click", "target": {"css": "#nope"},
                       "timeout_ms": 300}]}
    p = write([goto("open", "/commit"), COMMIT], dry_run=dr)
    out = runner(p, site, dry_run=True).run_in_context(context, only(site))
    assert out["discarded"] is False and out["shown"] == {} and out["stopped_at"] == "commit"


def test_a_dry_run_whose_commit_step_is_skipped_ends_with_the_plan_output(site, context):
    p = write([goto("open", "/commit"), dict(COMMIT, when={"input": "text"}),
               dict(VERIFY_OK, when={"input": "text"})],
              output={"absent": {"value": True, "type": "bool"}}, dry_run=DRY)
    calls = []
    out = runner(p, site, {}, dry_run=True, on_failure=lambda *a: calls.append(a)).run_in_context(context, only(site))
    assert out == {"dry_run": True, "stopped_at": None, "would_commit": 'clicks button "Schedule"',
                   "shown": {}, "discarded": False, "output_so_far": {"absent": True}}
    assert calls == []


# ------------------------------------------------------------------ on_failure (P5.9)

def test_on_failure_is_called_once_with_the_page_before_the_tab_closes(site, context):
    seen = []

    def on_failure(page, sid, code):
        seen.append({"sid": sid, "code": code, "closed": page.is_closed(), "title": page.title()})
        return {"ok": 1}
    p = write([goto("open", "/a/"), {"id": "check", "type": "expect", "code": "not_page_admin", "timeout_ms": 300,
                                     "visible": {"css": "#create"}, "message": "not an admin"}, COMMIT])
    r = runner(p, site, on_failure=on_failure)
    with pytest.raises(ap.LocalStop) as ei:
        r.run_in_context(context, only(site))
    assert ei.value.code == "not_page_admin" and ei.value.step == "check" and ei.value.message == "not an admin"
    assert ei.value.evidence["url"] == site.base + "/a/"
    assert seen == [{"sid": "check", "code": "not_page_admin", "closed": False, "title": "Page /a/"}]
    assert r.capture == {"ok": 1} and r.failure["code"] == "not_page_admin"


def test_on_failure_errors_are_swallowed_and_plain_failures_are_plan_failed(site, context):
    def broken(page, sid, code):
        raise RuntimeError("capture broke")
    p = lookup([goto("open", "/a/"), {"id": "need", "type": "extract", "target": {"css": "main"},
                                      "fields": {"x": {"css": "#nothing", "required": True}}}])
    r = runner(p, site, on_failure=broken)
    with pytest.raises(PlanError, match="could not read x"):
        r.run_in_context(context, only(site))
    assert r.capture is None and r.failure["code"] == "plan_failed" and r.failure["step"] == "need"


def test_on_failure_is_not_called_before_the_first_page_load(site, context):
    calls = []
    p = lookup([{"id": "open", "type": "browser", "do": "goto", "url": "http://10.255.255.1/x"}])
    r = runner(p, site, on_failure=lambda *a: calls.append(a))
    with pytest.raises(PlanError):
        r.run_in_context(context, only(site))
    assert calls == []


# ------------------------------------------------------------------ click all

def test_click_all_clicks_visible_matches_in_order_up_to_max_never_a_link(site, context):
    p = lookup([goto("open", "/toggles"),
                {"id": "expand", "type": "browser", "do": "click", "all": True, "max": 3,
                 "target": [{"css": "button.nothing"}, {"role": "button", "name": "see more"}]}],
               output={"expands": {"from": "usage.expands", "type": "int"}})
    r = runner(p, site)
    assert r.run_in_context(context, only(site)) == {"expands": 3}
    time.sleep(0.3)
    assert [h for h in site.hits if h.startswith("/api/")] == ["/api/more0", "/api/more1", "/api/more2"]
    # zero matches is not a failure
    q = lookup([goto("open", "/a/"), {"id": "expand", "type": "browser", "do": "click", "all": True,
                                      "target": {"css": "button.more"}}],
               output={"expands": {"from": "usage.expands", "type": "int"}})
    assert runner(q, site).run_in_context(context, only(site)) == {"expands": 0}


# ------------------------------------------------------------------ extract additions on a real page

@pytest.mark.parametrize("tz,first,second", [
    ("Asia/Kolkata", "2027-01-06T10:00:00+05:30", "+05:30"),
    ("America/New_York", "2027-01-06T10:00:00-05:00", "-05:00")])
def test_each_with_datetime_kinds_drop_re_and_a_max_input(site, context, tz, first, second):
    p = lookup([goto("open", "/list"),
                {"id": "posts", "type": "extract", "target": {"css": "main"}, "each": "[role='listitem']",
                 "max": "{input.n}",
                 "fields": {"post_id": {"css": ["[data-urn]", "[componentkey]"], "attr": "data-urn", "required": True},
                            "text": {"css": "[data-testid='post-text']", "whitespace": "collapse",
                                     "drop_re": "(?:…|\\.\\.\\.)\\s*see more\\s*$"},
                            "scheduled_text": {"regex": "(Scheduled for [^\\n]+)"},
                            "at": {"datetime": {"formats": ["ddd, MMM D, YYYY [at] h:mm A", "MMM D [at] h:mm A"],
                                                "regex": "Scheduled for (.+)"}},
                            "author": {"regex": "Created by ([^\\n]+)"},
                            "media": {"kinds": [{"kind": "image", "css": "img[alt*='image' i]"},
                                                {"kind": "video", "css": "video"}], "default": "none"}}}],
               inputs={"n": {"type": "integer", "default": 50}},
               output={"posts": {"from": "vars.posts", "type": "list", "default": []},
                       "count": {"from": "vars.posts", "type": "count"}})
    out = runner(p, site, {"n": 500}, local_tz=tz).run_in_context(context, only(site))
    assert out["count"] == 2                                     # the row without an id is dropped
    a, b = out["posts"]
    assert a["post_id"] == "urn:li:share:1" and a["media"] == "image" and a["author"] == "Asha"
    assert a["text"] == "Our new product launches today with a long description"
    assert a["scheduled_text"] == "Scheduled for Wed, Jan 6, 2027 at 10:00 AM"
    assert a["at"] == first
    assert b["media"] == "none" and b["author"] is None and b["at"].endswith(second)
    assert "T21:15:00" in b["at"]
    out = runner(p, site, {"n": 1}, local_tz=tz).run_in_context(context, only(site))
    assert out["count"] == 1


REGEX_HTML_PAGE = "/a/"        # <main><h1>Hello</h1><p id='ok'>ok</p></main>


def test_regex_beside_css_keeps_its_old_meaning_below_level_3(site, context):
    """Before level 3 a field's regex reads the page text, ahead of css/page (backward compatible)."""
    fields = {"by_css": {"css": "#ok", "regex": "(Hel+o)"}, "by_page": {"page": "url", "regex": "(Hel+o)"}}
    p = lookup([goto("open", REGEX_HTML_PAGE), {"id": "x", "type": "extract", "target": {"css": "main"},
                                                 "fields": fields}],
               output={"css": {"from": "vars.x.by_css"}, "page": {"from": "vars.x.by_page"}})
    assert ap.plan_level(p) == 2                                 # pace and a `page` field: a Phase 3 plan
    assert runner(p, site).run_in_context(context, only(site)) == {"css": "Hello", "page": "Hello"}


def test_regex_beside_css_applies_to_what_was_read_at_level_3(site, context):
    fields = {"by_css": {"css": "#ok", "regex": "(Hel+o)"}, "by_page": {"page": "url", "regex": r"/(a)/$"},
              "ok": {"css": "#ok", "regex": "(o)k"}}
    p = lookup([goto("open", REGEX_HTML_PAGE), {"id": "x", "type": "extract", "target": {"css": "main"},
                                                 "fields": fields}],
               output={"css": {"from": "vars.x.by_css"}, "page": {"from": "vars.x.by_page"},
                       "ok": {"from": "vars.x.ok"}, "n": {"from": "vars.x", "type": "count"}})
    assert ap.plan_level(p) == 3                                 # the output count makes it level 3
    out = runner(p, site).run_in_context(context, only(site))
    assert (out["css"], out["page"], out["ok"]) == (None, "a", "o")


# ------------------------------------------------------------------ upload of an image (P5.3)

UPLOAD = {"id": "attach", "type": "browser", "do": "upload", "target": {"css": "input[type='file']"},
          "file": {"url": "{input.image_url}", "kind": "image"}}


def _hook(tmp_path, body: bytes, ctype: str | None, made: list, caps: list | None = None):
    def download(url, max_bytes=None):
        if caps is not None:
            caps.append(max_bytes)
        path = tmp_path / f"img{len(made)}.png"
        path.write_bytes(body)
        made.append(str(path))
        return (str(path), ctype) if ctype is not None else str(path)
    return download


def test_upload_of_a_png_through_an_injected_download_hook(site, context, tmp_path):
    made: list = []
    p = lookup([goto("open", "/upload"), UPLOAD], inputs={"image_url": {"type": "string"}})
    r = runner(p, site, {"image_url": "https://img.example/a.png"}, download=_hook(tmp_path, PNG, "image/png", made))
    r.run_in_context(context, only(site))
    hit = next((h for h in site.hits if h.startswith("/api/file")), None) or (time.sleep(0.5) or next(
        (h for h in site.hits if h.startswith("/api/file")), None))
    assert hit is not None and f"size={len(PNG)}" in hit
    assert made and not os.path.exists(made[0])                  # the temp file is deleted when the run ends


def test_the_download_hook_is_given_the_steps_max_mb_as_max_bytes(site, context, tmp_path):
    made, caps = [], []
    p = lookup([goto("open", "/upload"), dict(UPLOAD, file=dict(UPLOAD["file"], max_mb=2))],
               inputs={"image_url": {"type": "string"}})
    runner(p, site, {"image_url": "https://img.example/a.png"},
           download=_hook(tmp_path, PNG, "image/png", made, caps)).run_in_context(context, only(site))
    q = lookup([goto("open", "/upload"), UPLOAD], inputs={"image_url": {"type": "string"}})
    runner(q, site, {"image_url": "https://img.example/a.png"},
           download=_hook(tmp_path, PNG, "image/png", made, caps)).run_in_context(context, only(site))
    assert caps == [2 * 1024 * 1024, ap.IMAGE_MAX_MB_DEFAULT * 1024 * 1024]


@pytest.mark.parametrize("body,ctype,match", [
    (b"hello", "text/plain", "served as text/plain"),
    (b"<html>not a png</html>", "image/png", "its bytes are not a JPEG"),
    (b"<html>not a png</html>", None, "its bytes are not a JPEG"),
])
def test_upload_refuses_text_and_a_fake_png(site, context, tmp_path, body, ctype, match):
    made: list = []
    p = lookup([goto("open", "/upload"), UPLOAD], inputs={"image_url": {"type": "string"}})
    r = runner(p, site, {"image_url": "https://img.example/a.png"}, download=_hook(tmp_path, body, ctype, made))
    with pytest.raises(PlanError, match="the image could not be used: .*" + match.split(" ")[0]):
        r.run_in_context(context, only(site))
    assert not any(h.startswith("/api/file") for h in site.hits)
    assert made and not os.path.exists(made[0])


def test_the_engine_module_has_no_ai_path_for_the_new_steps():
    # P5.15: no new step can call AI; only captcha steps are AI steps
    assert ap.AI_STEP_TYPES == {"captcha"}
    assert json.dumps(sorted(ap.STEP_TYPES))
