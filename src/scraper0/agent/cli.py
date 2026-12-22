"""`scraper0 agent pair | run | status | unpair | demo-page` (spec/local-runner.md "The agent").

Reached from scraper0.cli before any server setting or database is touched: the agent needs neither."""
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

DEFAULT_SERVER = "https://scraper0.smalltech.in"
SERVER_ENV = "SCRAPER0_AGENT_SERVER"
_LOCAL_HOSTS = {"localhost", "127.0.0.1"}

EXIT_OK, EXIT_NOT_PAIRED, EXIT_REJECTED, EXIT_NO_BROWSER = 0, 1, 2, 3

HTTP_FACTORY = None       # tests: () -> httpx.Client, used instead of a real connection


def _client(server_url: str, token: str | None = None) -> AgentClient:
    return AgentClient(server_url, token, http=HTTP_FACTORY() if HTTP_FACTORY else None)


def _err(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _quiet_logging() -> None:
    """Library log lines (structlog's default prints to stdout) stay out of the agent's output."""
    import structlog
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING),
                        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr), cache_logger_on_first_use=False)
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
    in clear."""
    url = (raw or "").strip().rstrip("/")
    p = urlsplit(url)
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


def cmd_run(args) -> int:
    from scraper0.agent.browser import LocalBrowser, RenderError, parse_allow_host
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
    browser = LocalBrowser(store.profile_dir(args.home), browser=args.browser, headless=args.headless,
                           allow_hosts=allow_hosts)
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
    r.set_defaults(fn=cmd_run)
    s = sub.add_parser("status", parents=[common], help="show the pairing and what the server says about it")
    s.set_defaults(fn=cmd_status)
    u = sub.add_parser("unpair", parents=[common], help="revoke this runner and remove its token (keeps the profile)")
    u.set_defaults(fn=cmd_unpair)
    d = sub.add_parser("demo-page", parents=[common], help="serve a harmless local test page")
    d.add_argument("--port", type=int, default=8765)
    d.set_defaults(fn=cmd_demo_page)
    return ap


def main(argv: list[str] | None = None, configure_logging: bool = False) -> int:
    """→ the exit code. `configure_logging` is for the process entry point (it changes global logging)."""
    args = build_parser().parse_args(argv)
    if configure_logging:
        _quiet_logging()
    try:
        return int(args.fn(args) or 0)
    except store.InsecureHome as e:
        _err(str(e))
        return 1
    except KeyboardInterrupt:
        return 0
