"""`scraper0 agent pair | run | status | unpair | demo-page | login` (spec/local-runner.md "The agent", P2.4).

Reached from scraper0.cli before any server setting or database is touched: the agent needs neither. Every line it
writes to stderr passes `core.redact.GENERIC` (P2.1)."""
from __future__ import annotations

import argparse
import logging
import os
import platform as platform_mod
import socket
import sys
import threading
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from scraper0 import __version__
from scraper0.agent import store
from scraper0.agent.client import AgentAuthError, AgentClient, AgentError
from scraper0.core.redact import GENERIC

DEFAULT_SERVER = "https://scraper0.smalltech.in"
SERVER_ENV = "SCRAPER0_AGENT_SERVER"
_LOCAL_HOSTS = {"localhost", "127.0.0.1"}

EXIT_OK, EXIT_NOT_PAIRED, EXIT_REJECTED, EXIT_NO_BROWSER, EXIT_NOT_SIGNED_IN = 0, 1, 2, 3, 4

HTTP_FACTORY = None       # tests: () -> httpx.Client, used instead of a real connection


def _client(server_url: str, token: str | None = None) -> AgentClient:
    return AgentClient(server_url, token, http=HTTP_FACTORY() if HTTP_FACTORY else None)


DEBUG_ENV = "SCRAPER0_AGENT_DEBUG"           # set to 1: an unexpected error raises with its traceback


on_error = None           # the desktop app (agent/app.py): also told each error line, to show it


def _err(message: str) -> None:
    text = GENERIC.text(str(message)) or ""
    print(text, file=sys.stderr, flush=True)
    if on_error is not None:
        on_error(text)


def _redact_event(_logger, _method, event_dict):
    """structlog processor: every field of a library's log line passes GENERIC (P2.1), secret keys included."""
    return GENERIC.value(event_dict)


class _RedactingFormatter(logging.Formatter):
    """stdlib logging: the whole formatted line (message, arguments, traceback) passes GENERIC."""
    def format(self, record):
        return GENERIC.text(super().format(record)) or ""


