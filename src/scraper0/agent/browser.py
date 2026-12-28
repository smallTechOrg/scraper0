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

Phase 5 (P5.10): `run_plan(write=…)` runs a local write plan: `write["on_commit"]` is the agent's commit handshake
(the engine calls it after the commit target is found and before the click), `write["dry_run"]` stops at the commit
step without it. A write's failure (and a dry run's stop) is captured on this machine by `agent.evidence` before the
tab closes; an upload step's image is downloaded here, through this browser's guard, into `<home>/tmp/`.
"""
from __future__ import annotations

import html as html_mod
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

from scraper0.core.render import RenderResult, render_in_context
from scraper0.core.urls import is_public_url, same_site_url

_ERROR_PAGES = ("chrome-error://", "about:blank", "chrome://")
_DEFAULT_PORTS = {"http": 80, "https": 443}
START_TIMEOUT_S = 90
PLAN_GRACE_S = 15                 # a plan past its own limit by this much has wedged the browser: kill it (job_timeout)
COOKIE_READ_S = 10                # reading the profile's cookies for the job's site
SIGN_IN_OPEN_S = 90               # opening the check page, the 15 s check, and the sign-in page
SIGN_IN_CHECK_S = 30              # one poll of the window's tabs while a person signs in
SIGN_IN_FIRST_MS = 15_000         # how long the first check (on check_url) waits for the signed-in sign
NEEDS_LOGIN = ("{site_id}: this runner's Chrome profile is not signed in. Sign in in the runner's window, or stop the "
               "runner and run: uv run scraper0 agent login {site_id}")
CLOSE_WAIT_S = 8                  # how long close() waits for the window to close by itself before it is killed
LINGER_S = 20                     # macOS: how long after a job a window that is in the way stays open for the next one
KILL_WAIT_S = 5                   # how long a kill waits for the abandoned worker thread to notice
_PROFILE_LOCKS = ("SingletonLock", "SingletonCookie", "SingletonSocket")      # what a killed Chrome leaves behind
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_ANY_URL = re.compile(r".*", re.S)


class RenderError(Exception):
    """A render that failed, with the runner error code the job is failed with (spec/local-runner.md).
    `partial`: the plan's output so far when a run was stopped early (P3.4, A66); `usage`: the run's counters."""
    def __init__(self, code: str, message: str = "", evidence: dict | None = None, step: str | None = None,
                 partial: dict | None = None, usage: dict | None = None, committed: bool = False,
                 capture: dict | None = None):
        super().__init__(message or code)
        self.code, self.message, self.evidence, self.step = code, message or code, evidence, step
        self.partial, self.usage = partial, usage
        self.committed = bool(committed)       # P5.6: the commit click of a write was started
        self.capture = capture                 # P5.9: the evidence of a write's failure, redacted on this machine


MIN_PACE_SCALE, MAX_PACE_SCALE = 0.01, 1.0
IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
IMAGE_MAX_MB_LIMIT = 10           # an upload step's max_mb is 1–10 (P5.3); the engine applies the step's own
IMAGE_HOPS = 5                    # redirects followed by an image download, each one guarded
IMAGE_TIMEOUT_S = 30


def image_kind(head: bytes) -> str | None:
    """The image type a file's first bytes say it is (JPEG, PNG, GIF, WebP), or None."""
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None
NO_PARTIAL_CODES = ("url_blocked", "off_site_redirect")   # a stop on a page that is not the site's: nothing of it


