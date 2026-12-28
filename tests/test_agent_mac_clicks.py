"""macOS gives every click on Chrome's icon, and every link, to the Chrome that started first (LocalBrowser.in_the_way,
make_way, _give_clicks_back). Offline: `lsappinfo` and Chrome are stand-ins; tests/test_hidden_window.py does it for real."""
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scraper0.agent import browser as browser_mod
from scraper0.agent.browser import LocalBrowser

LISTED = '''37) "Finder" ASN:0x0-0x2b02b:
    bundleID="com.apple.finder"
    pid = 611 type="Foreground" flavor=3 Version="26.5"
44) "Google Chrome" ASN:0x0-0x11f11f: (in front)
    bundleID="com.google.Chrome"
    bundle path="/Applications/Google Chrome.app"
    pid = 900 type="Foreground" flavor=3 Version="8154.113"
45) "Google Chrome Canary" ASN:0x0-0x12012f:
    bundleID="com.google.Chrome.canary"
    pid = 901 type="Foreground" flavor=3
51) "Google Chrome" ASN:0x0-0x151151:
    bundleID="com.google.Chrome"
    pid = 850 type="Foreground" flavor=3
'''


@pytest.fixture
def mac(monkeypatch, tmp_path):
    """→ (a runner's Chrome with the pids 900 and 905, the open Chromes as a list to change)."""
    chromes: list[tuple[int, bool]] = []
    monkeypatch.setattr(browser_mod.sys, "platform", "darwin")
    monkeypatch.setattr(browser_mod, "_mac_chromes", lambda: list(chromes))
    b = LocalBrowser(tmp_path / "p", browser="chrome", hidden=True)
    b._w = SimpleNamespace(browser_pids={900, 905}, closed=False, abandoned=False, ctx=object(), placed=0.0, thread=None)
    return b, chromes


def test_the_open_chromes_are_read_oldest_first(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=LISTED))
    assert browser_mod._mac_chromes() == [(900, True), (850, False)]


def test_only_a_hidden_chrome_that_started_first_is_in_the_way(mac, monkeypatch):
    b, chromes = mac
    chromes[:] = [(900, False), (850, True)]
    assert b.in_the_way()                                # the person's own, opened later, still gets no click
    chromes[:] = [(850, True), (900, False)]
    assert not b.in_the_way()
    b._w = None
    assert not b.in_the_way()                            # it would open second
    chromes[:] = []
    assert b.in_the_way()                                # it would open first (after a restart)
    b.hidden = False
    assert not b.in_the_way()                            # Watch live: the person asked for it
    b.hidden = True
    monkeypatch.setattr(browser_mod.sys, "platform", "win32")
    assert not b.in_the_way()


def test_it_makes_way_only_when_idle(mac, monkeypatch):
    b, chromes = mac
    closed = []
    monkeypatch.setattr(b, "close", lambda: closed.append(1))
    chromes[:] = [(900, False)]
    b._used = time.monotonic()
    b.make_way()
    assert not closed                                    # the next job may come at once
    b._used -= browser_mod.LINGER_S
    b.make_way()
    assert closed == [1]
    chromes[:] = [(850, False), (900, False)]
    b.make_way()
    assert closed == [1]


# each look: (is it in front, when it was last put away[, its window is not on the screen]); True = in front
@pytest.mark.parametrize("hidden, looks, opens", [
    (True, [(True, 1), (False, 1), (True, 1), (True, 1), (True, 1)], 1),       # hidden, then clicked: once
    (True, [(True, 1), (True, 1), (True, 1), (True, 1)], 0),                   # its own start, slow to leave the front
    (True, [(False, 1), (True, 1), (False, 2), (True, 2), (False, 3)], 0),     # tabs it opens itself
    (True, [(False, 1), (True, 2), (True, 2), (True, 2)], 0),                  # put away again, slow to leave
    (True, [(False, 1), (True, 1), (True, 2), (False, 2), (True, 2), (False, 2)], 0),    # one look each time
    (True, [(False, 1), (True, 1, True), (True, 1, True), (True, 1, True)], 0),          # Chrome's start, late again
    (False, [(False, 1), (True, 1), (True, 1), (True, 1)], 0)])                # Watch live
