"""`scraper0 agent app`: the runner as the desktop app's engine (desktop/, spec/local-runner.md "The desktop app").

The app's window and tray icon are a small shell in another process. It starts this one and talks to it in JSON lines:
commands on stdin (`{"id": 1, "cmd": "pair", "code": "…"}`), and on stdout an answer to each
(`{"type": "reply", "id": 1, "ok": true}`) and the whole state whenever it changes (`{"type": "state", …}`). Stdout
carries nothing else: everything a command prints goes to stderr. When stdin ends (the app quit or crashed) the
runner stops, so no Chrome is left behind. The runner token never appears in a line.

One supervisor thread owns the runner: it runs jobs, and between them does what a command asked for (pause, sign in,
unpair), because the Chrome profile can be open in one place only."""
from __future__ import annotations

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import httpx

from scraper0 import __version__
from scraper0.agent import store
from scraper0.agent.client import AgentAuthError, AgentClient, AgentError
from scraper0.core.redact import GENERIC

ACTIVITY_NAME = "activity.json"
MAX_RECENT = 50
RETRY_S = 15.0               # how long the supervisor waits before it tries a browser or a server again
REFRESH_S = 60.0             # how often the sign-ins and today's page count are read again
QUIT_WAIT_S = 25.0           # a running job gets this long to stop and be reported when the app quits
DEFAULT_SITES = {"linkedin-com": "LinkedIn"}            # offered before the first job on them
NEEDS_SIGN_IN = ("runner_needs_login", "runner_session_missing")
STOPPED = "the runner was stopped on the person's computer while the job was running"
# the input that says what a job is about, most telling first
_SUBJECTS = ("keywords", "query", "q", "company", "profile", "person", "page", "url")
_TITLES = {"search_posts": "Searching posts", "search_people": "Searching people", "read_profile": "Reading a profile",
           "read_company": "Reading a company", "company_page_text": "Reading a company page",
           "recent_activity": "Reading recent posts", "list_scheduled_posts": "Reading scheduled posts",
           "schedule_post": "Scheduling a post", "delete_scheduled_post": "Deleting a scheduled post",
           "list_admin_pages": "Reading the pages you manage"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clip(value, n: int = 160) -> str:
    text = " ".join((GENERIC.text(str(value)) or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def job_title(job: dict) -> str:
    """What a job does, in a few words for the person: `Searching posts: hiring ai trainer`."""
    data = job.get("input") if isinstance(job.get("input"), dict) else {}
    if job.get("type") == "render":
        return f"Reading a page: {_clip(data.get('url') or '', 120)}"
    action = str(job.get("action") or "")
    title = _TITLES.get(action) or (action.replace("_", " ").strip().capitalize() or "Working")
    subject = next((data[k] for k in _SUBJECTS if isinstance(data.get(k), str) and data[k].strip()), None)
    return f"{title}: {_clip(subject, 120)}" if subject else title


def _count(result: dict) -> int | None:
    """How many things a result holds: the length of its first list of objects."""
    output = result.get("output") if isinstance(result, dict) else None
    for v in (output.values() if isinstance(output, dict) else ()):
        if isinstance(v, list) and all(isinstance(x, dict) for x in v):
            return len(v)
    return None


class ObservedClient(AgentClient):
    """The protocol client, telling the app what goes through it. `stopping`: the app is quitting, so the running job
    is stopped as if it were cancelled, and reported as stopped here (the server did not cancel it)."""
    def __init__(self, server_url: str, token: str, app: "RunnerApp", http=None):
        super().__init__(server_url, token, http=http)
        self._app = app
        self.stopping = threading.Event()

    def claim(self, wait_s: float = 0):
        job = super().claim(wait_s)
        self._app.on_contact()
        if job is not None:
            self._app.on_job(job)
        return job

    def progress(self, job_id, message=None, data=None) -> bool:
        if message:
            self._app.on_note(message)
        return super().progress(job_id, message=message, data=data) or self.stopping.is_set()

    def complete(self, job_id, result, duration_ms, usage=None, **kw) -> None:
        super().complete(job_id, result, duration_ms, usage=usage, **kw)
        self._app.on_done(None, None, _count(result), usage)

    def fail(self, job_id, code, message, **kw) -> None:
        if code == "cancelled" and self.stopping.is_set():
            code, message = "plan_failed", STOPPED
        super().fail(job_id, code, message, **kw)
        self._app.on_done(code, message, None, kw.get("usage"))


class RunnerApp:
    """The state the window shows, the commands it sends, and the supervisor thread that runs the runner."""
    def __init__(self, home, send, server_url: str, http_factory=None, browser_factory=None, chrome=None):
        self.home, self._send_line, self.server_url = home, send, server_url
        self._http, self._browser_factory = http_factory, browser_factory or self._chrome_browser
        self._find_chrome = chrome or self._installed_chrome
        self._lock = threading.RLock()
        self._wake = threading.Event()               # the supervisor has something to look at
        self._stop_run = threading.Event()           # leave the job loop after the current job
        self._sign_in_done = threading.Event()
        self._quit = False
        self._todo: queue.Queue = queue.Queue()      # (reply id, fn): run by the supervisor between jobs
        self._client: ObservedClient | None = None
        self._browser = None
        self._refreshed = 0.0
        self.state: dict = {"type": "state", "version": __version__, "phase": "starting", "detail": None,
                            "server_url": server_url, "runner": None, "paused": self._pause_flag().exists(),
                            "window": "hidden", "job": None, "recent": self._load_recent(), "sites": {}, "attention": None,
                            "sign_in_error": None}
        self._thread = threading.Thread(target=self._supervise, name="runner-app", daemon=True)

    # ---------------------------------------------------------------- state
    def update(self, **changes) -> None:
        with self._lock:
            before = json.dumps(self.state, sort_keys=True, default=str)
            self.state.update(changes)
            if json.dumps(self.state, sort_keys=True, default=str) != before:
                self._send_line(self.state)

    def reply(self, cid, error: str | None = None) -> None:
        if cid is not None:
            self._send_line({"type": "reply", "id": cid, "ok": error is None, **({"error": error} if error else {})})

    def _pause_flag(self):
        return store.home_dir(self.home) / "paused"

    def _load_recent(self) -> list[dict]:
        try:
            rows = json.loads((store.home_dir(self.home) / ACTIVITY_NAME).read_text(encoding="utf-8"))
            return [r for r in rows if isinstance(r, dict)][:MAX_RECENT]
        except (OSError, ValueError, TypeError):
            return []

    def _save_recent(self, rows: list[dict]) -> None:
        try:
            path = store.ensure_home(self.home) / ACTIVITY_NAME
            tmp = path.with_name(f".{ACTIVITY_NAME}.tmp")
            tmp.unlink(missing_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(rows, f)
            os.replace(tmp, path)
        except (OSError, store.InsecureHome):       # the list is a convenience
            pass

    # what the client saw (the supervisor's and the heartbeat's threads)
    def on_contact(self) -> None:
        with self._lock:
            if self.state["phase"] == "offline":
                self.update(phase="ready", detail=None)

    def on_job(self, job: dict) -> None:
        self.update(phase="working", detail=None, job={
            "id": job.get("id"), "title": job_title(job), "site": job.get("site_id"), "note": None,
            "started_at": _now()})
        from scraper0.agent.browser import RenderError
        try:
            if self._browser is not None:
                self._browser.start()        # it may be closed between jobs, and the job's redactor reads its cookies
        except RenderError:                  # the job itself says so
            pass

    def on_note(self, message: str) -> None:
        with self._lock:
            if self.state["job"]:
                self.update(job={**self.state["job"], "note": _clip(message)})

    def on_done(self, code: str | None, message: str | None, items: int | None, usage: dict | None) -> None:
        with self._lock:
            job = self.state["job"]
            if job is None:
                return
            row = {k: job[k] for k in ("id", "title", "site", "started_at")}
            error = _clip(message, 240) if code else None
            if code in NEEDS_SIGN_IN:                    # the runner's own text names a terminal command
                error = f"{DEFAULT_SITES.get(job['site'], job['site'])} needs you to sign in."
            row.update(ok=code is None, error=error, items=items, finished_at=_now())
            recent = [row, *self.state["recent"]][:MAX_RECENT]
            sites = dict(self.state["sites"])
            site = job.get("site")
            if site:
                entry = dict(sites.get(site) or {"name": DEFAULT_SITES.get(site, site), "sign_in": None,
                                                 "pages_today": 0, "pages_cap": None})
                entry["pages_today"] = (entry.get("pages_today") or 0) + int((usage or {}).get("page_loads") or 0)
                if code in NEEDS_SIGN_IN:
                    entry["sign_in"] = "logged_out"
                elif code is None:
                    entry["sign_in"] = "ok"
                sites[site] = entry
            self._save_recent(recent)            # before the window shows it: quitting right then loses nothing
            self.update(phase="ready", job=None, recent=recent, sites=sites)
            self._attention()

    def _attention(self) -> None:
        """The one thing the person should do, or None: shown on the icon and at the top of the window."""
        out = next((s for s, v in self.state["sites"].items() if v.get("sign_in") == "logged_out"), None)
        self.update(attention={"kind": "sign_in", "site": out} if out else None)

    # ---------------------------------------------------------------- commands (the stdin thread)
    def command(self, msg: dict) -> None:
        cid, cmd = msg.get("id"), msg.get("cmd")
        try:
            fn = getattr(self, f"cmd_{cmd}", None) if isinstance(cmd, str) else None
            if fn is None:
                return self.reply(cid, "unknown command")
            fn(cid, msg)
        except Exception as e:  # noqa: BLE001 — a command must get an answer
            self.reply(cid, _clip(f"{type(e).__name__}: {e}"))

    def cmd_state(self, cid, _msg) -> None:
        self._send_line(self.state)
        self.reply(cid)

    def cmd_pair(self, cid, msg) -> None:
        code = str(msg.get("code") or "").strip()
        if not code:
            return self.reply(cid, "Enter the pairing code from the scraper0 dashboard.")
        self._between_jobs(cid, lambda: self._pair(code))

    def cmd_unpair(self, cid, _msg) -> None:
        self._between_jobs(cid, self._unpair)

    def cmd_sign_in(self, cid, msg) -> None:
        site = str(msg.get("site") or "linkedin-com")
        self._sign_in_done.clear()
        self._between_jobs(None, lambda: self._sign_in(site))
        self.reply(cid)                                 # it takes minutes: the state says how it goes

    def cmd_sign_in_done(self, cid, _msg) -> None:
        self._sign_in_done.set()
        self.reply(cid)

    def cmd_pause(self, cid, _msg) -> None:
        store.ensure_home(self.home)
        self._pause_flag().touch()
        self.update(paused=True)
        self._stop_run.set()
        self._wake.set()
        self.reply(cid)

    def cmd_resume(self, cid, _msg) -> None:
        self._pause_flag().unlink(missing_ok=True)
        self.update(paused=False)
        self._wake.set()
        self.reply(cid)

    def cmd_watch(self, cid, _msg) -> None:
        browser = self._browser
        if browser is None:
            return self.reply(cid, "The runner's Chrome is not open right now.")
        browser.show()
        self.update(window="shown")
        self.reply(cid)

    def cmd_hide(self, cid, _msg) -> None:
        browser = self._browser
        if browser is not None:
            browser.hide()
        self.update(window="hidden")
        self.reply(cid)

    def cmd_quit(self, cid, _msg) -> None:
        self.reply(cid)
        self.stop()

    def _between_jobs(self, cid, fn) -> None:
        self._todo.put((cid, fn))
        self._stop_run.set()
        self._wake.set()

    # ---------------------------------------------------------------- the supervisor
    def start(self) -> None:
        self._send_line(self.state)
        self._thread.start()

    def stop(self) -> None:
        """Stop for good: the running job is stopped and reported, then Chrome is closed."""
        self._quit = True
        client = self._client
        if client is not None:
            client.stopping.set()
        self._sign_in_done.set()
        self._stop_run.set()
        self._wake.set()

    def join(self) -> None:
        self._thread.join(timeout=QUIT_WAIT_S)
        browser = self._browser
        if self._thread.is_alive() and browser is not None:      # it did not stop in time: no Chrome is left behind
            browser.close()

    def _supervise(self) -> None:
        while not self._quit:
            self._wake.clear()
            self._stop_run.clear()
            while not self._todo.empty() and not self._quit:
                cid, fn = self._todo.get()
                try:
                    self.reply(cid, fn())
                except Exception as e:  # noqa: BLE001
                    self.reply(cid, _clip(f"{type(e).__name__}: {e}"))
            if self._quit:
                break
            if not self._todo.empty():
                continue
            try:
                wait = self._run()
            except Exception as e:  # noqa: BLE001 — the app stays up and tries again
                self.update(phase="error", detail=_clip(f"{type(e).__name__}: {e}"), job=None)
                wait = RETRY_S
            if wait and not self._quit:
                self._wake.wait(wait)

    def _run(self) -> float | None:
        """Run jobs until something asks for a stop. → seconds to wait before trying again (None: at once)."""
        from scraper0.agent.browser import RenderError
        from scraper0.agent.loop import run_forever
        try:
            cfg = store.load(self.home)
        except (store.InsecureConfig, ValueError) as e:
            self.update(phase="error", detail=_clip(e, 300), runner=None)
            return RETRY_S
        if cfg is None:
            self.update(phase="unpaired", detail=None, runner=None, job=None, sites={}, attention=None)
            return 3600.0
        self.update(server_url=cfg["server_url"], runner={
            "id": cfg.get("runner_id"), "name": cfg.get("name"), "account": (cfg.get("account") or {}).get("email"),
            "workspace": (cfg.get("tenant") or {}).get("name") or (cfg.get("tenant") or {}).get("slug")})
        if self.state["paused"]:
            self.update(phase="paused", detail=None, job=None)
            return 3600.0
        if not self._find_chrome():
            self.update(phase="chrome_missing", detail=None)
            return RETRY_S
        client = self._client = ObservedClient(cfg["server_url"], cfg["token"], self,
                                               http=self._http() if self._http else None)
        try:
            settings = {}
            try:
                settings = self._refresh(client)
            except (AgentError, httpx.HTTPError) as e:
                if isinstance(e, AgentAuthError):
                    return self._rejected(e)
                self.update(phase="offline", detail=None)
            if self._stop_run.is_set():
                return None
            self._browser = self._browser_factory()
            try:
                if not self._browser.in_the_way():           # else it opens for its first job
                    self._browser.start()
            except RenderError as e:
                self.update(phase="error", detail=_clip(e.message, 300))
                return RETRY_S
            if self.state["phase"] != "offline":
                self.update(phase="ready", detail=None)
            stop = _LoopStop(self, client)
            try:
                run_forever(client, self._browser, poll_s=float(settings.get("poll_interval_s") or 3.0), stop=stop,
                            heartbeat_s=float(settings.get("heartbeat_interval_s") or 10.0))
            except AgentAuthError as e:
                return self._rejected(e)
            return None
        finally:
            browser, self._browser, self._client = self._browser, None, None
            if browser is not None:
                browser.close()
            client.close()
            self.update(job=None, window="hidden")       # the next Chrome opens hidden

    def _rejected(self, e: AgentAuthError) -> float:
        if e.code == "agent_upgrade_required":
            self.update(phase="update_required", detail=None)
        else:                                           # revoked in the dashboard, or a token it does not know
            self.update(phase="revoked", detail=None)
        return 300.0

    def _refresh(self, client: AgentClient) -> dict:
        """Read who this runner is, its sign-ins and today's page count. → the server's settings."""
        me = client.me()
        self._refreshed = time.monotonic()
        sessions = me.get("sessions") if isinstance(me.get("sessions"), dict) else {}
        pacing = me.get("pacing") if isinstance(me.get("pacing"), dict) else {}
        sites = {}
        for site in [*DEFAULT_SITES, *(s for s in sessions if s not in DEFAULT_SITES)]:
            session, pace = sessions.get(site) or {}, pacing.get(site) or {}
            sites[site] = {"name": DEFAULT_SITES.get(site, site), "sign_in": session.get("state"),
                           "pages_today": pace.get("page_loads_today") or 0, "pages_cap": pace.get("page_loads_cap")}
        with self._lock:
            self.update(sites=sites)
            self._attention()
        return me.get("settings") or {}

    # ---------------------------------------------------------------- done between jobs
    def _cli(self, fn, **args) -> tuple[int, str]:
        """Run one of the agent's own commands → (exit code, what it said on stderr)."""
        from scraper0.agent import cli
        said: list[str] = []
        before, cli.on_error = cli.on_error, said.append
        try:
            return fn(argparse.Namespace(home=self.home, **args)), "\n".join(said)
        finally:
            cli.on_error = before

    def _pair(self, code: str) -> str | None:
        from scraper0.agent import cli
        try:
            if store.load(self.home) is not None:
                return "This computer is already paired."
        except (store.InsecureConfig, ValueError):
            store.delete(self.home)
        exit_code, said = self._cli(cli.cmd_pair, code=code, server=self.server_url, name=None)
        if exit_code == 0:
            return None
        if "pairing_code_invalid" in said:
            return "That code doesn't work. It may be used or expired: create a new one in scraper0."
        if "could not reach" in said:
            return "Can't reach scraper0. Check the internet connection and try again."
        return _clip(said.removeprefix("pairing failed: "), 300) or "Pairing failed."

    def _unpair(self) -> str | None:
        from scraper0.agent import cli
        self._cli(cli.cmd_unpair)
        self.update(phase="unpaired", runner=None, sites={}, attention=None)
        return None

    def _sign_in(self, site: str) -> str | None:
        from scraper0.agent import cli
        name = DEFAULT_SITES.get(site, site)
        self.update(phase="signing_in", detail=None, job=None)
        exit_code, said = self._cli(lambda a: cli.cmd_login(a, done=self._sign_in_done), site_id=site, timeout=900.0,
                                    browser="auto", headless=False, allow_host=None)
        with self._lock:
            sites = dict(self.state["sites"])
            entry = dict(sites.get(site) or {"name": name, "pages_today": 0, "pages_cap": None})
            if exit_code == cli.EXIT_OK:
                entry["sign_in"] = "ok"
            elif exit_code == cli.EXIT_NOT_SIGNED_IN:
                entry["sign_in"] = "logged_out"
            sites[site] = entry
            self.update(phase="starting", sites=sites, sign_in_error=None if exit_code == cli.EXIT_OK else (
                f"{name} is not signed in yet. Try again when you have a minute."
                if exit_code == cli.EXIT_NOT_SIGNED_IN else _clip(said, 300)))
            self._attention()
        return None

    def _chrome_browser(self):
        from scraper0.agent.browser import LocalBrowser
        return LocalBrowser(store.profile_dir(self.home), browser="chrome", hidden=True)

    @staticmethod
    def _installed_chrome() -> bool:
        from scraper0.agent.browser import chrome_binary
        return chrome_binary() is not None


class _LoopStop:
    """The job loop's `stop` event: set when the app wants the loop to end. Waiting on it is the loop's idle time,
    so that is also when the sign-ins and today's page count are read again."""
    def __init__(self, app: RunnerApp, client: AgentClient):
        self._app, self._client = app, client

    def is_set(self) -> bool:
        return self._app._stop_run.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        app = self._app
        if timeout is not None and timeout > 0 and time.monotonic() - app._refreshed >= REFRESH_S:
            app._refreshed = time.monotonic()
            try:
                app._refresh(self._client)
            except (AgentError, httpx.HTTPError):       # the loop's next claim says what is wrong
                app.update(phase="offline")
        app._browser.make_way()
        return app._stop_run.wait(timeout)


def serve(home, server_url: str, stdin=None, stdout=None, **kw) -> int:
    """Read commands until `quit` or the end of stdin; → the exit code."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    lock = threading.Lock()

    def send(obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=True, default=str)
        with lock:
            try:
                stdout.write(line + "\n")
                stdout.flush()
            except (OSError, ValueError):               # the app is gone: stdin ends too
                pass
    app = RunnerApp(home, send, server_url, **kw)
    app.start()
    for line in stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if isinstance(msg, dict):
            app.command(msg)
            if app._quit:
                break
    app.stop()
    app.join()
    return 0


def close_window(proc: subprocess.Popen) -> None:
    """Ask Chrome to quit the way closing its window does, so what it has in memory (the new session's cookies)
    reaches the profile. On Windows `terminate` would be an instant kill."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid)], capture_output=True, check=False,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        proc.terminate()
