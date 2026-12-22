"""The runner's browser: the person's Google Chrome on a dedicated profile directory (a persistent context), so a
site they signed in to there stays signed in between jobs. Nothing of that session is read out of the profile here.

Playwright's sync API belongs to the thread that started it, so the browser lives on one worker thread; `start`,
`render` and `close` may be called from any thread and wait for it. One render runs at a time.

A page can wedge that thread for good (a script that never returns: Playwright's evaluate has no timeout). So a job
that passes its deadline costs the browser its life: the calling thread kills the Chrome processes of this profile,
abandons the worker, and the next job starts a new worker and a new window on the same profile. `close` ends the
same way when the worker does not stop by itself.

The SSRF guard is applied on this machine, with this machine's DNS, to the URL and to every request the page makes
(redirects, popups and WebSocket handshakes included). Only `allow_hosts` (the agent's own `--allow-host HOST:PORT`
flag) can widen it: nothing in a job can. Known limit: the first navigation of a popup can be redirected before the
redirect guard is attached to it (its first request itself is guarded).
"""
from __future__ import annotations

import html as html_mod
import os
import queue
import re
import signal
import subprocess
import threading
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from scraper0.core.fetch import is_public_url
from scraper0.core.render import RenderResult, render_in_context

_ERROR_PAGES = ("chrome-error://", "about:blank", "chrome://")
_DEFAULT_PORTS = {"http": 80, "https": 443}
START_TIMEOUT_S = 90
CLOSE_WAIT_S = 8                  # how long close() waits for the window to close by itself before it is killed
KILL_WAIT_S = 5                   # how long a kill waits for the abandoned worker thread to notice
_PROFILE_LOCKS = ("SingletonLock", "SingletonCookie", "SingletonSocket")      # what a killed Chrome leaves behind
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_ANY_URL = re.compile(r".*", re.S)


class RenderError(Exception):
    """A render that failed, with the runner error code the job is failed with (spec/local-runner.md)."""
    def __init__(self, code: str, message: str = "", evidence: dict | None = None):
        super().__init__(message or code)
        self.code, self.message, self.evidence = code, message or code, evidence


def parse_allow_host(value: str) -> str:
    """`HOST:PORT` exactly (the development exemption); raises ValueError otherwise."""
    host, sep, port = (value or "").strip().lower().rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536 or "/" in host or "@" in host:
        raise ValueError(f"--allow-host takes HOST:PORT (for example 127.0.0.1:8765), not {value!r}")
    return f"{host}:{int(port)}"


def printable(text) -> str:
    """`text` as it can be logged and sent: lone surrogates and control characters replaced."""
    clean = str(text).encode("utf-8", "replace").decode("utf-8")
    return "".join(c if c.isprintable() else "?" for c in clean)


def page_title(html: str | None) -> str | None:
    """The page's title out of rendered HTML (failure evidence: URL and title), or None."""
    m = _TITLE.search((html or "")[:200_000])
    title = " ".join(html_mod.unescape(m.group(1)).split())[:200] if m else ""
    return title or None


def evidence_of(url: str, html: str | None = None) -> dict:
    """Failure evidence: the URL, and the page's title when a page had loaded."""
    title = page_title(html)
    return {"url": url, "title": title} if title else {"url": url}


def check_job_url(url) -> None:
    """Refuse a job URL that parsers disagree about, before any browser sees it: the server checks the URL too, but
    the agent does not rely on that. Raises RenderError("url_blocked")."""
    def refuse(why: str):
        raise RenderError("url_blocked", f"the URL was refused before the browser opened it: {why}",
                          {"url": printable(url)})
    if not isinstance(url, str) or not url:
        refuse("it is empty")
    if "\\" in url:
        refuse("it contains a backslash")
    if any(c.isspace() or unicodedata.category(c) in ("Cc", "Cs") for c in url):
        refuse("it contains whitespace, a control character or a broken character")
    try:
        p = urlsplit(url)
        p.port  # noqa: B018 — raises ValueError for a port that is not a number
    except ValueError:
        refuse("it is not a valid URL")
    if p.scheme.lower() not in _DEFAULT_PORTS:
        refuse("it is not an http(s) URL")
    if not p.hostname:
        refuse("it has no host")
    if "@" in p.netloc:
        refuse("it carries a user name or password")