def test_a_click_that_arrives_here_opens_the_persons_own_chrome(mac, monkeypatch, hidden, looks, opens):
    b, chromes = mac
    ran, away, looks, b.hidden = [], [], iter(looks), hidden

    def look(_seconds=None):
        front, b._w.placed, *minimised = next(looks, (None, 0.0))
        monkeypatch.setattr(browser_mod, "_mac_window_open", lambda _pids: not minimised)
        chromes[:] = [(900, bool(front))]
        b._w.closed = front is None
    monkeypatch.setattr(browser_mod, "chrome_binary",
                        lambda: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    monkeypatch.setattr(browser_mod, "_mac_app_hidden", lambda pids, hide: away.append(hide))
    monkeypatch.setattr(browser_mod.subprocess, "run", lambda cmd, **k: ran.append(cmd))
    monkeypatch.setattr(browser_mod.time, "sleep", look)
    look()
    b._give_clicks_back(b._w)
    assert ran == [["/usr/bin/open", "-n", "-a", str(Path("/Applications/Google Chrome.app"))]] * opens
    assert all(away) and (away or not opens)


def test_what_the_runner_does_itself_is_not_a_click(mac, monkeypatch):
    """Each of these keeps its Chrome in front for a while, and its thread may be busy: `placed` changes at once."""
    b, _ = mac
    w = b._w
    w.thread, w.window = SimpleNamespace(is_alive=lambda: True), browser_mod.threading.Event()
    w.q = SimpleNamespace(put=lambda job: None)          # a page render: nothing asked of the thread happens yet
    b.hide()
    assert w.placed > 0

    seen = []
    w.placed, w.tab, w.tab_busy, w.opening = 0.0, None, False, False
    w.ctx = SimpleNamespace(new_page=lambda: seen.append(w.placed) or object())
    monkeypatch.setattr(b, "_guard", lambda *_: None)
    monkeypatch.setattr(b, "_place_window", lambda _w: None)
    browser_mod._GuardedContext(b, w, w.ctx).new_page()
    assert seen[0] > 0

    monkeypatch.undo()
    w.placed, w.tab = 0.0, object()
    w.ctx = SimpleNamespace(new_cdp_session=lambda _page: seen.append(w.placed))
    b._place_window(w)
    assert seen[1] > 0


class Window:
    """Chrome's window over CDP; `deaf` is how many wishes are dropped (macOS does while a window is still moving)."""
    def __init__(self, state, deaf=0):
        self.bounds, self.deaf, self.asked = {"windowState": state, "left": 60}, deaf, 0

    def send(self, method, params=None):
        if method == "Browser.getWindowForTarget":
            return {"windowId": 1, "bounds": dict(self.bounds)}
        self.asked += 1
        if self.asked > self.deaf:
            self.bounds.update(params["bounds"])

    def detach(self):
        pass


@pytest.mark.parametrize("hidden, before, after", [(False, "minimized", "normal"), (True, "normal", "minimized")])
def test_the_window_is_asked_again_until_it_is_there(mac, monkeypatch, hidden, before, after):
    b, _ = mac
    w, window, apps = b._w, Window(before, deaf=2), []
    monkeypatch.setattr(browser_mod.os, "name", "posix")
    monkeypatch.setattr(browser_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(browser_mod, "_mac_app_hidden", lambda pids, hide: apps.append((hide, window.asked)))
    w.tab, w.ctx = SimpleNamespace(bring_to_front=lambda: None), SimpleNamespace(new_cdp_session=lambda _page: window)
    b.hidden = hidden
    b._place_window(w)
    assert window.bounds["windowState"] == after and window.asked == 3
    assert apps[-1] == (hidden, 3)
    assert hidden or apps[0] == (False, 0)               # a hidden app is shown before its window is brought back


def test_watch_live_is_never_undone_by_the_look_for_clicks(mac, monkeypatch):
    """Asked for between the look and what follows from it: the last wish wins, and no other Chrome opens."""
    b, chromes = mac
    apps, ran, looks = [], [], []
    monkeypatch.setattr(browser_mod, "_mac_app_hidden", lambda pids, hide: apps.append(hide))
    monkeypatch.setattr(browser_mod.subprocess, "run", lambda cmd, **k: ran.append(cmd))
    monkeypatch.setattr(browser_mod, "chrome_binary", lambda: b.hidden and setattr(b, "hidden", False) or "/A/B/C/D")
    monkeypatch.setattr(browser_mod, "_mac_window_open", lambda _pids: True)

    def look(_seconds):
        looks.append(1)
        chromes[:] = [(900, True)]
        b._w.closed = len(looks) > 3
    chromes[:] = [(900, False)]
    monkeypatch.setattr(browser_mod.time, "sleep", look)
    b._give_clicks_back(b._w)
    assert ran == [] and True not in apps