def clamp_pace_scale(value) -> float:
    """--pace-scale into [0.01, 1.0]; anything that is not a finite number is 1.0 (full pace)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 1.0
    if v != v or v in (float("inf"), float("-inf")):
        return 1.0
    return max(MIN_PACE_SCALE, min(MAX_PACE_SCALE, v))


def parse_allow_host(value: str) -> str:
    """`HOST:PORT` exactly (the development exemption); raises ValueError otherwise."""
    host, sep, port = (value or "").strip().lower().rpartition(":")
    if not sep or not host or not port.isdigit() or not 0 < int(port) < 65536 or "/" in host or "@" in host:
        raise ValueError(f"--allow-host takes HOST:PORT (for example 127.0.0.1:8765), not {value!r}")
    return f"{host}:{int(port)}"


def is_local_host(host_port: str) -> bool:
    """Whether an --allow-host `HOST:PORT` names this machine or its private network by its literal form:
    `localhost` (or a name under `.localhost`), or a loopback, private or link-local IP literal. Only such a host may
    run at a --pace-scale below 1 (A63): a public name (www.linkedin.com:443) or a public IP never does, whatever the
    flags say. No name is resolved."""
    import ipaddress
    host = (host_port or "").strip().lower().rpartition(":")[0]
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip.is_link_local


def guard_allows(url: str, allow_hosts=(), allow=None) -> bool:
    """The SSRF guard for one URL: http(s), a host, and public as seen from this machine (`allow`, default
    `core.urls.is_public_url`), unless its exact HOST:PORT is one of `allow_hosts` (the agent's own --allow-host)."""
    try:
        p = urlsplit(url)
        if p.scheme not in _DEFAULT_PORTS or not p.hostname:
            return False
        port = p.port or _DEFAULT_PORTS[p.scheme]
    except ValueError:
        return False
    if f"{p.hostname.lower()}:{port}" in set(allow_hosts or ()):
        return True
    try:
        return bool((allow or is_public_url)(url))
    except Exception:  # noqa: BLE001 — fail closed
        return False


def printable(text) -> str:
    """`text` as it can be logged and sent: lone surrogates and control characters replaced."""
    clean = str(text).encode("utf-8", "replace").decode("utf-8")
    return "".join(c if c.isprintable() else "?" for c in clean)


def clip(text, n: int, secrets=()) -> str:
    """An error text as it may leave this machine: redacted first (the generic rules and the exact `secrets`, e.g.
    the profile's cookie values), then made printable, then cut to `n` characters. Cutting first could leave part
    of a secret that no rule recognises any more."""
    from scraper0.core.redact import Redactor
    return printable(Redactor(list(secrets or ())).text(str(text)) or "")[:n]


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


def _origin(url: str) -> str:
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


def _cookie_values(cookies) -> list[str]:
    """Rule 4 of P2.1: the values of the profile's cookies that are session data: a cookie whose name is a secret
    name, or whose value is at least 16 characters with no whitespace and at least one letter and one digit. A
    quoted value is kept with and without its quotes. Read on this machine; never sent, logged or stored."""
    from scraper0.core.redact import is_secret_name
    out: list[str] = []
    for c in cookies or []:
        name, value = str(c.get("name") or ""), str(c.get("value") or "")
        if not value:
            continue
        token_like = (len(value) >= 16 and not any(ch.isspace() for ch in value)
                      and any(ch.isalpha() for ch in value) and any(ch.isdigit() for ch in value))
        if not (is_secret_name(name) or token_like):
            continue
        out.append(value)
        if len(value) >= 2 and value[0] == value[-1] == '"':
            out.append(value[1:-1])
    return list(dict.fromkeys(out))


def _killed_stop(state: dict):
    """The safety stop of a run that ended as `job_timeout` although a safety page had latched, else None."""
    runner = state.get("runner")
    try:
        return runner.killed_stop(_running_step(state)) if runner is not None else None
    except Exception:  # noqa: BLE001 — read from another thread: the time limit is reported as it is
        return None


def _running_step(state: dict) -> str | None:
    """The top-level step a plan run was in: the first one with no outcome yet (else the last goto's)."""
    runner, plan = state.get("runner"), state.get("plan") or {}
    if runner is not None:
        try:
            done = dict(runner.stats.outcomes)
            for i, st in enumerate(plan.get("steps") or []):
                sid = (st.get("id") if isinstance(st, dict) else None) or str(i)
                if sid not in done:
                    return sid
        except Exception:  # noqa: BLE001 — read from another thread while the run goes on
            pass
    return state.get("step")


def _usage_copy(runner) -> dict | None:
    """The runner's `usage` counters (P3.4), copied; None when it has none."""
    try:
        usage = getattr(runner, "usage", None)
        return dict(usage) if isinstance(usage, dict) else None
    except Exception:  # noqa: BLE001 — read from another thread while the run goes on
        return None


def _partial_of(e: BaseException, code: str) -> dict | None:
    """LocalStop.partial (P3.4): the output a run built from what it had gathered when it stopped. Never for a stop
    on an address that is not the site's (url_blocked, off_site_redirect)."""
    partial = getattr(e, "partial", None)
    return partial if isinstance(partial, dict) and code not in NO_PARTIAL_CODES else None


def _committed(runner) -> bool:
    """Whether a write run started its commit click (P5.6): the engine's `committed_click`."""
    try:
        return bool(getattr(runner, "committed_click", False))
    except Exception:  # noqa: BLE001 — read from another thread while the run goes on
        return True                          # cannot tell: the outcome is unknown


def _capture_of(runner) -> dict | None:
    try:
        cap = getattr(runner, "capture", None)
        return cap if isinstance(cap, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _commit_step_id(plan: dict) -> str | None:
    for i, st in enumerate(plan.get("steps") or []):
        if isinstance(st, dict) and st.get("commit"):
            return st.get("id") or str(i)
    return None


def _host_port(url: str) -> str:
    try:
        p = urlsplit(url)
        return printable(f"{(p.hostname or '').lower()}:{p.port}" if p.port else (p.hostname or "").lower())
    except ValueError:
        return "?"


# ------------------------------------------------------------------ processes (the kill path)

def _processes() -> list[tuple[int, int, str]]:
    """(pid, parent pid, command line) of every process, or [] when they cannot be listed."""
    if os.name == "nt":
        return _windows_processes()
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


def _windows_processes() -> list[tuple[int, int, str]]:
    """`_processes` on Windows, which has no `ps`. A process keeps its parent's pid there after the parent ended, and
    Windows gives pids out again: a "parent" that started after its child is another process, so that row gets
    parent 0 and the kill path never takes a stranger for one of ours. A process of another user has no readable
    command line: it is listed with an empty one."""
    try:
        import psutil
        found = {}
        for proc in psutil.process_iter(["pid", "ppid", "cmdline", "create_time"]):
            i = proc.info
            found[i["pid"]] = (i["ppid"] or 0, " ".join(i["cmdline"] or []), i["create_time"] or 0.0)
    except Exception:  # noqa: BLE001
        return []
    rows = []
    for pid, (ppid, cmd, born) in found.items():
        parent = found.get(ppid)
        rows.append((pid, ppid if parent is not None and parent[2] <= born else 0, cmd))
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


_USER_DATA_DIR = re.compile(r"--user-data-dir=(.+?)(?= --|$)")
# macOS: these are symlinks into /private; a path spelt either way is the same directory, existing or not
_PRIVATE_ALIASES = ("/tmp", "/var", "/etc")


def _spellings(path: str) -> set[str]:
    """The ways a command line can name the directory `path`: as written, resolved, and with or without macOS's
    `/private` prefix. On Windows, where case and the slash's direction do not matter, in one normal form."""
    if os.name == "nt":
        out = {os.path.normcase(os.path.normpath(path))}
        try:
            out.add(os.path.normcase(os.path.realpath(path)))       # also turns an 8.3 name into the long one
        except (OSError, ValueError):
            pass
        return out
    out = {path.rstrip("/") or "/"}
    try:
        out.add(os.path.realpath(path))
    except (OSError, ValueError):
        pass
    for p in list(out):
        for alias in _PRIVATE_ALIASES:
            if p == alias or p.startswith(alias + "/"):
                out.add("/private" + p)
            elif p == "/private" + alias or p.startswith("/private" + alias + "/"):
                out.add(p[len("/private"):])
    return out


def profile_pids(profile_dir, rows=None) -> set[int]:
    """The browser processes running on this profile directory (`--user-data-dir=<it>`), whoever started them,
    under any spelling of it: as written, resolved through symlinks, or with/without `/private` on macOS."""
    rows = _processes() if rows is None else rows
    wanted = _spellings(os.path.abspath(os.fspath(profile_dir)))
    found = set()
    for pid, _, cmd in rows:
        for m in _USER_DATA_DIR.finditer(cmd):
            given = m.group(1).strip().strip("'\"")
            if given and _spellings(given) & wanted:
                found.add(pid)
                break
    return found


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


_CHROME_BINARIES = {
    "darwin": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
               str(Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome")],
    "linux": ["/opt/google/chrome/chrome", "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"],
    "win32": [os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
              os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
              os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe")],
}


def chrome_binary() -> str | None:
    """Installed Google Chrome's program file, or None."""
    import sys
    key = "linux" if sys.platform.startswith("linux") else sys.platform
    return next((b for b in _CHROME_BINARIES.get(key, []) if b and os.path.isfile(b)), None)


def plain_chrome_command(profile_dir) -> list[str] | None:
    """The command that opens installed Google Chrome on the runner's profile with NO automation attached, or None
    when Chrome is not installed. Used by `agent login` only: Google (and so "Continue with Google" on LinkedIn)
    refuses to sign in inside a browser driven by automation ("This browser or app may not be secure").

    The keychain/password-store switches match the ones Playwright passes, so cookies written here are encrypted
    with the same key the runner's own (automated) Chrome reads them with; without them the runner would find the
    profile signed out."""
    binary = chrome_binary()
    if binary is None:
        return None
    return [binary, f"--user-data-dir={Path(profile_dir)}", "--no-first-run", "--no-default-browser-check",
            "--use-mock-keychain", "--password-store=basic", "--new-window"]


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
        self.tab = None                   # the runner's own tab, reused by every job (see _GuardedContext)
        self.tab_busy = False
        self.window = threading.Event()   # the person asked to see or hide the window (LocalBrowser.show, hide)
        self.placed = 0.0                 # when the runner last moved its window, or began to (time.monotonic)


_IDLE_HTML = ("<!doctype html><title>scraper0 runner · idle</title><body style=\"font:15px system-ui;margin:3em;"
              "color:#444\"><h2>scraper0 runner</h2><p>Waiting for the next job. Jobs run in this tab, so the window "
              "never jumps in front of what you are doing.</p><p>You can minimise this window or move it to another "
              "desktop: jobs keep running. Closing it ends the current job; the next one opens it again.</p></body>")


class _ReusedTab:
    """The runner tab as a job sees it. Opening a new tab brings Chrome to the front (macOS activates the app), so
    every job runs in the same tab instead. What a job registers on the tab (listeners, routes) is removed when it
    "closes" the tab, which then goes back to an idle page (stopping the job's scripts) and waits for the next job.
    Anything else is the real Page's."""
    def __init__(self, w: _Worker, page):
        self._w, self._page = w, page
        self._listeners: list[tuple[str, object]] = []
        self._routes: list[tuple[object, object]] = []

    def __getattr__(self, name):
        return getattr(self._page, name)

    def on(self, event, handler):
        self._listeners.append((event, handler))
        return self._page.on(event, handler)

    def once(self, event, handler):
        self._listeners.append((event, handler))
        return self._page.once(event, handler)

    def remove_listener(self, event, handler):
        self._listeners = [(e, h) for e, h in self._listeners if not (e == event and h is handler)]
        return self._page.remove_listener(event, handler)

    def route(self, url, handler, *args, **kwargs):
        self._routes.append((url, handler))
        return self._page.route(url, handler, *args, **kwargs)

    def unroute(self, url, handler=None):
        self._routes = [(u, h) for u, h in self._routes if not (u == url and (handler is None or h is handler))]
        return self._page.unroute(url, handler)

    def close(self, *args, **kwargs):
        w, page = self._w, self._page
        if w.tab is not page:                 # already given back, or replaced
            return
        try:
            for event, handler in self._listeners:
                try:
                    page.remove_listener(event, handler)
                except Exception:  # noqa: BLE001 — not registered any more
                    pass
            for url, handler in self._routes:
                page.unroute(url, handler)
            self._listeners, self._routes = [], []
            page.goto("about:blank", timeout=10_000)
            page.set_content(_IDLE_HTML, timeout=5_000)
            w.tab_busy = False
        except Exception:  # noqa: BLE001 — a tab that cannot be reset is closed for real; the next job opens one
            w.tab, w.tab_busy = None, False
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass


def _stoppable(runner_cls, should_stop: Callable[[], object]):
    """`runner_cls` whose `cancelled` is also true as soon as `should_stop()` is (P3.7). The engine reads
    `cancelled` at every wait slice, checkpoint and step, so a stop the heartbeat thread learns of reaches the run
    without the run having to emit a note. `should_stop` is called on the browser thread; one that raises is
    read as false."""
    class Stoppable(runner_cls):
        _cancel_flag = False

        @property
        def cancelled(self) -> bool:
            if self._cancel_flag:
                return True
            try:
                if should_stop():
                    self._cancel_flag = True
            except Exception:  # noqa: BLE001 — a broken stop source never fails a run
                pass
            return self._cancel_flag

        @cancelled.setter
        def cancelled(self, value) -> None:
            self._cancel_flag = bool(value)

    Stoppable.__name__ = Stoppable.__qualname__ = f"Stoppable{runner_cls.__name__}"
    return Stoppable


def _mac_app_hidden(pids, hidden: bool) -> None:
    """macOS: hide the app of one of `pids` (the runner's own Chrome, never the person's: it is another process), so
    the app they were using is in front again; or show it. Chrome takes the keyboard when it starts, and keeps it when
    its only window is minimised. Asked of AppKit directly: no permission is needed for this. Best effort."""
    if sys.platform != "darwin":
        return
    try:
        import ctypes
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.restype = objc.sel_registerName.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = objc.sel_registerName.argtypes = [ctypes.c_char_p]
        address = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
        find = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)(address)
        tell = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(address)
        for pid in pids:
            app = find(objc.objc_getClass(b"NSRunningApplication"),
                       objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"), pid)
            if app:                                  # nil for Chrome's helper processes
                tell(app, objc.sel_registerName(b"hide" if hidden else b"unhide"))
    except Exception:  # noqa: BLE001 — the window is minimised or restored all the same
        pass


def _mac_chromes() -> list[tuple[int, bool]]:
    """macOS: every open Google Chrome as (pid, whether it is in front), the one that started first at the top. That
    one gets every click on Chrome's icon and every link the person opens, whatever profile it runs on."""
    try:
        out = subprocess.run(["/usr/bin/lsappinfo", "list"], capture_output=True, text=True, timeout=10,
                             check=False).stdout
    except Exception:  # noqa: BLE001
        return []
    found = []
    for app in re.split(r"(?m)^\s*\d+\) ", out):              # listed in the order they started
        pid = re.search(r"(?m)^\s*pid = (\d+)", app)
        if pid and '\n    bundleID="com.google.Chrome"\n' in app:
            found.append((int(pid.group(1)), "(in front)" in app.split("\n", 1)[0]))
    return found


OFF_SCREEN = -20000     # left of any monitor (Windows itself parks minimised windows at -32000)


def _windows_keyboard_back(pids) -> None:
    """Windows: when the runner's Chrome is the window in use, hand the keyboard to the window behind it, the one that
    was in use before. Only the program in use may choose the next one, so this thread shares its input for that
    moment. Minimising Chrome would do it too, but a tab opened just then gets a page a few pixels high, on which
    nothing can be clicked. Looked at again, as Chrome may still be coming to the front. Best effort."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        user32, kernel32, dwm = (ctypes.WinDLL(name) for name in ("user32", "kernel32", "dwmapi"))
        user32.GetForegroundWindow.restype = user32.GetWindow.restype = wintypes.HWND

        def owner(window) -> tuple[int, int]:
            pid = wintypes.DWORD()
            thread = user32.GetWindowThreadProcessId(wintypes.HWND(window), ctypes.byref(pid))
            return pid.value, thread

        def usable(window) -> bool:
            cloaked = wintypes.DWORD()                           # a suspended app's window: "visible", but not there
            dwm.DwmGetWindowAttribute(wintypes.HWND(window), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            handle = wintypes.HWND(window)
            return bool(user32.IsWindowVisible(handle) and user32.IsWindowEnabled(handle) and not cloaked.value
                        and not user32.IsIconic(handle) and user32.GetWindowTextLengthW(handle)
                        and owner(window)[0] not in pids)
        end, calm = time.monotonic() + 4, 0
        while calm < 3 and time.monotonic() < end:
            window = user32.GetForegroundWindow()
            pid, thread = owner(window)
            calm = 0 if pid in pids else calm + 1
            if pid in pids:
                behind = user32.GetWindow(wintypes.HWND(window), 2)                # 2: the next one down
                while behind and not usable(behind):
                    behind = user32.GetWindow(wintypes.HWND(behind), 2)
                me = kernel32.GetCurrentThreadId()
                if behind and user32.AttachThreadInput(me, thread, True):
                    try:
                        user32.SetForegroundWindow(wintypes.HWND(behind))
                    finally:
                        user32.AttachThreadInput(me, thread, False)
            time.sleep(0.05)
    except Exception:  # noqa: BLE001 — the window is out of sight all the same
        pass


class _GuardedContext:
    """What render_in_context gets as its context: every tab it opens has the guards in place before it navigates
    anywhere."""
    def __init__(self, owner: LocalBrowser, worker: _Worker, ctx):
        self._owner, self._w, self._ctx = owner, worker, ctx

    @property
    def pages(self):
        return self._ctx.pages

    def __getattr__(self, name):             # anything else (cookies, route, …) is the real context's
        return getattr(self._ctx, name)

    def new_page(self):
        """The runner tab when it is free (a _ReusedTab: no new tab, so the window does not come to the front);
        a new guarded tab otherwise (the first job after the person closed the tab, or a second tab in one job)."""
        w = self._w
        if w.tab is not None and not w.tab_busy:
            try:
                closed = w.tab.is_closed()
            except Exception:  # noqa: BLE001
                closed = True
            if not closed:
                w.tab_busy = True
                return _ReusedTab(w, w.tab)
            w.tab = None
        w.opening = True                     # the "page" event must not guard this tab a second time
        w.placed = time.monotonic()          # the tab brings Chrome to the front: not a click (_give_clicks_back)
        try:
            page = self._ctx.new_page()
        finally:
            w.opening = False
        try:
            self._owner._guard(w, page)
        except Exception:
            page.close()                     # never navigate a tab the guard is not on
            raise
        if self._owner.hidden:
            self._owner._place_window(w)     # a new tab brings a minimised window back
        if w.tab is None:                    # it becomes the runner tab
            w.tab, w.tab_busy = page, True
            return _ReusedTab(w, page)
        return page


class LocalBrowser:
    def __init__(self, profile_dir, browser: str = "auto", headless: bool = False, allow_hosts: tuple[str, ...] = (),
                 allow=None, pace_scale: float = 1.0, tz: str | None = None, tmp_dir=None, hidden: bool = False):
        """`tz` (tests only, P5.2): an IANA zone set as Chrome's `timezone_id` and as the plan engine's conversion
        zone; None (the runner) leaves both to the machine's own zone. `tmp_dir`: where an upload's image is
        downloaded (default `<home>/tmp/`, beside the profile). `hidden`: keep the window out of sight until `show()`;
        pages load, scroll and draw in it as in a visible one."""
        if browser not in ("auto", "chrome", "chromium"):
            raise ValueError("browser must be auto, chrome or chromium")
        if tz is not None:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)                                  # an unknown zone is refused now, not mid-run
        self.tz = tz
        self.profile_dir = Path(profile_dir)
        self.tmp_dir = Path(tmp_dir) if tmp_dir is not None else self.profile_dir.parent / "tmp"
        self.browser, self.headless = browser, headless
        self.hidden = hidden
        self.allow_hosts = frozenset(parse_allow_host(h) for h in allow_hosts)
        self._allow = allow or is_public_url
        self.pace_scale = clamp_pace_scale(pace_scale)    # only for --allow-host sites (A63): see pace_scale_for
        self.scaled_hosts = frozenset(h for h in self.allow_hosts if is_local_host(h))   # never a public host
        self.channel: str | None = None           # what is running: "chrome" | "chromium"
        self.restarts = 0                         # how many times a wedged browser was killed
        self._lock = threading.Lock()
        self._hiding = threading.Lock()           # held while the app is hidden or shown (macOS): the last wish wins
        self._w: _Worker | None = None
        self._used = 0.0                          # when the last call ended (time.monotonic)
        self._host_ok: dict[str, bool] = {}
        self._cookie_cache: dict[str, list[str]] = {}     # site host → its session cookie values (in memory only)
        self._downloads: list[str] = []                   # the images an upload step downloaded during this run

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

    def pace_scale_for(self, base_url: str) -> float:
        """The pace scale of a job on `base_url`: `pace_scale` when the site's exact HOST:PORT is one of
        `allow_hosts` (the agent's own --allow-host: tests and demos) AND that host is localhost or a loopback or
        private IP literal (`is_local_host`), else 1.0, so a real site such as LinkedIn is always paced in full
        (A63), even when it is given as an --allow-host."""
        if self.pace_scale >= 1.0 or not self.scaled_hosts:
            return 1.0
        try:
            p = urlsplit(base_url or "")
            if not p.hostname:
                return 1.0
            port = p.port or _DEFAULT_PORTS.get(p.scheme.lower(), 0)
        except ValueError:
            return 1.0
        hostname = p.hostname.lower()
        if ":" in hostname:                        # an IPv6 literal: --allow-host writes it as [addr]:port
            hostname = f"[{hostname}]"
        return self.pace_scale if f"{hostname}:{port}" in self.scaled_hosts else 1.0

    def run_plan(self, plan: dict, input: dict, base_url: str, timeout_s: float = 90,
                 progress: Callable[[str, dict], object] | None = None, budget: int | None = None,
                 should_stop: Callable[[], object] | None = None, write: dict | None = None):
        """Run a checked lookup plan in ONE new tab of the profile's window, with the Phase 1 guards, zero AI and
        login="report" → `agent.plans.PlanRun`. Raises RenderError with the runner code: the plan's own LocalStop
        (runner_needs_login, url_blocked, off_site_redirect) with its step; job_timeout when the plan ran out of time
        (or, past timeout_s + 15 s, when it wedged the browser, which is then killed as for renders); plan_failed
        with the failed step for any other plan error. `progress(message, data)` is called on the browser thread for
        each step note; when it returns true the run stops at its next step (cancelled).

        `should_stop()` (P3.7) is the stop source that needs no note: the engine reads it at every check it makes
        (each wait slice of at most 250 ms, each checkpoint, each step), so a cancel or an expired job that the
        agent's heartbeat learns of stops the run within a beat even while a collector emits no note; the run then
        ends as `cancelled`, with its partial output and usage.

        Phase 3 (P3.4, P3.8): `budget` is the job's page budget (`budget_page_loads`: a goto past it stops the run
        as `page_budget`); the plan's pace runs at `pace_scale_for(base_url)`. The safety stops of the plan's
        `safety` block (site_rate_limited, site_captcha, site_checkpoint, runner_needs_login,
        runner_session_missing, site_http_error) come through as their codes. Every RenderError of a run carries
        `usage` (when the run started) and `partial` (the output gathered before a stop, when there is one); a
        PlanRun carries `usage`.

        Phase 5 (P5.10): `write = {"dry_run": bool, "on_commit": Callable[[], None]}` runs a local write plan.
        `on_commit` is called on this browser's thread after the commit target is found and before the click
        (anything it raises means nothing was clicked); a dry run stops at the commit step without calling it
        (`PlanRun.output` is the dry-run output, `PlanRun.capture` its evidence). An upload step's image is
        downloaded here through this browser's guard. A write's RenderError carries `committed` (the commit click
        was started: the outcome is unknown) and `capture` (the evidence, redacted on this machine); a failure
        after the click that is not a runner stop is `verify_failed`."""
        state: dict = {"runner": None, "step": None, "url": None, "plan": plan}
        try:
            return self._call(lambda w: self._run_plan(w, plan, input, base_url, float(timeout_s), progress, state,
                                                       budget, should_stop, write),
                              float(timeout_s) + PLAN_GRACE_S, "job_timeout",
                              f"the plan did not finish within {timeout_s:g}s", {"url": base_url})
        except RenderError as e:
            if e.code == "job_timeout" and e.step is None:
                e.step = _running_step(state)
                e.evidence = {"url": state.get("url") or base_url}
            if e.usage is None and state.get("runner") is not None:     # a wedged run: what it had counted
                e.usage = _usage_copy(state["runner"])
            if write is not None:
                e.committed = bool(e.committed or _committed(state.get("runner")))
            stop = _killed_stop(state) if e.code == "job_timeout" else None
            if stop is not None:                 # the account must be left alone, not just this job given up
                raise RenderError(stop.code, stop.message, stop.evidence, step=stop.step,
                                  partial=_partial_of(stop, stop.code), usage=e.usage,
                                  committed=e.committed) from None
            raise

    def cookie_secrets(self, url: str) -> list[str]:
        """The profile's session cookie values for `url`'s site (rule 4 of P2.1), as exact values for the job's
        redactor. Read from the open window when there is one (never starts a browser), else the values remembered
        at the end of the last job on that site. Never sent or logged."""
        key = _site_key(url)[1] if url else ""
        fresh: list[str] = []
        w = self._w
        if (w is not None and w.ctx is not None and not w.closed and not w.abandoned and w.thread is not None
                and w.thread.is_alive()):
            try:
                fresh = self._call(lambda w: _cookie_values(w.ctx.cookies([url])) if w.ctx is not None else [],
                                   COOKIE_READ_S, "browser_unavailable", "the profile's cookies could not be read") or []
            except Exception:  # noqa: BLE001 — the remembered values stand in
                fresh = []
        if fresh and key:
            self._cookie_cache[key] = fresh
        return list(dict.fromkeys([*self._cookie_cache.get(key, []), *fresh]))

    def sign_in(self, descriptor: dict, timeout_s: float = 600, poll_s: float = 2.0,
                on_wait: Callable[[], None] | None = None) -> bool:
        """`agent login`: open a guarded tab at `check_url` and evaluate `logged_in` (up to 15 s). Signed in → True
        at once (`on_wait` is not called). Otherwise go to `sign_in_url`, bring the window to the front, call
        `on_wait()`, and every `poll_s` evaluate `logged_in` (no wait) on every tab of the window that is on the site.
        → True once it passes; False after `timeout_s`, or when every tab of the window was closed. Nothing of the
        tabs is sent anywhere. Raises RenderError (url_blocked, browser_unavailable)."""
        sign_in_url, check_url = descriptor.get("sign_in_url"), descriptor.get("check_url")
        cond = descriptor.get("logged_in")
        if not isinstance(cond, dict):
            raise RenderError("invalid_plan", "the sign-in descriptor has no logged_in condition")
        for u in (check_url, sign_in_url):
            check_job_url(u)
        base_url = descriptor.get("base_url") or _origin(check_url)
        for u in (check_url, sign_in_url):
            if not self.allowed(u):
                raise RenderError("url_blocked", "the sign-in address is not a public address as seen from this "
                                  "machine", {"url": printable(u)})
        site, hidden = {"base_url": str(base_url).rstrip("/")}, self.hidden
        if self._call(lambda w: self._sign_in_open(w, check_url, sign_in_url, cond, site), SIGN_IN_OPEN_S,
                      "browser_unavailable", "the sign-in page did not open in time"):
            return True
        if on_wait is not None:
            on_wait()
        try:
            return self._sign_in_wait(cond, site, timeout_s, poll_s)
        finally:
            if hidden:
                self.hide()

    def _sign_in_wait(self, cond: dict, site: dict, timeout_s: float, poll_s: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(max(0.05, float(poll_s)), left))
            state = self._call(lambda w: self._sign_in_poll(w, cond, site), SIGN_IN_CHECK_S, "browser_unavailable",
                               "the browser stopped answering")
            if state == "ok":
                return True
            if state == "closed":
                return False

    def show(self) -> None:
        """Bring the window to the front, from any thread and without waiting. Only the browser's own thread may talk
        to it: a running plan does it at its next check (at most 250 ms away), an idle browser at once, and a page
        render, which has no checks, when it ends."""
        self._ask_window(hidden=False)

    def hide(self) -> None:
        """Put the window out of sight and keep it so (one opened later too), until `show()`. Called like `show()`."""
        self._ask_window(hidden=True)

    def _ask_window(self, hidden: bool) -> None:
        with self._hiding:
            self.hidden = hidden
        w = self._w
        if w is None or w.thread is None or not w.thread.is_alive():
            if not hidden:
                self._post(self._ensure_ctx)      # closed between two jobs (make_way): open it to be seen
            return
        w.placed = time.monotonic()               # still in front until its thread gets to it: not a click
        w.window.set()
        w.q.put((self._window_if_asked, {}, threading.Event()))

    def _window_if_asked(self, w: _Worker) -> None:
        if w.window.is_set():
            w.window.clear()
            self._place_window(w)

    def _place_window(self, w: _Worker) -> None:
        """Put the window away when it is to be hidden, else bring it back and to the front. Away is minimised, but on
        Windows it is beyond the edge of the screen: Chrome hardly draws a minimised window there, so pages that load
        more as they are scrolled stop doing it (half the posts were missing). On a Mac it draws as before."""
        if self.headless or w.ctx is None or w.closed or w.abandoned:
            return
        w.placed = time.monotonic()
        try:
            page = w.tab or w.ctx.pages[0]
            cdp = w.ctx.new_cdp_session(page)
            try:
                window = cdp.send("Browser.getWindowForTarget")
                bounds = window.get("bounds") or {}

                def place(**to):
                    cdp.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": to})
                away = bounds.get("windowState") == "minimized" or bounds.get("left", 0) <= OFF_SCREEN / 2
                if self.hidden and not away:
                    if os.name == "nt":
                        if bounds.get("windowState") != "normal":       # only a normal window can be moved
                            place(windowState="normal")
                        place(left=OFF_SCREEN, top=0, width=1280, height=900)
                    else:
                        place(windowState="minimized")
                elif not self.hidden and away:
                    if bounds.get("windowState") == "minimized":
                        place(windowState="normal")
                    if bounds.get("left", 0) <= OFF_SCREEN / 2:
                        place(left=60, top=40, width=1280, height=900)
            finally:
                cdp.detach()
            self._hide_app(w)
            w.placed = time.monotonic()
            if self.hidden:
                _windows_keyboard_back(w.browser_pids)
            else:
                page.bring_to_front()
        except Exception:  # noqa: BLE001 — the window is gone, or a page is in the way: nothing to show or hide
            pass

    def _hide_app(self, w: _Worker) -> None:
        """macOS: the runner's Chrome as an app, hidden or shown as it was last asked."""
        with self._hiding:
            _mac_app_hidden(w.browser_pids, self.hidden)

    def in_the_way(self) -> bool:
        """macOS: whether the runner's hidden Chrome gets, or would get if it opened now, the clicks on Chrome's icon
        and the links the person opens. macOS gives them to the Chrome that started first, so when that is the
        runner's the person cannot reach their own (after a restart the runner is always first)."""
        if sys.platform != "darwin" or self.headless or not self.hidden:
            return False
        chromes, w = _mac_chromes(), self._w
        return not chromes or (w is not None and chromes[0][0] in w.browser_pids)

    def make_way(self) -> None:
        """Between jobs: close a window that is in the way. The next job opens it again."""
        if self._w is not None and time.monotonic() - self._used >= LINGER_S and self.in_the_way():
            self.close()

    def _give_clicks_back(self, w: _Worker) -> None:
        """macOS, on its own thread while the window is open: when the runner's hidden Chrome comes back to the front,
        the person clicked Chrome's icon or a link. Put it away again and open their own Chrome. What the runner does
        itself also brings it there (its start, a new tab, being shown): each sets `w.placed`, and from then on it has
        to be seen to leave the front before coming back counts."""
        left, back = None, 0        # the `placed` it was seen to leave the front with; looks it is back
        while not (w.closed or w.abandoned or w.ctx is None):
            chromes = _mac_chromes()
            first = bool(chromes) and chromes[0][0] in w.browser_pids
            if not (first and chromes[0][1] and self.hidden):
                left, back = w.placed, 0
            elif left != w.placed:                            # the runner's own doing, and it may stay a while
                back = 0
                self._hide_app(w)
            else:
                back += 1
                binary = chrome_binary()
                if back == 2 and binary and self.hidden:      # one look can be a tab that is just being opened
                    self._hide_app(w)                         # at once; hide() waits for the browser's own thread
                    self.hide()                               # the click also restored the minimised window
                    subprocess.run(["/usr/bin/open", "-n", "-a", str(Path(binary).parents[2])], capture_output=True,
                                   check=False)
            time.sleep(1 if first else 10)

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
            self._host_ok[key] = guard_allows(url, self.allow_hosts, self._allow)
        return self._host_ok[key]

    # ---------------------------------------------------------------- worker
    def _submit(self, fn, timeout_s: float, timeout_code: str, timeout_message: str, evidence: dict | None = None):
        """Run `fn()` on the worker thread (tests reach the context this way)."""
        return self._call(lambda _w: fn(), timeout_s, timeout_code, timeout_message, evidence)

    def _call(self, fn, timeout_s: float, timeout_code: str, timeout_message: str, evidence: dict | None = None):
        """Run `fn(worker)` on the worker thread and wait for it. Past `timeout_s` the browser is taken for dead:
        it is killed from this thread and the worker abandoned, so one wedged page cannot hold every later job."""
        w, box, done = self._post(fn)
        in_time = done.wait(timeout_s)
        self._used = time.monotonic()
        if not in_time:
            self._kill(w)
            raise RenderError(timeout_code, timeout_message, evidence)
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def _post(self, fn) -> tuple[_Worker, dict, threading.Event]:
        """Give `fn(worker)` to the worker thread, a new one when there is none. → (worker, answer, done)."""
        box: dict = {}
        done = threading.Event()
        with self._lock:
            w = self._w
            if w is None or w.thread is None or not w.thread.is_alive():
                w = self._w = _Worker()
                w.thread = threading.Thread(target=self._run, args=(w,), name="agent-browser", daemon=True)
                w.thread.start()
            w.q.put((fn, box, done))
        return w, box, done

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
                    box["error"] = RenderError("render_failed", f"{type(e).__name__}: {clip(e, 300)}")
                finally:
                    done.set()
                if w.abandoned:
                    return
        finally:
            self._shutdown(w)

    def _runner_tab(self):
        w = self._w
        return w.tab if w is not None else None

    def _shutdown(self, w: _Worker):
        ctx, pw, w.ctx, w.pw = w.ctx, w.pw, None, None
        w.tab, w.tab_busy = None, False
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
            raise RenderError("browser_unavailable", f"playwright is not installed: {clip(e, 200)}") from None
        self.profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        me = os.getpid()
        children_before = {pid for pid, ppid, _ in _processes() if ppid == me}
        try:
            w.pw = sync_playwright().start()
        except Exception as e:  # noqa: BLE001
            raise RenderError("browser_unavailable", f"playwright could not start: {clip(e, 200)}") from None
        channels = {"auto": ["chrome", "chromium"], "chrome": ["chrome"], "chromium": ["chromium"]}[self.browser]
        errors = []
        for channel in channels:
            # service workers are refused: one would outlive the job in the profile and make requests no guard sees
            kwargs: dict = {"headless": self.headless, "service_workers": "block"}
            if channel == "chrome":
                kwargs["channel"] = "chrome"
            if self.tz:
                kwargs["timezone_id"] = self.tz         # tests only (P5.2): the runner keeps the machine's zone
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
            w.tab, w.tab_busy = None, False
            self._adopt_first_tab(w)
            if self.hidden or os.name == "nt":      # (Chrome may reopen where it was closed: out of sight)
                self._place_window(w)
            if sys.platform == "darwin" and not self.headless:
                threading.Thread(target=self._give_clicks_back, args=(w,), name="agent-clicks", daemon=True).start()
            return w.ctx
        self._shutdown(w)
        raise RenderError("browser_unavailable",
                          "the browser could not start (is Chrome installed, or is the profile open in another "
                          "process? `uv run playwright install chromium` installs the fallback). " + "; ".join(errors))

    def _adopt_first_tab(self, w: _Worker) -> None:
        """The blank tab Chrome opens with the window becomes the runner tab (guarded, showing the idle page), so
        not even the first job opens a tab."""
        try:
            blank = [p for p in w.ctx.pages if (p.url or "about:blank") == "about:blank"]
            if not blank:
                return
            page = blank[0]
            self._guard(w, page)
            page.set_content(_IDLE_HTML, timeout=5_000)
            w.tab = page
        except Exception:  # noqa: BLE001 — the first job opens a tab instead
            w.tab = None

    def _alive(self, w: _Worker, ctx) -> bool:
        """Whether the window can still open a tab (the person may have closed it). The runner tab still being
        open answers it without opening one (which would bring the window to the front)."""
        if w.closed or w.abandoned:
            return False
        try:
            if w.tab is not None and not w.tab.is_closed():
                return True
        except Exception:  # noqa: BLE001
            pass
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
            if self.hidden and page.opener() is not None:
                self._place_window(w)        # a new tab brings a minimised window back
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
            extra = [p for p in ctx.pages if not any(p is b for b in before) and p is not self._runner_tab()]
        except Exception:  # noqa: BLE001
            extra = []
        for page in extra:
            try:
                page.close()
            except Exception:  # noqa: BLE001 — it closed itself
                pass

    def _site_secrets(self, ctx, url: str) -> list[str]:
        """The site's cookie values for redacting an error text on the worker thread: those remembered from the last
        job, and those of the open window when it still answers."""
        values = list(self._cookie_cache.get(_site_key(url)[1], [])) if url else []
        try:
            values += _cookie_values(ctx.cookies([url]))
        except Exception:  # noqa: BLE001 — the window is gone: the remembered values and the generic rules
            pass
        return values

    def _remember_cookies(self, ctx, url: str) -> None:
        try:
            values = _cookie_values(ctx.cookies([url]))
        except Exception:  # noqa: BLE001 — the window is gone
            return
        if values:
            self._cookie_cache[_site_key(url)[1]] = values

    def _landing(self, w: _Worker, base_url: str, url: str, page_url: str | None, sid: str | None) -> None:
        """Where a plan's tab is now must be a public page of the site (LocalStop otherwise)."""
        from scraper0.core.action_plans import LocalStop
        if not page_url or page_url.startswith(_ERROR_PAGES):
            if w.blocked_nav:
                raise LocalStop("url_blocked", "the page redirected to an address that is not public", step=sid,
                                evidence={"url": printable(url)})
            return                                        # a goto that failed: the plan's own error says so
        if not self.allowed(page_url):
            raise LocalStop("url_blocked", "the page ended on an address that is not public", step=sid,
                            evidence={"url": printable(url)})
        if not on_site(base_url, page_url):
            raise LocalStop("off_site_redirect",
                            f"the page left {_host_port(base_url)} and ended on {_host_port(page_url)}, which is "
                            "another site; nothing of it was returned", step=sid,
                            evidence={"url": printable(url), "final_url": printable(page_url)})

    def download_image(self, url: str, max_bytes: int | None = None, max_mb=None, **_ignored) -> tuple[str, str]:
        """An upload step's image (P5.3, A88), downloaded on this machine through this browser's guard: every hop
        passes `check_job_url` and then `allowed` (the SSRF predicate with this machine's DNS, `--allow-host`
        honoured); no cookie, credential or header of the person's is sent (no proxy or netrc either); at most
        `max_bytes` (else `max_mb`, else 10 MB: the engine holds the file to the step's own `max_mb` afterwards);
        `Content-Type` one of JPEG, PNG, GIF or WebP and the file's first bytes the same type. Saved to a temp file
        under `tmp_dir` (0700) → (its path, its content type); the engine deletes it when the run ends, and so
        does this browser. Raises PlanError("the image could not be used: …")."""
        import httpx

        from scraper0 import __version__
        from scraper0.core.plans import PlanError

        def refuse(why: str):
            raise PlanError(f"the image could not be used: {why}")
        if max_bytes is None:
            try:
                mb = float(max_mb) if max_mb is not None else IMAGE_MAX_MB_LIMIT
            except (TypeError, ValueError):
                mb = IMAGE_MAX_MB_LIMIT
            max_bytes = int(min(max(mb, 0.001), IMAGE_MAX_MB_LIMIT) * 1024 * 1024)
        max_bytes = min(int(max_bytes), IMAGE_MAX_MB_LIMIT * 1024 * 1024)
        current = url
        try:
            with httpx.Client(timeout=IMAGE_TIMEOUT_S, follow_redirects=False, trust_env=False,
                              headers={"User-Agent": f"scraper0-agent/{__version__}", "Accept": "image/*"}) as http:
                for _ in range(IMAGE_HOPS + 1):
                    try:
                        check_job_url(current)
                    except RenderError as e:
                        refuse(e.message.replace("the URL was refused before the browser opened it: ", "its URL "))
                    if not self.allowed(current):
                        refuse("its address is not a public address as seen from this machine")
                    with http.stream("GET", current) as resp:
                        if resp.is_redirect and resp.headers.get("location"):
                            current = urljoin(current, resp.headers["location"])
                            continue
                        if resp.status_code != 200:
                            refuse(f"the download answered HTTP {resp.status_code}")
                        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                        if ctype not in IMAGE_TYPES:
                            refuse(f"it is not a JPEG, PNG, GIF or WebP image (Content-Type {printable(ctype)[:60]!r})")
                        declared = resp.headers.get("content-length")
                        if declared and declared.isdigit() and int(declared) > max_bytes:
                            refuse(f"it is over {max_bytes // (1024 * 1024) or 1} MB")
                        self.tmp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        try:
                            os.chmod(self.tmp_dir, 0o700)
                        except OSError:
                            pass
                        fd, path = tempfile.mkstemp(prefix="s0_image_", suffix=IMAGE_TYPES[ctype],
                                                    dir=str(self.tmp_dir))
                        size, head = 0, b""
                        try:
                            with os.fdopen(fd, "wb") as f:
                                for chunk in resp.iter_bytes(65536):
                                    size += len(chunk)
                                    if size > max_bytes:
                                        refuse(f"it is over {max_bytes // (1024 * 1024) or 1} MB")
                                    if len(head) < 16:
                                        head += chunk[:16 - len(head)]
                                    f.write(chunk)
                            if image_kind(head) != ctype:
                                refuse(f"its content is not the {ctype} its Content-Type says")
                        except BaseException:
                            try:
                                os.unlink(path)
                            except OSError:
                                pass
                            raise
                        self._downloads.append(path)
                        return path, ctype
                refuse("it redirected too many times")
        except httpx.HTTPError as e:
            refuse(f"the download failed ({type(e).__name__})")
        raise AssertionError("unreachable")

    def _forget_downloads(self) -> None:
        paths, self._downloads = self._downloads, []
        for path in paths:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _run_plan(self, w: _Worker, plan: dict, input: dict, base_url: str, timeout_s: float, progress, state: dict,
                  budget: int | None = None, should_stop: Callable[[], object] | None = None,
                  write: dict | None = None):
        try:
            return self._run_plan_inner(w, plan, input, base_url, timeout_s, progress, state, budget, should_stop,
                                        write)
        except RenderError as e:
            if write is not None:
                runner = state.get("runner")
                e.committed = bool(e.committed or _committed(runner))
                if e.capture is None:
                    e.capture = _capture_of(runner)
            raise
        finally:
            self._forget_downloads()

    def _run_plan_inner(self, w: _Worker, plan: dict, input: dict, base_url: str, timeout_s: float, progress,
                        state: dict, budget: int | None = None, should_stop: Callable[[], object] | None = None,
                        write: dict | None = None):
        from scraper0.agent.plans import PlanRun, has_collect
        from scraper0.core.action_plans import ActionRunner, LocalStop, has_session
        from scraper0.core.plans import PlanError
        self._host_ok = {}                # every job resolves names again
        w.blocked_nav = []
        site_desc = _host_port(base_url)

        def on_goto(sid: str, url: str) -> None:
            state["step"], state["url"] = sid, url
            try:
                check_job_url(url)
                same_site_url(url, base_url)
            except (RenderError, ValueError):
                raise LocalStop("url_blocked", f"the plan tried to open {printable(url)[:300]}, which is not a page "
                                f"of {base_url}", step=sid, evidence={"url": printable(url)}) from None
            if not self.allowed(url):
                raise LocalStop("url_blocked", f"the plan tried to open {printable(url)[:300]}, which is not a public "
                                "address as seen from this machine", step=sid, evidence={"url": printable(url)})
            w.blocked_nav = []

        def after_goto(sid: str, url: str, page_url: str) -> None:
            state["url"] = page_url or url
            self._landing(w, base_url, url, page_url, sid)

        runner = None

        def on_progress(message, data=None) -> None:
            if progress is None:
                return
            try:
                if progress(message, data or {}) and runner is not None:
                    runner.cancelled = True
            except Exception:  # noqa: BLE001 — a progress message is never worth a failed plan
                pass

        ctx = self._ensure_ctx(w)
        before, routed = [], None
        try:
            before = list(ctx.pages)
            def check():                          # called on this thread at every check the engine makes
                self._window_if_asked(w)
                return should_stop() if should_stop is not None else False
            runner_cls = _stoppable(ActionRunner, check)
            extra: dict = {}
            if self.tz:
                from zoneinfo import ZoneInfo
                extra["local_tz"] = ZoneInfo(self.tz)
            if write is not None:
                extra.update(self._write_kwargs(plan, write, ctx, base_url))
            runner = runner_cls(plan, input, None, ai=None, state=None, progress=on_progress,
                                  site={"base_url": base_url}, login="report", on_goto=on_goto, after_goto=after_goto,
                                  deadline_s=timeout_s, budget_page_loads=budget,
                                  pace_scale=self.pace_scale_for(base_url), **extra)
            state["runner"] = runner
            handler = self._on_route
            ctx.route("**/*", handler)
            routed = handler
            output = runner.run_in_context(_GuardedContext(self, w, ctx), self.allowed)
            final = getattr(runner, "final_url", None) or ""
            self._landing(w, base_url, state.get("url") or base_url, final, None)
        except LocalStop as e:
            if e.code == "cancelled":
                raise RenderError("cancelled", "the job was cancelled while the plan was running",
                                  partial=_partial_of(e, "cancelled"), usage=_usage_copy(runner)) from None
            raise RenderError(e.code, e.message, e.evidence, step=e.step, partial=_partial_of(e, e.code),
                              usage=_usage_copy(runner)) from None
        except PlanError as e:
            where = {"url": printable(getattr(runner, "final_url", None) or state.get("url") or base_url)}
            usage, partial = _usage_copy(runner), _partial_of(e, "")
            if w.abandoned:
                raise RenderError("job_timeout", f"the plan did not finish within {timeout_s:g}s", where,
                                  step=_running_step(state), usage=usage) from None
            if runner is not None and runner.cancelled:
                raise RenderError("cancelled", "the job was cancelled while the plan was running", partial=partial,
                                  usage=usage) from None
            if "ran out of time" in str(e):
                raise RenderError("job_timeout", f"the plan did not finish within {timeout_s:g}s", where,
                                  step=_running_step(state), partial=partial, usage=usage) from None
            if w.blocked_nav:             # a goto the guard refused (or a redirect of it): not a page that failed
                raise RenderError("url_blocked", "the page redirected to an address that is not public",
                                  {"url": printable(state.get("url") or base_url)}, step=_running_step(state),
                                  usage=usage) from None
            step = (runner.stats.failed_step if runner is not None else None) or _running_step(state)
            code = "plan_failed"
            if write is not None and _committed(runner) and step != _commit_step_id(plan):
                code = "verify_failed"            # P5.6: after the click, the result was not found (A82)
            raise RenderError(code, clip(e, 500, self._site_secrets(ctx, base_url)) or "the plan failed", where,
                              step=step, usage=usage) from None
        except RenderError as e:
            if e.usage is None:
                e.usage = _usage_copy(runner)
            raise
        except Exception as e:  # noqa: BLE001 — the tab or the window was closed, or Playwright failed
            if w.abandoned:
                raise RenderError("job_timeout", f"the plan did not finish within {timeout_s:g}s",
                                  {"url": printable(state.get("url") or base_url)}, step=_running_step(state),
                                  usage=_usage_copy(runner)) from None
            alive = self._alive(w, ctx)
            secrets = self._site_secrets(ctx if alive else None, base_url)
            if not alive:
                self._shutdown(w)         # the window is gone: the next job reopens it
            raise RenderError("plan_failed", f"the plan could not run on {site_desc}: {type(e).__name__}: "
                              f"{clip(str(e).strip(), 200, secrets)}",
                              {"url": printable(state.get("url") or base_url)},
                              step=_running_step(state), usage=_usage_copy(runner)) from None
        finally:
            if w.ctx is ctx and not w.abandoned:
                self._remember_cookies(ctx, base_url)
                self._tidy(ctx, before, routed)
        stats = runner.stats.as_dict()
        calls = [c for c in (getattr(runner, "calls", None) or []) if isinstance(c, dict)]
        return PlanRun(output=output if isinstance(output, dict) else {},
                       session="ok" if has_session(plan) else None, final_url=final, calls=calls, stats=stats,
                       usage=_usage_copy(runner) or {}, collect=has_collect(plan),
                       capture=_capture_of(runner) if write is not None else None)

    def _write_kwargs(self, plan: dict, write: dict, ctx, base_url: str) -> dict:
        """The ActionRunner arguments of a local write (P5.10): the handshake as `on_commit`, `dry_run`, this
        browser's guarded image download, and `on_failure` → `agent.evidence.capture` with a redactor of the
        site's session cookie values (strip on the machine, P5.9)."""
        from scraper0.agent import evidence
        from scraper0.core.redact import Redactor
        spec = plan.get("evidence") if isinstance(plan.get("evidence"), dict) else None

        def on_failure(page, step_id, code):
            red = Redactor(self._site_secrets(ctx, base_url))
            return evidence.capture(page, spec, red, step_id, str(code or ""), "")
        out: dict = {"dry_run": bool(write.get("dry_run")), "on_failure": on_failure,
                     "download": self.download_image}
        on_commit = write.get("on_commit")
        if callable(on_commit) and not out["dry_run"]:
            out["on_commit"] = on_commit
        elif not out["dry_run"]:
            from scraper0.core.action_plans import LocalStop

            def refuse():                      # a write with no handshake is never clicked
                raise LocalStop("commit_unconfirmed", "the server did not confirm the commit step; nothing was "
                                "clicked")
            out["on_commit"] = refuse
        return out



    def _sign_in_open(self, w: _Worker, check_url: str, sign_in_url: str, cond: dict, site: dict) -> bool:
        from scraper0.core.action_plans import check_condition
        self._host_ok = {}
        ctx = self._ensure_ctx(w)
        ctx.route("**/*", self._on_route)           # the first request of a tab the person opens is guarded too
        page = _GuardedContext(self, w, ctx).new_page()
        try:
            page.goto(check_url, wait_until="domcontentloaded", timeout=30_000)
        except Exception:  # noqa: BLE001 — a slow or failing page: the check below decides
            pass
        try:
            ok = bool(check_condition(page, cond, site, timeout_ms=SIGN_IN_FIRST_MS))
        except Exception:  # noqa: BLE001
            ok = False
        if ok and on_site(site["base_url"], page.url or ""):
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
            return True
        try:
            page.goto(sign_in_url, wait_until="domcontentloaded", timeout=30_000)
        except Exception:  # noqa: BLE001 — the person can still sign in from whatever loaded
            pass
        with self._hiding:
            self.hidden = False                     # also a hidden window: the person has to see it (`sign_in` hides it)
        self._place_window(w)
        try:
            page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass
        return False

    def _sign_in_poll(self, w: _Worker, cond: dict, site: dict) -> str:
        """"ok" | "waiting" | "closed" (the window, or every tab of it, was closed)."""
        from scraper0.core.action_plans import check_condition
        ctx = w.ctx
        if ctx is None or w.closed or w.abandoned:
            return "closed"
        try:
            pages = [p for p in ctx.pages if not p.is_closed()]
        except Exception:  # noqa: BLE001
            return "closed"
        if not pages:
            return "closed"
        for page in pages:
            try:
                if on_site(site["base_url"], page.url or "") and check_condition(page, cond, site, timeout_ms=0):
                    return "ok"
            except Exception:  # noqa: BLE001 — a tab navigating while it was checked: the next poll sees it
                continue
        return "waiting"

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
                secrets = self._site_secrets(ctx if alive else None, url)
                if not alive:
                    self._shutdown(w)         # the window is gone: reopen it (once for this job, else for the next)
                if alive or attempt == 2:
                    raise RenderError("render_failed", f"the page could not be read: {type(e).__name__}: "
                                      f"{clip(str(e).strip(), 200, secrets)}", {"url": url}) from None
            finally:
                if w.ctx is ctx and not w.abandoned:
                    self._remember_cookies(ctx, url)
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