def _site_key(url: str) -> tuple[str, str, int]:
    """(scheme, host, effective port); the host lower-cased, in its ASCII form, without one leading `www.`."""
    p = urlsplit(url)
    scheme, host = p.scheme.lower(), (p.hostname or "").lower()
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    if host.startswith("www.") and "." in host[4:]:
        host = host[4:]
    return scheme, host, p.port or _DEFAULT_PORTS.get(scheme, 0)


def on_site(requested: str, final: str) -> bool:
    """Whether the page a job ended on is on the host (and port) the job asked for. `www.` is ignored on both
    sides, and an upgrade from http to https on the default ports is the same site."""
    try:
        (s1, h1, p1), (s2, h2, p2) = _site_key(requested), _site_key(final)
    except ValueError:
        return False
    if not h1 or h1 != h2:
        return False
    return p1 == p2 or (s1, p1, s2, p2) == ("http", 80, "https", 443)


def _host_port(url: str) -> str:
    try:
        p = urlsplit(url)
        return printable(f"{(p.hostname or '').lower()}:{p.port}" if p.port else (p.hostname or "").lower())
    except ValueError:
        return "?"


# ------------------------------------------------------------------ processes (the kill path)

def _processes() -> list[tuple[int, int, str]]:
    """(pid, parent pid, command line) of every process, or [] where `ps` is not there (Windows: best effort)."""
    try:
        out = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, text=True,
                             timeout=10, check=False).stdout
    except Exception:  # noqa: BLE001
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
    return rows


def _descendants(rows, roots) -> set[int]:
    children: dict[int, list[int]] = {}
    for pid, ppid, _ in rows:
        children.setdefault(ppid, []).append(pid)
    seen, todo = set(), list(roots)
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in seen:
                seen.add(child)
                todo.append(child)
    return seen


def profile_pids(profile_dir, rows=None) -> set[int]:
    """The browser processes running on this profile directory (`--user-data-dir=<it>`), whoever started them."""
    rows = _processes() if rows is None else rows
    path = Path(profile_dir)
    args = {f"--user-data-dir={path}"}
    try:
        args.add(f"--user-data-dir={path.resolve()}")
    except OSError:
        pass
    return {pid for pid, _, cmd in rows if any(cmd.endswith(a) or f"{a} " in cmd for a in args)}


def _kill_pids(pids) -> None:
    for pid in pids:
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except (OSError, ValueError):       # already gone
            pass


def is_own_driver(pid, rows=None) -> bool:
    """Whether `pid` is, right now, a child of this process whose command line looks like the Playwright driver.
    A pid recorded at launch can have ended and been given to another process since."""
    rows = _processes() if rows is None else rows
    me = os.getpid()
    return any(p == pid and ppid == me and "playwright" in cmd for p, ppid, cmd in rows)


def kill_driver(pid) -> bool:
    """Kill the Playwright driver recorded at launch, only if it still is one of ours → whether it was killed."""
    if not pid or not is_own_driver(pid):
        return False
    _kill_pids([pid])
    return True


def kill_profile_browsers(profile_dir, known=()) -> set[int]:
    """Kill the browsers this process started on the profile (its descendants, and `known`: the ones it recorded
    at launch), with their helper processes. Another process's browser on the same directory is left alone.
    → the pids killed."""
    rows = _processes()
    ours = _descendants(rows, [os.getpid()]) | set(known)
    main = profile_pids(profile_dir, rows) & ours
    doomed = main | _descendants(rows, main)
    _kill_pids(doomed)
    return doomed


