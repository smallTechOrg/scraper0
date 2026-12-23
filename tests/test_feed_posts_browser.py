"""The `feed_posts` collector in a real headless Chromium (spec/local-runner.md P3.3, roadmap Phase 3 slice K).

Small synthetic pages, written here and served by http.server on 127.0.0.1, shaped like the three card layouts the
collector reads (outermost posts with component keys, URN attributes, role=listitem cards): a lazy column that adds
cards on wheel events, "…more" toggles, and a control menu portal with "Save", "Copy link to post" and "Not
interested" whose copy item calls `navigator.clipboard.writeText` with a same-site post link (even cards) or a short
link (odd cards), through `navigator.clipboard`, a clipboard object cached at load, `execCommand('copy')` or a copy
event, as `?copy=` picks. Every original clipboard path is spied before any page script runs (add_init_script), so
a missed path fails a test instead of reaching the real clipboard. Nothing leaves 127.0.0.1.

The engine's `CollectEnv` (core/action_plans.py, slice P) is used when present; otherwise a stand-in with the same
fields, built here, gives the collector the same services."""
import threading
from dataclasses import dataclass, field
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.parse import urlsplit

import pytest
from test_feed_posts import SEL, TODAY

from scraper0.core import action_plans as ap
from scraper0.core import collectors
from scraper0.core.action_plans import LocalStop
from scraper0.core.collectors import feed_posts as fp

pytestmark = pytest.mark.browser


# ------------------------------------------------------------------ the synthetic site

PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Search</title>
<style>body{margin:0;font:14px sans-serif} [data-testid=lazy-column]{width:600px;margin:0 auto}
.card{border:1px solid #ccc;margin:8px;padding:8px;min-height:140px} [role=menu]{position:fixed;top:40px;left:20px;
background:#fff;border:1px solid #000;padding:4px;z-index:10} [role=menu] div{padding:4px;cursor:pointer} [data-testid=expandable-text-box]{white-space:pre-line}</style>
<script>
window.__clicks = [];
document.addEventListener('click', (e) => {
  const el = e.target.closest('button, [role=menuitem], a, div');
  if (!el) return;
  window.__clicks.push(el.getAttribute('data-testid') || el.getAttribute('aria-label') || (el.innerText || '').trim().slice(0, 40));
}, true);
</script></head><body><main><div data-testid="lazy-column" id="col"></div><div id="end"></div></main>
<script>
const Q = new URLSearchParams(location.search);
const COPY = Q.get('copy') || 'api';
const cachedClipboard = navigator.clipboard;          // taken at load, before any hook
function copyLink(link) {
  if (COPY === 'cached') return cachedClipboard.writeText(link);
  if (COPY === 'cachedwrite') {
    return cachedClipboard.write([new ClipboardItem({ 'text/plain': new Blob([link], { type: 'text/plain' }) })]);
  }
  if (COPY === 'exec') {
    const inp = document.createElement('input');
    inp.value = link; inp.setAttribute('readonly', '');
    inp.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
    document.body.appendChild(inp);
    inp.focus(); inp.select();
    window.__execResult = document.execCommand('copy');
    inp.remove();
    return;
  }
  if (COPY === 'execevent') {
    const h = (e) => { e.clipboardData.setData('text/plain', link); e.preventDefault(); };
    document.addEventListener('copy', h);
    window.__execResult = document.execCommand('copy');
    document.removeEventListener('copy', h);
    return;
  }
  if (COPY === 'event') {          // a copy event with its own DataTransfer, as a browser-started copy carries
    const h = (e) => { e.clipboardData.setData('text/plain', link); e.preventDefault(); };
    document.addEventListener('copy', h);
    const dt = new DataTransfer();
    const ev = new ClipboardEvent('copy', { clipboardData: dt, bubbles: true, cancelable: true });
    document.body.dispatchEvent(ev);
    window.__eventLeft = dt.getData('text/plain');
    window.__eventCancelled = ev.defaultPrevented;
    document.removeEventListener('copy', h);
    return;
  }
  return navigator.clipboard.writeText(link);
}
const layout = Q.get('layout') || 'sdui';
const total = +(Q.get('total') || 12), first = +(Q.get('n') || 4), step = +(Q.get('step') || 4);
const col = document.getElementById('col');
let loaded = 0, loading = false;
const fullText = (i) => 'Post number ' + i + ' about hiring an AI trainer.\nSecond line of post ' + i + '. Reach me at ops' + i + '@example.com';
const shortText = (i) => 'Post number ' + i + ' about hiring an AI trainer.';
const expandBox = (i) => '<div data-testid="expandable-text-box" id="box' + i + '">' + shortText(i)
  + '<button data-testid="expandable-text-button" onclick="expandCard(' + i + ')">…more</button></div>';
window.expandCard = (i) => { document.getElementById('box' + i).textContent = fullText(i); };
const menuBtn = (i) => '<button aria-label="Open control menu for post by Name ' + i + '" onclick="openMenu(' + i + ')">…</button>';
function card(i) {
  if (layout === 'urn') {
    return '<div class="card" data-urn="urn:li:activity:' + (5000 + i) + '"><a href="/in/user' + i + '/"><span aria-hidden="true">Name ' + i
      + '</span><div>Headline ' + i + '</div></a><time>3h</time><span dir="ltr">' + fullText(i) + '</span></div>';
  }
  if (layout === 'listitem') {
    return '<div class="card" role="listitem" componentkey="expandedL' + i + 'FeedType_FLAGSHIP_SEARCH"><h2>Feed post</h2>'
      + '<a href="/in/user' + i + '/">Name ' + i + '</a><p>Headline ' + i + '</p><p>1w •</p>' + expandBox(i) + menuBtn(i) + '</div>';
  }
  if (layout === 'drift') {
    return '<div class="card" role="listitem" componentkey="expandedD' + i + 'FeedType_FLAGSHIP_SEARCH"><span>?</span></div>';
  }
  return '<div class="card" role="listitem" componentkey="expandedK' + i + 'FeedType_FLAGSHIP_SEARCH">'
    + '<div data-view-name="feed-full-update" componentkey="K' + i + '">'
    + '<div class="hdr"><div data-view-name="feed-actor"><a href="/in/user' + i + '/?mini=1"><span aria-hidden="true">Name ' + i
    + '</span></a></div><p>Headline ' + i + '</p><p>2d • Edited •</p></div>'
    + expandBox(i) + '<p>' + (10 + i) + ' reactions</p><a href="/feed/hashtag/hiring/">#hiring</a>'
    + '<div data-view-name="feed-control-menu">' + menuBtn(i) + '</div></div></div>';
}
function add(k) {
  let html = '';
  for (let j = 0; j < k && loaded < total; j++) { html += card(loaded); loaded++; }
  col.insertAdjacentHTML('beforeend', html);
}
if (Q.get('noresults')) document.querySelector('main').insertAdjacentHTML('afterbegin', '<h2>No results found</h2>');
else add(first);
window.addEventListener('wheel', () => {
  if (loading || loaded >= total) return;
  loading = true;
  fetch('/api/more?start=' + loaded).finally(() => setTimeout(() => { add(step); loading = false; }, 150));
}, { passive: true });
function closeMenu() { const m = document.getElementById('menu'); if (m) m.remove(); }
window.openMenu = (i) => {
  closeMenu();
  if (Q.get('gone') !== null) { const g = document.querySelector('[componentkey="expandedK' + Q.get('gone') + 'FeedType_FLAGSHIP_SEARCH"]'); if (g) g.remove(); }
  const link = i % 2 === 0 ? location.origin + '/feed/update/urn:li:activity:' + (7000 + i) + '/?utm_source=share'
    : 'https://lnkd.in/p/code' + i + '?trk=x';
  const m = document.createElement('div');
  m.id = 'menu'; m.setAttribute('role', 'menu');
  m.innerHTML = '<div role="menuitem">Save</div><div role="menuitem" id="copy">Copy link to post</div><div role="menuitem">Not interested</div>';
  document.body.appendChild(m);
  m.querySelector('#copy').addEventListener('click', () => { if (!Q.get('nocopy')) copyLink(link); });
};
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeMenu(); });
</script></body></html>"""


# Installed before any page script (add_init_script): every original clipboard path is replaced by a spy that counts
# and never reaches the real clipboard, so a test fails (instead of writing the OS clipboard) when the hook misses
# one. `__spies` keeps the spies so a test can check they are back in place once capture ends.
SPY_JS = r"""(() => {
  window.__origCalls = 0; window.__origExec = 0; window.__navDefines = 0; window.__origNames = [];
  const spies = {};
  if (window.Clipboard) {
    for (const n of ['writeText', 'write', 'readText', 'read']) {
      spies[n] = function () { window.__origCalls++; window.__origNames.push(n); return Promise.resolve(n === 'readText' ? '' : undefined); };
      Clipboard.prototype[n] = spies[n];
    }
  }
  spies.execCommand = function (cmd) { window.__origExec++; window.__origNames.push('execCommand:' + cmd); return false; };
  Document.prototype.execCommand = spies.execCommand;
  const dp = Object.defineProperty;
  Object.defineProperty = function (o, k, d) {
    if (o === navigator && k === 'clipboard') window.__navDefines++;
    return dp.call(this, o, k, d);
  };
  window.__spies = spies;
})();"""

RESTORED_JS = r"""() => {
  const s = window.__spies;
  return {
    writeText: Clipboard.prototype.writeText === s.writeText, write: Clipboard.prototype.write === s.write,
    readText: Clipboard.prototype.readText === s.readText, read: Clipboard.prototype.read === s.read,
    execCommand: Document.prototype.execCommand === s.execCommand,
    own_exec: Object.prototype.hasOwnProperty.call(document, 'execCommand'),
    own_clipboard: Object.prototype.hasOwnProperty.call(navigator, 'clipboard'),
    native_clipboard: navigator.clipboard instanceof Clipboard,
    hooked: !!window.__scraper0_clipboard_hooked, restore_fn: typeof window.__scraper0_clipboard_restore,
  };
}"""

ALL_RESTORED = {"writeText": True, "write": True, "readText": True, "read": True, "execCommand": True,
                "own_exec": False, "own_clipboard": False, "native_clipboard": True, "hooked": False,
                "restore_fn": "undefined"}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path).path
        body = PAGE.encode() if path.startswith("/search/") else b"{}"
        ctype = "text/html; charset=utf-8" if path.startswith("/search/") else "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        yield b
        b.close()


@pytest.fixture
def page(browser, site):
    ctx = browser.new_context(viewport={"width": 1000, "height": 800})
    # never reach anything but the synthetic site
    ctx.route("**/*", lambda route: route.continue_() if route.request.url.startswith(site) else route.abort())
    ctx.add_init_script(SPY_JS)
    p = ctx.new_page()
    yield p
    ctx.close()


# ------------------------------------------------------------------ the engine's services, as a test stand-in

@dataclass
class _StandInEnv:
    page: object
    base_url: str
    page_url: str
    today: date
    limits: dict
    selectors: dict
    pace: Callable
    jitter_ms: Callable
    randint: Callable
    wheel: Callable
    wait_ms: Callable
    checkpoint: Callable
    latch: Callable
    count: Callable
    time_left: Callable
    note: Callable
    publish: Callable


@dataclass
class Rec:
    events: list = field(default_factory=list)
    published: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    checkpoints: int = 0
    stop_at_checkpoint: int | None = None
    time_left_s: float = 900.0


def make_env(page, base, url, rec: Rec, **limits):
    import random
    rng = random.Random(7)

    def pace(kind):
        rec.events.append(("pace", kind))
        page.wait_for_timeout(5)

    def wheel(px):
        rec.events.append(("wheel", px))
        for _ in range(3):
            page.mouse.wheel(0, px // 3)
            page.wait_for_timeout(20)

    def checkpoint():
        rec.checkpoints += 1
        rec.events.append(("checkpoint", rec.checkpoints))
        if rec.stop_at_checkpoint is not None and rec.checkpoints >= rec.stop_at_checkpoint:
            raise LocalStop("site_rate_limited", "a rate limit (HTTP 429)", step="posts", evidence={"url": page.url})

    def count(what):
        rec.counts[what] = rec.counts.get(what, 0) + 1

    lim = {"max_posts": 20, "max_scrolls": 20, "no_growth_scrolls": 2, "growth_wait_ms": 500,
           "content_wait_ms": 3000, "max_expands": 0, "max_permalinks": 0, "permalink_misses": 3}
    lim.update(limits)
    cls = getattr(ap, "CollectEnv", None) or _StandInEnv
    return cls(page=page, base_url=base, page_url=url, today=TODAY, limits=lim, selectors=SEL, pace=pace,
               jitter_ms=lambda base_ms: max(1, int(base_ms * 0.05)), randint=rng.randint, wheel=wheel,
               wait_ms=lambda ms: page.wait_for_timeout(ms), checkpoint=checkpoint, latch=lambda: None, count=count,
               time_left=lambda: rec.time_left_s, note=lambda msg, data: rec.events.append(("note", data)),
               publish=lambda result: rec.published.append(result))


STEP = {"id": "posts", "type": "collect", "collector": "feed_posts", "into": "feed", "limits": {}, "selectors": SEL}


def run(page, site, rec=None, query="", **limits):
    url = f"{site}/search/results/content/?keywords=ai%20trainer{query}"
    page.goto(url, wait_until="domcontentloaded")
    rec = rec or Rec()
    env = make_env(page, site, url, rec, **limits)
    return collectors.run(STEP, env), rec, url


def clicks(page) -> list[str]:
    return page.evaluate("() => window.__clicks")


def orig_clipboard_calls(page) -> int:
    """Calls that reached an original clipboard path (any Clipboard.prototype method or execCommand)."""
    return page.evaluate("() => window.__origCalls + window.__origExec")


def restored(page) -> dict:
    return page.evaluate(RESTORED_JS)


# ------------------------------------------------------------------ the scroll loop

def test_scroll_ends_at_cap(page, site):
    out, rec, url = run(page, site, max_posts=8)
    assert out["stop_reason"] == "cap" and out["scrolls"] == 1
    assert len(out["posts"]) == 8 and out["strategy"] == "sdui" and out["search_url"] == url
    p = out["posts"][0]
    assert p["source_ref"] == "ck:K0" and p["author_name"] == "Name 0" and p["author_headline"] == "Headline 0"
    assert p["author_profile_url"] == f"{site}/in/user0/" and p["url"] == p["author_profile_url"]
    assert p["link_kind"] == "profile" and p["posted_relative"] == "2d" and p["posted_date"] == "2026-12-21"
    assert p["truncated"] is True and p["text"] == "Post number 0 about hiring an AI trainer."
    assert p["raw_card"]["reactions"] == 10 and "#hiring" in p["raw_card"]["hashtags"]
    assert "outer_html" in p["raw_card"] and p["raw_card"]["component_key"] == "K0"
    assert out["field_misses"] == {"truncated": 8}
    # every scroll gesture was paced first, and checked after
    i = rec.events.index(next(e for e in rec.events if e[0] == "wheel"))
    assert rec.events[i - 1] == ("pace", "action")
    assert rec.published[-1]["posts"] == out["posts"]


def test_scroll_ends_with_no_growth(page, site):
    out, rec, _ = run(page, site, max_posts=80)
    assert out["stop_reason"] == "no_growth" and len(out["posts"]) == 12
    assert out["scrolls"] == 4 and out["cards_found"] == 12          # 2 that grew, 2 idle
    notes = [e[1] for e in rec.events if e[0] == "note"]
    assert notes[-1] == {"scrolls": 4, "cards": 12, "posts": 12}


def test_scroll_ends_at_max_scrolls(page, site):
    out, _, _ = run(page, site, max_posts=80, max_scrolls=1)
    assert out["stop_reason"] == "max_scrolls" and out["scrolls"] == 1 and len(out["posts"]) == 8


# ------------------------------------------------------------------ see more

def test_expand_clicks_only_toggles_and_at_most_max_expands(page, site):
    out, rec, _ = run(page, site, max_posts=4, max_expands=2)
    assert out["expanded"] == 2 and rec.counts == {"expands": 2}
    assert clicks(page) == ["expandable-text-button", "expandable-text-button"]
    full = [p for p in out["posts"] if not p["truncated"]]
    assert [p["source_ref"] for p in full] == ["ck:K0", "ck:K1"]
    assert full[0]["text"].startswith("Post number 0 about hiring an AI trainer.\nSecond line of post 0.")
    assert out["field_misses"]["truncated"] == 2
    assert ("pace", "short") in rec.events


# ------------------------------------------------------------------ permalinks

def test_permalinks_same_site_and_short_links(page, site):
    out, rec, _ = run(page, site, max_posts=4, max_permalinks=4)
    assert out["permalink_attempts"] == 4 and out["permalinks_found"] == 4 and out["short_links"] == 2
    by_name = {p["author_name"]: p for p in out["posts"]}
    even, odd = by_name["Name 0"], by_name["Name 1"]
    assert even["source_ref"] == "urn:li:activity:7000"
    assert even["url"] == f"{site}/feed/update/urn:li:activity:7000/" and even["link_kind"] == "post"
    assert "copied_url" not in (even["raw_card"] or {})
    assert odd["source_ref"] == "ck:K1" and odd["url"] == f"{site}/in/user1/"
    assert odd["raw_card"]["copied_url"] == "https://lnkd.in/p/code1"
    seen = clicks(page)
    assert "Save" not in seen and "Not interested" not in seen
    assert seen.count("Copy link to post") == 4
    assert {c for c in seen} <= {"Open control menu for post by Name 0", "Open control menu for post by Name 1",
                                 "Open control menu for post by Name 2", "Open control menu for post by Name 3",
                                 "Copy link to post"}
    assert orig_clipboard_calls(page) == 0
    assert page.evaluate("() => window.__navDefines") >= 1          # the hook was installed ...
    assert restored(page) == ALL_RESTORED                            # ... and everything is back
    assert rec.counts == {"menus": 4}
    assert page.evaluate("() => !document.getElementById('menu')")      # Escape closed the last menu


def test_permalink_card_gone_is_skipped(page, site):
    out, _, _ = run(page, site, query="&gone=1", max_posts=4, max_permalinks=4)
    # card 1 leaves the DOM when the first menu opens: neither an attempt nor a miss
    assert out["permalink_attempts"] == 3 and out["permalinks_found"] == 3
    assert not any("Name 1" in c for c in clicks(page))


def test_permalink_three_misses_end_capture(page, site):
    out, _, _ = run(page, site, query="&nocopy=1&n=6", max_posts=6, max_permalinks=6)
    assert out["permalink_attempts"] == 3 and out["permalinks_found"] == 0
    assert all(p["source_ref"].startswith("ck:") for p in out["posts"])
    assert orig_clipboard_calls(page) == 0
    assert restored(page) == ALL_RESTORED


def test_no_permalinks_means_no_hook_and_no_menu(page, site):
    out, _, _ = run(page, site, max_posts=4)
    assert out["permalink_attempts"] == 0
    assert page.evaluate("() => !window.__scraper0_clipboard_hooked && window.__navDefines === 0")
    assert restored(page) == ALL_RESTORED
    assert not any(c.startswith("Open control menu") for c in clicks(page))


@pytest.mark.parametrize("mode", ["cached", "cachedwrite", "exec", "execevent", "event"])
def test_permalinks_through_every_page_copy_path(page, site, mode):
    """A clipboard object cached at load (writeText / write of a ClipboardItem), execCommand('copy') on a selected
    off-screen input, execCommand with a copy handler that sets clipboardData, and a copy event carrying its own
    DataTransfer: each link is captured, no original is ever called, and everything is put back afterwards."""
    out, _, _ = run(page, site, query=f"&copy={mode}", max_posts=4, max_permalinks=4)
    assert out["permalink_attempts"] == 4 and out["permalinks_found"] == 4 and out["short_links"] == 2
    by_name = {p["author_name"]: p for p in out["posts"]}
    assert by_name["Name 0"]["source_ref"] == "urn:li:activity:7000"
    assert by_name["Name 1"]["raw_card"]["copied_url"] == "https://lnkd.in/p/code1"
    assert page.evaluate("() => window.__origNames") == []
    assert orig_clipboard_calls(page) == 0
    if mode.startswith("exec"):
        assert page.evaluate("() => window.__execResult") is True
    if mode == "event":                     # recorded, never stored in the event's data, and cancelled
        assert page.evaluate("() => [window.__eventLeft, window.__eventCancelled]") == ["", True]
    assert restored(page) == ALL_RESTORED


def test_hook_restored_when_a_stop_ends_capture(page, site):
    """A stop raised mid-capture (the first checkpoint after a menu opens) still puts every original back."""
    rec = Rec(stop_at_checkpoint=3)         # a checkpoint inside the first copy-link attempt
    with pytest.raises(LocalStop):
        run(page, site, rec=rec, query="&copy=cached", max_posts=4, max_permalinks=4)
    assert page.evaluate("() => window.__navDefines") >= 1
    assert restored(page) == ALL_RESTORED
    assert orig_clipboard_calls(page) == 0


def test_hook_records_and_restores_in_place(page, site):
    """The hook straight on a page: every path records, reads resolve empty, other execCommand calls reach the
    original, and the restore puts back the spies and removes the copy listener."""
    page.goto(f"{site}/search/results/content/?keywords=x", wait_until="domcontentloaded")
    page.evaluate(fp.CLIPBOARD_HOOK_JS)
    page.evaluate(fp.CLIPBOARD_HOOK_JS)          # idempotent
    got = page.evaluate("""async () => {
      await cachedClipboard.writeText('a');
      await navigator.clipboard.writeText('b');
      await Clipboard.prototype.write.call(cachedClipboard, [new ClipboardItem({'text/plain': new Blob(['c'], {type: 'text/plain'})})]);
      const r1 = await cachedClipboard.readText();
      const sel = document.createElement('textarea'); sel.value = 'xx-d-yy'; document.body.appendChild(sel);
      sel.focus(); sel.setSelectionRange(3, 4);
      const ok = document.execCommand('copy');
      const bold = document.execCommand('bold');
      return {r1, ok, bold};
    }""")
    assert got == {"r1": "", "ok": True, "bold": False}
    assert page.evaluate(fp.TAKE_COPIED_JS) == ["a", "b", "c", "d"]
    assert page.evaluate("() => window.__origNames") == ["execCommand:bold"]   # only the non-copy command
    assert page.evaluate(fp.RESTORE_CLIPBOARD_JS) is True
    assert restored(page) == ALL_RESTORED
    assert page.evaluate(fp.RESTORE_CLIPBOARD_JS) is False                  # nothing left to restore
    # the copy listener is gone: a copy event is no longer cancelled
    assert page.evaluate("""() => { const ev = new ClipboardEvent('copy', {clipboardData: new DataTransfer(),
      bubbles: true, cancelable: true}); document.body.dispatchEvent(ev); return ev.defaultPrevented; }""") is False


# ------------------------------------------------------------------ deadline, drift, no results, layouts, stops

def test_deadline_skips_interactive_phases(page, site):
    rec = Rec(time_left_s=30)
    out, rec, _ = run(page, site, rec=rec, max_posts=20, max_expands=5, max_permalinks=5)
    assert out["stop_reason"] == "deadline"
    assert out["scrolls"] == 0 and out["expanded"] == 0 and out["permalink_attempts"] == 0
    assert len(out["posts"]) == 4 and clicks(page) == []


def test_drift_warning_on_list_items_without_posts(page, site):
    out, _, _ = run(page, site, query="&layout=drift", max_posts=4)
    assert out["drift_warning"] is True and out["stop_reason"] == "drift"
    assert out["posts"] == [] and out["cards_found"] == 4


def test_no_results(page, site):
    out, _, _ = run(page, site, query="&noresults=1")
    assert out["no_results"] is True and out["stop_reason"] == "no_results"
    assert out["posts"] == [] and out["drift_warning"] is False and out["scrolls"] == 0


def test_urn_layout(page, site):
    out, _, _ = run(page, site, query="&layout=urn", max_posts=4, max_permalinks=4)
    assert out["strategy"] == "urn"
    p = out["posts"][0]
    assert p["source_ref"] == "urn:li:activity:5000" and p["url"] == f"{site}/feed/update/urn:li:activity:5000/"
    assert p["author_name"] == "Name 0" and p["author_headline"] == "Headline 0" and p["posted_relative"] == "3h"
    assert out["permalink_attempts"] == 0           # every card already has its URN


def test_listitem_layout(page, site):
    out, _, _ = run(page, site, query="&layout=listitem", max_posts=4, max_expands=1, max_permalinks=2)
    assert out["strategy"] == "listitem"
    p = out["posts"][0]
    assert p["source_ref"] == "urn:li:activity:7000"     # its copied same-site link
    assert p["author_name"] == "Name 0" and p["author_headline"] == "Headline 0" and p["posted_relative"] == "1w"
    assert out["posts"][1]["raw_card"]["copied_url"] == "https://lnkd.in/p/code1"
    assert out["permalinks_found"] == 2 and out["expanded"] == 1
    assert "Save" not in clicks(page)


def test_stop_mid_loop_leaves_the_last_publish(page, site):
    rec = Rec(stop_at_checkpoint=3)     # 1: first content, 2: after the 1st scroll (grew), 3: after the 2nd
    with pytest.raises(LocalStop) as info:
        run(page, site, rec=rec, max_posts=80)
    assert info.value.code == "site_rate_limited"
    assert len(rec.published[-1]["posts"]) == 8 and rec.published[-1]["scrolls"] == 1
    assert rec.published[-1]["search_url"].startswith(site)


def test_validate_through_the_registry():
    collectors.validate({**STEP, "limits": {"max_posts": "{input.max_posts}"}})
    with pytest.raises(fp.PlanError):
        collectors.validate({**STEP, "selectors": {**SEL, "extra": "x"}})


def test_collect_step_through_the_plan_engine(browser, site):
    """The collector run by the engine's own collect step (ActionRunner.run_in_context, P3.4): limits rendered from
    the inputs, the FeedResult in vars, outputs read from it, one page load."""
    plan = {
        "plan_version": 1, "kind": "action", "mode": "lookup", "name": "feed test", "timeout_ms": 30000,
        "run_timeout_s": 120, "pace": {"min_ms": 500, "max_ms": 600},
        "inputs": {"max_posts": {"type": "integer", "default": 8, "minimum": 1, "maximum": 80}},
        "steps": [
            {"id": "open", "type": "browser", "do": "goto", "wait_until": "domcontentloaded",
             "url": "{site.base_url}/search/results/content/?keywords=ai"},
            {"id": "posts", "type": "collect", "collector": "feed_posts", "into": "feed",
             "limits": {"max_posts": "{input.max_posts}", "max_permalinks": 2, "max_expands": 1,
                        "growth_wait_ms": 500, "content_wait_ms": 3000},
             "selectors": SEL}],
        "output": {"posts": {"from": "vars.feed.posts", "type": "list"},
                   "stop_reason": {"from": "vars.feed.stop_reason"},
                   "permalinks_found": {"from": "vars.feed.permalinks_found", "type": "int"},
                   "page_loads": {"from": "usage.page_loads", "type": "int"}},
    }
    ctx = browser.new_context()
    ctx.add_init_script(SPY_JS)
    try:
        runner = ap.ActionRunner(plan, {"max_posts": 8}, site={"base_url": site}, pace_scale=0.01)
        out = runner.run_in_context(ctx, allowed=lambda url: url.startswith(site))
    finally:
        ctx.close()
    assert len(out["posts"]) == 8 and out["stop_reason"] == "cap" and out["page_loads"] == 1
    assert out["permalinks_found"] == 2
    assert out["posts"][0]["source_ref"] == "urn:li:activity:7000"
    assert runner.usage["expands"] == 1 and runner.usage["menus"] == 2 and runner.usage["scrolls"] >= 1