def _utf8_output() -> None:
    """Windows gives a redirected stdout the machine's code page, where printing a name or a page title can raise."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):      # not a text file (tests), or closed
            pass


def _quiet_logging() -> None:
    """Library log lines stay out of the agent's output below WARNING; WARNING and above go to stderr, redacted
    (P2.1): structlog's through `_redact_event` (and the rendered line once more), stdlib logging's through
    `_RedactingFormatter`."""
    import structlog
    kv = structlog.processors.KeyValueRenderer(key_order=["level", "event"], drop_missing=True)

    def render(logger, method, event_dict):
        return GENERIC.text(kv(logger, method, event_dict)) or ""

    structlog.configure(
        processors=[structlog.contextvars.merge_contextvars, structlog.processors.add_log_level,
                    structlog.processors.StackInfoRenderer(), structlog.processors.format_exc_info,
                    _redact_event, render],
        wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr), cache_logger_on_first_use=False)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_RedactingFormatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def machine_platform() -> str:
    system, machine = platform_mod.system(), platform_mod.machine()
    if system == "Darwin":
        system, release = "macOS", platform_mod.mac_ver()[0]
    else:
        release = platform_mod.release()
    return "-".join(p for p in (system, release, machine) if p)[:64]


def check_server_url(raw: str) -> str:
    """→ the normalised server URL. Plain http is refused unless the host is this machine: the token would travel
    in clear. A URL with userinfo is refused: a password would sit in the config file and in log lines."""
    url = (raw or "").strip().rstrip("/")
    p = urlsplit(url)
    if "@" in p.netloc:               # never echo it: the part before "@" is a user name or password
        raise ValueError("--server must not carry a user name or password (user:password@host): "
                         "give scraper0's plain address, e.g. https://scraper0.smalltech.in")
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError(f"--server must be an http(s) URL, not {raw!r}")
    if p.scheme == "http" and p.hostname.lower() not in _LOCAL_HOSTS:
        raise ValueError(f"refusing plain http for {p.hostname}: the runner token would travel unencrypted. "
                         "Use https (http is allowed only for localhost and 127.0.0.1).")
    return url


def _load(home) -> tuple[dict | None, int]:
    """→ (config, exit code when there is none)."""
    try:
        cfg = store.load(home)
    except (store.InsecureConfig, ValueError) as e:
        _err(str(e))
        return None, EXIT_NOT_PAIRED
    if cfg is None:
        _err("this machine is not paired. Get a code from the dashboard (Local runners) and run: "
             "uv run scraper0 agent pair <code>")
        return None, EXIT_NOT_PAIRED
    return cfg, EXIT_OK


def _auth_message(e: AgentAuthError) -> str:
    if e.code == "runner_revoked":
        return "this runner was revoked. Run `uv run scraper0 agent unpair`, then pair again from the dashboard."
    if e.code == "agent_upgrade_required":
        return f"this agent is too old for the server ({e.message}). Update scraper0 and start it again."
    return f"the server rejected this runner's token ({e.code}). Run `uv run scraper0 agent unpair`, then pair again."


# ------------------------------------------------------------------ commands

def cmd_pair(args) -> int:
    try:
        server = check_server_url(args.server or os.environ.get(SERVER_ENV) or DEFAULT_SERVER)
    except ValueError as e:
        _err(str(e))
        return 1
    try:
        existing = store.load(args.home)
    except store.InsecureConfig as e:
        _err(str(e))
        return 1
    except ValueError:
        existing = {"unreadable": True}
    if existing is not None:
        _err(f"this machine is already paired ({store.config_path(args.home)}). Run `uv run scraper0 agent unpair` first.")
        return 1
    store.check_home(args.home)       # before the code is spent: a home the token cannot be written to (exit 1)
    name = (args.name or socket.gethostname() or "Local runner").strip()[:100]
    client = _client(server)
    try:
        data = client.pair(args.code.strip(), name, machine_platform(), __version__)
    except AgentError as e:
        _err(f"pairing failed: {e.message} ({e.code})")
        return 1
    except httpx.HTTPError as e:
        _err(f"pairing failed: could not reach {server} ({type(e).__name__})")
        return 1
    token = data.get("token")
    if not isinstance(token, str) or not token:
        _err("pairing failed: the server did not return a runner token")
        return 1
    tenant, account = data.get("tenant") or {}, data.get("account") or {}
    store.save(args.home, {
        "server_url": server, "runner_id": data.get("runner_id"), "token": token, "name": data.get("name") or name,
        "tenant": {k: tenant.get(k) for k in ("id", "slug", "name")},
        "account": {k: account.get(k) for k in ("email", "name")},
        "paired_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    print(f"paired with {server}")
    print(f"workspace: {tenant.get('name') or tenant.get('slug')} ({tenant.get('slug')})")
    print(f"account:   {account.get('email')}")
    print(f"runner:    {data.get('name') or name}")
    print("start it with: uv run scraper0 agent run")
    return 0


def _print_config(cfg: dict) -> None:
    tenant, account = cfg.get("tenant") or {}, cfg.get("account") or {}
    print(f"server:    {cfg.get('server_url')}")
    print(f"runner:    {cfg.get('name')}")
    print(f"workspace: {tenant.get('name') or tenant.get('slug')} ({tenant.get('slug')})")
    print(f"account:   {account.get('email')}")


def cmd_status(args) -> int:
    cfg, code = _load(args.home)
    if cfg is None:
        return code
    _print_config(cfg)
    try:
        me = _client(cfg["server_url"], cfg["token"]).me()
    except AgentAuthError as e:
        _err(_auth_message(e))
        return EXIT_REJECTED
    except AgentError as e:
        _err(f"the server refused the status call: {e.message} ({e.code})")
        return EXIT_REJECTED
    except httpx.HTTPError as e:
        _err(f"could not reach {cfg['server_url']} ({type(e).__name__})")
        return EXIT_REJECTED
    print(f"status:    {me.get('status')} (as the server sees this runner)")
    if me.get("server_time"):
        print(f"server time: {me['server_time']}")
    return EXIT_OK


def cmd_unpair(args) -> int:
    try:
        cfg = store.load(args.home)
    except (store.InsecureConfig, ValueError):
        cfg = None                    # nothing usable to tell the server with; still remove the file
    if cfg is not None:
        try:
            _client(cfg["server_url"], cfg["token"]).unpair()
        except (AgentError, httpx.HTTPError) as e:      # best effort: the dashboard can revoke it too
            _err(f"could not tell the server ({getattr(e, 'code', None) or type(e).__name__}); removing the pairing here")
    if store.delete(args.home):
        print("unpaired. The Chrome profile was kept.")
    else:
        print("this machine was not paired.")
    return 0


def pace_scale_arg(value: str) -> float:
    """--pace-scale: a number from 0.01 to 1 (argparse type)."""
    try:
        v = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--pace-scale must be a number from 0.01 to 1, not {value!r}") from None
    if not (0.01 <= v <= 1.0):          # also refuses nan
        raise argparse.ArgumentTypeError(f"--pace-scale must be from 0.01 to 1, not {value}")
    return v


def cmd_run(args) -> int:
    from scraper0.agent.browser import LocalBrowser, RenderError, is_local_host, parse_allow_host
    from scraper0.agent.loop import emit, run_forever
    cfg, code = _load(args.home)
    if cfg is None:
        return code
    try:
        allow_hosts = tuple(parse_allow_host(h) for h in args.allow_host or [])
        check_server_url(cfg["server_url"])
    except ValueError as e:
        _err(str(e))
        return 1
    client = _client(cfg["server_url"], cfg["token"])
    settings: dict = {}
    try:
        settings = client.me().get("settings") or {}
    except AgentAuthError as e:
        _err(_auth_message(e))
        return EXIT_REJECTED
    except (AgentError, httpx.HTTPError) as e:          # not fatal: the loop retries with backoff
        emit("agent_retry", error=getattr(e, "code", None) or type(e).__name__, at="start")
    for host in allow_hosts:
        _err(f"WARNING: --allow-host {host}: pages on this machine's network at {host} can be rendered and "
             "returned to scraper0. Use it for local testing only.")
    pace_scale = getattr(args, "pace_scale", None)
    if pace_scale is not None and pace_scale < 1.0:
        local = [h for h in allow_hosts if is_local_host(h)]
        for host in allow_hosts:
            if host not in local:
                _err(f"WARNING: --pace-scale {pace_scale:g} is ignored for {host}: it is not localhost or a loopback "
                     "or private IP address, so it is paced in full")
        if local:
            _err(f"--pace-scale {pace_scale:g} applies only to {', '.join(local)} (--allow-host); every other "
                 "site, LinkedIn included, is paced in full")
        elif allow_hosts:
            _err(f"WARNING: --pace-scale {pace_scale:g} is ignored: it applies only to --allow-host sites on "
                 "localhost or a loopback or private IP address; every site is paced in full")
        else:
            _err(f"WARNING: --pace-scale {pace_scale:g} is ignored: it applies only to --allow-host sites; every "
                 "site is paced in full")
    extra = {"pace_scale": pace_scale} if pace_scale is not None else {}
    browser = LocalBrowser(store.profile_dir(args.home), browser=args.browser, headless=args.headless,
                           allow_hosts=allow_hosts, **extra)
    stop = threading.Event()
    try:
        try:
            browser.start()
        except RenderError as e:
            _err(f"browser unavailable: {e.message}")
            return EXIT_NO_BROWSER
        emit("agent_started", server=cfg["server_url"], runner=cfg.get("runner_id"),
             account=(cfg.get("account") or {}).get("email"), browser=browser.channel, version=__version__)
        try:
            run_forever(client, browser, poll_s=float(settings.get("poll_interval_s") or 3.0), long_poll=args.long_poll,
                        once=args.once, stop=stop, heartbeat_s=float(settings.get("heartbeat_interval_s") or 10.0))
        except AgentAuthError as e:
            _err(_auth_message(e))
            return EXIT_REJECTED
        except KeyboardInterrupt:
            emit("agent_stopped")
        return EXIT_OK
    finally:
        stop.set()
        browser.close()
        client.close()


IN_USE = "the runner's Chrome profile is open in another process: stop `scraper0 agent run` first"


def _profile_in_use(message: str) -> bool:
    low = (message or "").lower()
    return any(k in low for k in ("singletonlock", "processsingleton", "already in use", "profile in use"))


def _wait_for_sign_in(proc, timeout_s: float, done: threading.Event | None) -> None:
    """Wait until the person closed the sign-in window, or said they are done (`done`, the desktop app's button);
    after `timeout_s` too, the window is closed for them."""
    import subprocess
    import time

    from scraper0.agent.app import close_window
    deadline = time.monotonic() + timeout_s
    while proc.poll() is None and time.monotonic() < deadline and not (done is not None and done.is_set()):
        time.sleep(0.25)
    if proc.poll() is not None:
        return
    close_window(proc)
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def cmd_login(args, done: threading.Event | None = None) -> int:
    """`agent login <site_id>` (P2.4): sign the runner's Chrome profile in to a site by hand. Only the site id and
    "ok" are ever sent; nothing of the window is. `done`: set when the person says they have signed in."""
    import subprocess

    from scraper0.agent.browser import (LocalBrowser, RenderError, check_job_url, guard_allows, parse_allow_host,
                                        plain_chrome_command, printable, profile_pids)
    from scraper0.core.urls import same_site_url
    site_id = (args.site_id or "").strip()
    cfg, code = _load(args.home)
    if cfg is None:
        return code
    try:
        allow_hosts = tuple(parse_allow_host(h) for h in args.allow_host or [])
        check_server_url(cfg["server_url"])
    except ValueError as e:
        _err(str(e))
        return EXIT_NOT_PAIRED
    if not site_id:
        _err("give the site id, e.g.: uv run scraper0 agent login linkedin-com")
        return EXIT_NOT_PAIRED
    client = _client(cfg["server_url"], cfg["token"])
    try:
        try:
            info = client.sign_in_info(site_id)
        except AgentAuthError as e:
            _err(_auth_message(e))
            return EXIT_REJECTED
        except AgentError as e:
            if e.status == 404:
                _err(f"scraper0 knows no sign-in page for {printable(site_id)} ({e.code})")
                return EXIT_NOT_PAIRED
            _err(f"the server refused the sign-in call: {e.message} ({e.code})")
            return EXIT_REJECTED
        except httpx.HTTPError as e:
            _err(f"could not reach {cfg['server_url']} ({type(e).__name__})")
            return EXIT_REJECTED

        # nothing the server sends widens the guard: both addresses are checked here, with this machine's DNS
        refused = f"the server sent a sign-in address that is not on {printable(site_id)}"
        base_url = info.get("base_url")
        sign_in_url, check_url = info.get("sign_in_url"), info.get("check_url")
        try:
            if not isinstance(base_url, str) or not isinstance(info.get("logged_in"), dict):
                raise ValueError("incomplete descriptor")
            for u in (check_url, sign_in_url):
                check_job_url(u)
                same_site_url(u, base_url)
                if not guard_allows(u, allow_hosts):
                    raise ValueError("not public")
        except (RenderError, ValueError, TypeError):
            _err(refused)
            return EXIT_NOT_PAIRED
        descriptor = {"base_url": base_url, "sign_in_url": sign_in_url, "check_url": check_url,
                      "logged_in": info["logged_in"]}

        if profile_pids(store.profile_dir(args.home)):          # `agent run` (or a browser) has the profile open
            _err(IN_USE)
            return EXIT_NO_BROWSER
        minutes = max(1, round(float(args.timeout) / 60))
        waited = []

        def waiting():
            waited.append(True)
            print(f"Sign in to {site_id} in the Chrome window that opened (waiting up to {minutes} min)…",
                  flush=True)

        def signed_in(timeout_s: float, on_wait):
            """→ True/False, or an exit code when the browser could not be used."""
            browser = LocalBrowser(store.profile_dir(args.home), browser=args.browser, headless=args.headless,
                                   allow_hosts=allow_hosts)
            try:
                try:
                    browser.start()
                except RenderError as e:
                    _err(IN_USE if _profile_in_use(e.message) else f"browser unavailable: {e.message}")
                    return EXIT_NO_BROWSER
                try:
                    return browser.sign_in(descriptor, timeout_s=timeout_s, poll_s=2.0, on_wait=on_wait)
                except RenderError as e:
                    if e.code == "url_blocked":
                        _err(refused)
                        return EXIT_NOT_PAIRED
                    _err(f"browser unavailable: {e.message}")
                    return EXIT_NO_BROWSER
            finally:
                browser.close()

        # Google refuses sign-in inside an automated browser ("This browser or app may not be secure"), so the
        # person signs in in a plain Chrome on the same profile; the automated one only checks before and after.
        plain = None if (args.headless or args.browser == "chromium") else plain_chrome_command(
            store.profile_dir(args.home))
        if plain is None:
            ok = signed_in(float(args.timeout), waiting)
        else:
            ok = signed_in(0, None)
            if ok is False:
                waited.append(True)
                quit_hint = "quit Chrome with Cmd+Q" if sys.platform == "darwin" else "close that window"
                print(f"Sign in to {site_id} in the Chrome window that opened (Google sign-in works there), then "
                      f"{quit_hint} (waiting up to {minutes} min)…", flush=True)
                proc = subprocess.Popen([*plain, sign_in_url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
                _wait_for_sign_in(proc, float(args.timeout), done)
                ok = signed_in(0, None)
        if ok is not True and ok is not False:
            return ok
        if not ok:
            _err(f"not signed in to {site_id}: the time ran out or the window was closed. Nothing was reported.")
            return EXIT_NOT_SIGNED_IN
        try:
            client.report_session(site_id, "ok")
        except AgentAuthError as e:
            _err(_auth_message(e))
            return EXIT_REJECTED
        except (AgentError, httpx.HTTPError) as e:
            _err(f"signed in, but the server was not told ({getattr(e, 'code', None) or type(e).__name__}); "
                 "the next read will report it")
            return EXIT_REJECTED
        if waited:
            print(f"signed in: this runner will read {site_id} as you")
        else:                                 # the profile was signed in already: no window was waited on
            print(f"already signed in to {site_id}: this runner will read {site_id} as you")
        return EXIT_OK
    finally:
        client.close()


def cmd_app(args) -> int:
    """The desktop app's engine: JSON lines on stdin and stdout (agent/app.py)."""
    from scraper0.agent import app
    try:
        server = check_server_url(args.server or os.environ.get(SERVER_ENV) or DEFAULT_SERVER)
    except ValueError as e:
        _err(str(e))
        return 1
    protocol, sys.stdout = sys.stdout, sys.stderr          # nothing else may print between the JSON lines
    try:
        return app.serve(args.home, server, stdout=protocol)
    finally:
        sys.stdout = protocol


def cmd_demo_page(args) -> int:
    from scraper0.agent import demo
    try:
        server = demo.DemoServer(args.port)
    except OSError as e:
        _err(f"could not listen on 127.0.0.1:{args.port} ({e.strerror or e})")
        return 1
    print(f"demo page on {server.url} (Ctrl-C to stop). Render it with: "
          f"uv run scraper0 agent run --allow-host 127.0.0.1:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# ------------------------------------------------------------------ entry

def build_parser() -> argparse.ArgumentParser:
    home_help = f"where the pairing and the Chrome profile live (default: ${store.HOME_ENV}, else ~/.scraper0/agent)"
    common = argparse.ArgumentParser(add_help=False)      # on every sub-command; SUPPRESS keeps a value given before it
    common.add_argument("--home", metavar="DIR", default=argparse.SUPPRESS, help=home_help)
    ap = argparse.ArgumentParser(prog="scraper0 agent",
                                 description="The local runner: runs scraper0 browser jobs in a dedicated Chrome "
                                             "profile on this machine.")
    ap.add_argument("--home", metavar="DIR", default=None, help=home_help)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pair", parents=[common], help="pair this machine with a code from the dashboard")
    p.add_argument("code")
    p.add_argument("--server", metavar="URL", default=None,
                   help=f"scraper0's address (default: ${SERVER_ENV}, else {DEFAULT_SERVER})")
    p.add_argument("--name", default=None, help="a label for this machine (default: its host name)")
    p.set_defaults(fn=cmd_pair)
    r = sub.add_parser("run", parents=[common], help="start the browser and run jobs until Ctrl-C")
    r.add_argument("--browser", choices=["auto", "chrome", "chromium"], default="auto",
                   help="auto = Google Chrome, else Playwright's Chromium")
    r.add_argument("--headless", action="store_true", help="no window (tests and servers)")
    r.add_argument("--allow-host", action="append", metavar="HOST:PORT",
                   help="let this exact local address through the SSRF guard (testing only; repeatable)")
    r.add_argument("--long-poll", action="store_true", help="hold each claim request for up to 25 s")
    r.add_argument("--once", action="store_true", help="exit after one job")
    r.add_argument("--pace-scale", type=pace_scale_arg, default=None, metavar="X",
                   help="0.01-1: shorten a plan's pace waits, only for --allow-host sites on localhost or a loopback or "
                        "private IP (tests and demos)")
    r.set_defaults(fn=cmd_run)
    s = sub.add_parser("status", parents=[common], help="show the pairing and what the server says about it")
    s.set_defaults(fn=cmd_status)
    u = sub.add_parser("unpair", parents=[common], help="revoke this runner and remove its token (keeps the profile)")
    u.set_defaults(fn=cmd_unpair)
    lg = sub.add_parser("login", parents=[common], help="sign the runner's Chrome profile in to a site, by hand")
    lg.add_argument("site_id", help="the site's id in scraper0, e.g. linkedin-com")
    lg.add_argument("--timeout", type=float, default=600, metavar="SECONDS", help="how long to wait (default 600)")
    lg.add_argument("--browser", choices=["auto", "chrome", "chromium"], default="auto",
                    help="auto = Google Chrome, else Playwright's Chromium")
    lg.add_argument("--headless", action="store_true", help="no window (tests only: no one can sign in)")
    lg.add_argument("--allow-host", action="append", metavar="HOST:PORT",
                    help="let this exact local address through the SSRF guard (testing only; repeatable)")
    lg.set_defaults(fn=cmd_login)
    a = sub.add_parser("app", parents=[common], help="the desktop app's engine (JSON lines; not for the terminal)")
    a.add_argument("--server", metavar="URL", default=None, help=f"scraper0's address (default: {DEFAULT_SERVER})")
    a.set_defaults(fn=cmd_app)
    d = sub.add_parser("demo-page", parents=[common], help="serve a harmless local test page")
    d.add_argument("--port", type=int, default=8765)
    d.set_defaults(fn=cmd_demo_page)
    return ap


def main(argv: list[str] | None = None, configure_logging: bool = False) -> int:
    """→ the exit code. `configure_logging` is for the process entry point (it changes global logging)."""
    args = build_parser().parse_args(argv)
    if configure_logging:
        _utf8_output()
        _quiet_logging()
    try:
        return int(args.fn(args) or 0)
    except store.InsecureHome as e:
        _err(str(e))
        return 1
    except KeyboardInterrupt:
        return 0
    except Exception as e:  # noqa: BLE001 — a traceback can hold page text or a secret: one redacted line instead
        if os.environ.get(DEBUG_ENV, "").strip().lower() in ("1", "true", "yes"):
            raise
        _err(f"error: {_one_line(e)} (set {DEBUG_ENV}=1 for the full traceback)")
        return 1


def _one_line(e: BaseException, n: int = 300) -> str:
    """An unexpected exception as one line: redacted (GENERIC) before it is cut, whitespace runs folded."""
    text = GENERIC.text(f"{type(e).__name__}: {e}") or type(e).__name__
    return " ".join(text.split())[:n]