def clear_stale_profile_lock(profile_dir) -> bool:
    """Remove the lock files a killed Chrome leaves in its profile, so the next start is not refused. Only when no
    browser at all is running on the directory. → whether the lock is clear."""
    rows = _processes()
    if not rows or profile_pids(profile_dir, rows):
        return False
    for name in _PROFILE_LOCKS:
        try:
            (Path(profile_dir) / name).unlink()         # a symlink to host-pid: unlink removes the link itself
        except OSError:
            pass
    return True


class _Worker:
    """One worker thread and the browser it owns. A worker that was killed is abandoned: it never opens a browser
    again, and a new worker takes the next job."""
    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None
        self.pw = None
        self.ctx = None
        self.closed = False               # the window was closed (by the person, or it crashed)
        self.opening = False              # a tab is being opened by the agent: the "page" event must not guard it twice
        self.abandoned = False
        self.driver_pid: int | None = None
        self.browser_pids: set[int] = set()
        self.blocked_nav: list[str] = []


class _GuardedContext:
    """What render_in_context gets as its context: every tab it opens has the guards in place before it navigates
    anywhere."""
    def __init__(self, owner: LocalBrowser, worker: _Worker, ctx):
        self._owner, self._w, self._ctx = owner, worker, ctx

    @property
    def pages(self):
        return self._ctx.pages

    def new_page(self):
        self._w.opening = True               # the "page" event must not guard this tab a second time
        try:
            page = self._ctx.new_page()
        finally:
            self._w.opening = False
        try:
            self._owner._guard(self._w, page)
        except Exception:
            page.close()                     # never navigate a tab the guard is not on
            raise
        return page


class LocalBrowser:
    def __init__(self, profile_dir, browser: str = "auto", headless: bool = False, allow_hosts: tuple[str, ...] = (),
                 allow=None):
        if browser not in ("auto", "chrome", "chromium"):
            raise ValueError("browser must be auto, chrome or chromium")
        self.profile_dir = Path(profile_dir)
        self.browser, self.headless = browser, headless
        self.allow_hosts = frozenset(parse_allow_host(h) for h in allow_hosts)
        self._allow = allow or is_public_url
        self.channel: str | None = None           # what is running: "chrome" | "chromium"
        self.restarts = 0                         # how many times a wedged browser was killed
        self._lock = threading.Lock()
        self._w: _Worker | None = None
        self._host_ok: dict[str, bool] = {}

    @property
    def _ctx(self):
        """The open persistent context, or None (tests look at it)."""
        w = self._w
        return w.ctx if w is not None else None

    # ---------------------------------------------------------------- public
    def start(self) -> None:
        """Open the browser on the profile. Raises RenderError("browser_unavailable")."""
        self._call(self._ensure_ctx, START_TIMEOUT_S, "browser_unavailable", "the browser did not start in time")

    def render(self, url: str, timeout_s: float = 75, block_resources: bool = True) -> RenderResult:
        """Render one URL in a new tab of the profile's window. Raises RenderError with the runner error code:
        url_blocked | off_site_redirect | render_failed | job_timeout | browser_unavailable.
        A render that passes `timeout_s` kills the browser (the page may have wedged it); the next call starts it
        again on the same profile."""
        check_job_url(url)
        return self._call(lambda w: self._render(w, url, block_resources), timeout_s, "job_timeout",
                          f"the render did not finish within {timeout_s:g}s", {"url": url})

    def close(self) -> None:
        """Close the window and stop the worker; a worker that does not stop by itself is killed."""
        with self._lock:
            w, self._w = self._w, None
        if w is None or w.thread is None or not w.thread.is_alive():
            return
        w.q.put(None)
        w.thread.join(timeout=CLOSE_WAIT_S)
        if w.thread.is_alive():
            self._kill(w)

    # ---------------------------------------------------------------- guard
    def allowed(self, url: str) -> bool:
        try:
            p = urlsplit(url)
            if p.scheme not in _DEFAULT_PORTS or not p.hostname:
                return False
            port = p.port or _DEFAULT_PORTS[p.scheme]
        except ValueError:
            return False
        key = f"{p.scheme}://{p.hostname.lower()}:{port}"
        if key not in self._host_ok:
            exempt = f"{p.hostname.lower()}:{port}" in self.allow_hosts
            self._host_ok[key] = exempt or bool(self._allow(url))
        return self._host_ok[key]

    # ---------------------------------------------------------------- worker
    def _submit(self, fn, timeout_s: float, timeout_code: str, timeout_message: str, evidence: dict | None = None):
        """Run `fn()` on the worker thread (tests reach the context this way)."""
        return self._call(lambda _w: fn(), timeout_s, timeout_code, timeout_message, evidence)

    def _call(self, fn, timeout_s: float, timeout_code: str, timeout_message: str, evidence: dict | None = None):
        """Run `fn(worker)` on the worker thread and wait for it. Past `timeout_s` the browser is taken for dead:
        it is killed from this thread and the worker abandoned, so one wedged page cannot hold every later job."""
        box: dict = {}
        done = threading.Event()
        with self._lock:
            w = self._w
            if w is None or w.thread is None or not w.thread.is_alive():
                w = self._w = _Worker()
                w.thread = threading.Thread(target=self._run, args=(w,), name="agent-browser", daemon=True)
                w.thread.start()
            w.q.put((fn, box, done))
        if not done.wait(timeout_s):
            self._kill(w)
            raise RenderError(timeout_code, timeout_message, evidence)
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def _run(self, w: _Worker):
        try:
            while True:
                item = w.q.get()
                if item is None:
                    return
                fn, box, done = item
                try:
                    if w.abandoned:
                        raise RenderError("browser_unavailable", "the browser was restarted")
                    box["result"] = fn(w)
                except RenderError as e:
                    box["error"] = e
                except Exception as e:  # noqa: BLE001 — a job must always get an answer
                    box["error"] = RenderError("render_failed", f"{type(e).__name__}: {str(e)[:300]}")
                finally:
                    done.set()
                if w.abandoned:
                    return
        finally:
            self._shutdown(w)

    def _shutdown(self, w: _Worker):
        ctx, pw, w.ctx, w.pw = w.ctx, w.pw, None, None
        for closer in ((ctx.close if ctx else None), (pw.stop if pw else None)):
            try:
                if closer:
                    closer()
            except Exception:  # noqa: BLE001 — already closed by the person, or killed
                pass

    def _kill(self, w: _Worker) -> None:
        """Called from a thread that is NOT the worker: end the worker's browser for good. Chrome is killed first
        (every call the worker is blocked in then fails, and it stops Playwright itself); a worker that still does
        not come back loses its Playwright driver too and is left behind (a daemon thread)."""
        w.abandoned = True
        with self._lock:
            if self._w is w:
                self._w = None
        self.restarts += 1
        w.q.put(None)
        kill_profile_browsers(self.profile_dir, w.browser_pids)
        thread = w.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=KILL_WAIT_S)
            if thread.is_alive() and w.driver_pid:
                kill_driver(w.driver_pid)       # re-checked: the pid may be another process by now
                thread.join(timeout=KILL_WAIT_S)
        kill_profile_browsers(self.profile_dir, w.browser_pids)     # one it was opening while it was killed
        clear_stale_profile_lock(self.profile_dir)

    def _ensure_ctx(self, w: _Worker):
        """The persistent context, (re)opened when it is not there: at start, or after the window was closed."""
        if w.abandoned:
            raise RenderError("browser_unavailable", "the browser was restarted")
        if w.ctx is not None:
            if not w.closed:
                return w.ctx
            self._shutdown(w)
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:  # noqa: BLE001
            raise RenderError("browser_unavailable", f"playwright is not installed: {str(e)[:200]}") from None
        self.profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        me = os.getpid()
        children_before = {pid for pid, ppid, _ in _processes() if ppid == me}
        try:
            w.pw = sync_playwright().start()
        except Exception as e:  # noqa: BLE001
            raise RenderError("browser_unavailable", f"playwright could not start: {str(e)[:200]}") from None
        channels = {"auto": ["chrome", "chromium"], "chrome": ["chrome"], "chromium": ["chromium"]}[self.browser]
        errors = []
        for channel in channels:
            # service workers are refused: one would outlive the job in the profile and make requests no guard sees
            kwargs: dict = {"headless": self.headless, "service_workers": "block"}
            if channel == "chrome":
                kwargs["channel"] = "chrome"
            if self.headless:
                kwargs["viewport"] = {"width": 1280, "height": 2000}
            else:
                kwargs["no_viewport"] = True            # the window's own size, like any Chrome window
            if hasattr(os, "geteuid") and os.geteuid() == 0:
                kwargs["args"] = ["--no-sandbox"]       # Chrome refuses to run as root otherwise (containers)
            try:
                w.ctx = w.pw.chromium.launch_persistent_context(str(self.profile_dir), **kwargs)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{channel}: {str(e).strip().splitlines()[0][:160] if str(e).strip() else type(e).__name__}")
                continue
            rows = _processes()                         # remembered for the kill path
            w.browser_pids = profile_pids(self.profile_dir, rows) & _descendants(rows, [me])
            drivers = [pid for pid, ppid, cmd in rows
                       if ppid == me and pid not in children_before and "playwright" in cmd]
            w.driver_pid = drivers[0] if len(drivers) == 1 else None
            if w.abandoned:                             # killed while it was opening: do not keep this window
                self._shutdown(w)
                raise RenderError("browser_unavailable", "the browser was restarted")
            self.channel, w.closed = channel, False
            w.ctx.on("request", lambda request: self._on_request(w, request))
            w.ctx.on("page", lambda page: self._on_page(w, page))
            w.ctx.on("close", lambda *_: setattr(w, "closed", True))
            return w.ctx
        self._shutdown(w)
        raise RenderError("browser_unavailable",
                          "the browser could not start (is Chrome installed, or is the profile open in another "
                          "process? `uv run playwright install chromium` installs the fallback). " + "; ".join(errors))

    def _alive(self, w: _Worker, ctx) -> bool:
        """Whether the window can still open a tab (the person may have closed it)."""
        if w.closed or w.abandoned:
            return False
        try:
            ctx.new_page().close()
            return True
        except Exception:  # noqa: BLE001
            return False

    def _guard(self, w: _Worker, page) -> None:
        """Apply the guard to redirects and to WebSockets as well. Playwright's route handler (render_in_context)
        is not called for a redirected request, so a public page could otherwise redirect the browser to an address
        inside the person's network. This pauses every request of the tab, redirects included, in the browser
        itself (CDP Fetch) and fails the ones the guard refuses before they are sent. A WebSocket handshake is not
        a request to either of them: it gets its own route."""
        cdp = w.ctx.new_cdp_session(page)
        cdp.on("Fetch.requestPaused", lambda event: self._on_paused(w, cdp, event))
        cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
        if hasattr(page, "route_web_socket"):
            page.route_web_socket(_ANY_URL, self._on_web_socket)

    def _on_web_socket(self, ws):
        """A WebSocket the page opens: connected only when its address passes the guard, else closed unsent."""
        try:
            url = ws.url or ""
            if url.startswith(("ws:", "wss:")) and self.allowed("http" + url[2:]):
                ws.connect_to_server()
            else:
                ws.close(code=1008, reason="blocked by the local runner")
        except Exception:  # noqa: BLE001 — the tab is gone
            pass

    def _on_page(self, w: _Worker, page):
        """A tab the page opened itself (a popup): guard it too, as early as the browser lets us."""
        if w.opening:
            return
        try:
            self._guard(w, page)
        except Exception:  # noqa: BLE001 — it closed at once
            pass

    def _on_route(self, route):
        """The context-wide route of a render: the only handler that sees the FIRST request of a popup. A tab the
        job opened has its own route (render_in_context), which answers before this one."""
        try:
            if self.allowed(route.request.url):
                route.fallback()
            else:
                route.abort()
        except Exception:  # noqa: BLE001 — the tab is gone
            pass

    def _on_paused(self, w: _Worker, cdp, event):
        try:
            url = (event.get("request") or {}).get("url") or ""
            if url.startswith(("http:", "https:")) and not self.allowed(url):
                if event.get("resourceType") == "Document":
                    w.blocked_nav.append(url)
                cdp.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})
            else:
                cdp.send("Fetch.continueRequest", {"requestId": event["requestId"]})
        except Exception:  # noqa: BLE001 — the tab is gone
            pass

    def _on_request(self, w: _Worker, request):
        """Remember a top-level navigation (or a redirect of one) that the guard refuses: that is `url_blocked`,
        not a failed page load."""
        try:
            if request.is_navigation_request() and request.frame.parent_frame is None and not self.allowed(request.url):
                w.blocked_nav.append(request.url)
        except Exception:  # noqa: BLE001
            pass

    def _tidy(self, ctx, before: list, routed) -> None:
        """After a render, whatever happened: drop the render's route and close every tab that appeared during it
        (popups the page opened), so nothing of a job keeps running in the person's window."""
        try:
            if routed is not None:
                ctx.unroute("**/*", routed)
        except Exception:  # noqa: BLE001 — the window is gone
            pass
        try:
            extra = [p for p in ctx.pages if not any(p is b for b in before)]
        except Exception:  # noqa: BLE001
            extra = []
        for page in extra:
            try:
                page.close()
            except Exception:  # noqa: BLE001 — it closed itself
                pass

    def _render(self, w: _Worker, url: str, block_resources: bool) -> RenderResult:
        self._host_ok = {}                # every job resolves names again
        w.blocked_nav = []
        if not self.allowed(url):
            raise RenderError("url_blocked", "the URL is not a public http(s) address as seen from this machine",
                              {"url": url})
        res = None
        for attempt in (1, 2):
            ctx = self._ensure_ctx(w)
            before, routed = [], None
            try:
                before = list(ctx.pages)
                handler = self._on_route
                ctx.route("**/*", handler)
                routed = handler
                res = render_in_context(_GuardedContext(self, w, ctx), url, self.allowed,
                                        block_resources=block_resources)
                break
            except Exception as e:  # noqa: BLE001 — the tab or the window was closed
                if w.abandoned:           # killed: at the deadline (the caller already answered), or by close()
                    raise RenderError("render_failed", "the browser was stopped while the page was rendering",
                                      {"url": url}) from None
                alive = self._alive(w, ctx)
                if not alive:
                    self._shutdown(w)         # the window is gone: reopen it (once for this job, else for the next)
                if alive or attempt == 2:
                    raise RenderError("render_failed", f"the page could not be read: {type(e).__name__}: "
                                      f"{str(e).strip()[:200]}", {"url": url}) from None
            finally:
                if w.ctx is ctx and not w.abandoned:
                    self._tidy(ctx, before, routed)
        final = res.final_url or ""
        if not final or final.startswith(_ERROR_PAGES):
            if w.blocked_nav:
                raise RenderError("url_blocked", "the page redirected to an address that is not public",
                                  {"url": url})
            raise RenderError("render_failed", "the page did not load (DNS, TLS or connection error)", {"url": url})
        if not self.allowed(final):
            raise RenderError("url_blocked", "the page ended on an address that is not public",
                              evidence_of(url, res.html))
        if not on_site(url, final):
            raise RenderError("off_site_redirect",
                              f"the page left {_host_port(url)} and ended on {_host_port(final)}, which is another "
                              "site; nothing of it was returned", {"url": url, "final_url": printable(final)})
        return res
