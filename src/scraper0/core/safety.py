"""Safety stops for local plan runs (spec/local-runner.md P3.5, A60, A62).

sales0's `scraper/detection.py` as data: a plan-level `safety` block names the session cookie, the statuses that
mean "rate limited", the background paths where a 403 means throttled, URL rules (captcha, sign-in, checkpoint
paths) and page markers (captcha, sign-in form, authwall). `Guard` applies it to one run:

- `classify(page, status, context)` is the classifier (first match wins): a rate-limit document status, a captcha
  marker, the URL rules in order, the session cookie missing, a sign-in marker, any other status >= 400
  (`http_error`), else ok.
- latches on the context's `response` event and the main frame's `framenavigated` event remember the first sign
  of trouble anywhere on the site (a 429 on a background call, a redirect to a checkpoint); the first wins and is
  never cleared within the run.
- `check(page, context, status=None)` raises the runner's `LocalStop` with the code of the table below.

Standard library only (P3.14): it reads the page through the Playwright objects it is given.
"""
from __future__ import annotations

import ipaddress
import time
from urllib.parse import urlsplit

# kind → the runner code of a stop (the server derives the kind from the code, never trusts one sent)
CODES = {
    "session_missing": "runner_session_missing",
    "logout": "runner_needs_login",
    "checkpoint": "site_checkpoint",
    "captcha": "site_captcha",
    "rate_limited": "site_rate_limited",
    "http_error": "site_http_error",
}
KINDS = {code: kind for kind, code in CODES.items()}
URL_RULE_KINDS = ("captcha", "logout", "checkpoint", "rate_limited")
URL_MATCHERS = ("first_segment", "path_prefix", "segment_contains")
MARKER_KINDS = ("captcha", "logout")
SAME_SITE = ("origin", "domain")
HTTP_ERROR = ("stop", "continue")
KEYS = frozenset({"session_cookie", "same_site", "rate_limit_statuses", "throttle_403_paths", "url_rules",
                  "markers", "http_error"})
MAX_LIST = 50

_WORDS = {"checkpoint": "a security check (checkpoint)", "captcha": "a captcha", "logout": "a sign-in page"}

# one evaluate for both marker lists; a selector the page's engine refuses counts as "not there"
_MARKERS_JS = """(m) => {
  const any = (sels) => sels.some((s) => { try { return !!document.querySelector(s); } catch (e) { return false; } });
  return {captcha: any(m.captcha || []), logout: any(m.logout || [])};
}"""


def _error(message: str):
    from scraper0.core.plans import PlanError
    return PlanError(message)


def _str_list(v, where: str, path: bool = False) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not v or len(v) > MAX_LIST or \
            not all(isinstance(x, str) and x.strip() for x in v):
        raise _error(f"safety: {where} must be a non-empty list of strings")
    if path and not all(x.startswith("/") for x in v):
        raise _error(f"safety: {where} entries are paths starting with /")
    return list(v)


def validate(spec) -> dict:
    """The plan's `safety` block checked → a normalised copy with every key filled in. PlanError naming the
    problem otherwise."""
    if not isinstance(spec, dict):
        raise _error("safety must be an object")
    unknown = set(spec) - KEYS
    if unknown:
        raise _error(f"safety: unknown key {sorted(unknown)[0]!r} (known: {', '.join(sorted(KEYS))})")
    out: dict = {"session_cookie": None, "same_site": "origin", "rate_limit_statuses": [], "throttle_403_paths": [],
                 "url_rules": [], "markers": {"captcha": [], "logout": []}, "http_error": "continue"}
    if spec.get("session_cookie") is not None:
        c = spec["session_cookie"]
        if not isinstance(c, str) or not c.strip() or any(ch in c for ch in " ;=,\t\r\n"):
            raise _error("safety: session_cookie must be a cookie name")
        out["session_cookie"] = c
    if "same_site" in spec:
        if spec["same_site"] not in SAME_SITE:
            raise _error("safety: same_site must be origin or domain")
        out["same_site"] = spec["same_site"]
    if "rate_limit_statuses" in spec:
        st = spec["rate_limit_statuses"]
        if not isinstance(st, list) or len(st) > MAX_LIST or \
                not all(isinstance(x, int) and not isinstance(x, bool) and 100 <= x <= 999 for x in st):
            raise _error("safety: rate_limit_statuses must be a list of HTTP statuses (100-999)")
        out["rate_limit_statuses"] = list(st)
    if "throttle_403_paths" in spec:
        out["throttle_403_paths"] = _str_list(spec["throttle_403_paths"], "throttle_403_paths", path=True)
    if "url_rules" in spec:
        rules = spec["url_rules"]
        if not isinstance(rules, list) or len(rules) > MAX_LIST:
            raise _error("safety: url_rules must be a list of {kind, first_segment | path_prefix | segment_contains}")
        for i, r in enumerate(rules):
            if not isinstance(r, dict) or r.get("kind") not in URL_RULE_KINDS:
                raise _error(f"safety: url_rules[{i}] needs a kind ({', '.join(URL_RULE_KINDS)})")
            matchers = [k for k in URL_MATCHERS if k in r]
            if len(matchers) != 1 or set(r) - {"kind", *URL_MATCHERS}:
                raise _error(f"safety: url_rules[{i}] needs exactly one of {', '.join(URL_MATCHERS)}")
            m = matchers[0]
            if m == "segment_contains":
                v = r[m]
                if not isinstance(v, str) or not v.strip() or "/" in v:
                    raise _error(f"safety: url_rules[{i}].segment_contains must be a text without /")
                val: str | list[str] = v.lower()
            elif m == "path_prefix":
                val = [x.lower() for x in _str_list(r[m], f"url_rules[{i}].path_prefix", path=True)]
            else:
                val = [x.lower().strip("/") for x in _str_list(r[m], f"url_rules[{i}].first_segment")]
                if any("/" in x or not x for x in val):
                    raise _error(f"safety: url_rules[{i}].first_segment entries are single path segments")
            out["url_rules"].append({"kind": r["kind"], m: val})
    if "markers" in spec:
        mk = spec["markers"]
        if not isinstance(mk, dict) or set(mk) - set(MARKER_KINDS):
            raise _error("safety: markers must be {captcha?: [css], logout?: [css]}")
        for k, v in mk.items():
            out["markers"][k] = _str_list(v, f"markers.{k}")
    if "http_error" in spec:
        if spec["http_error"] not in HTTP_ERROR:
            raise _error("safety: http_error must be stop or continue")
        out["http_error"] = spec["http_error"]
    return out


# ------------------------------------------------------------------ URLs

def _bare(host: str) -> str:
    host = host.lower().rstrip(".")
    if host.startswith("www.") and "." in host[4:]:
        return host[4:]
    return host


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


_PORTS = {"http": 80, "https": 443}


def _parts(url: str):
    """(scheme, host, port, path) of an http(s) URL; None otherwise."""
    try:
        p = urlsplit(str(url))
        scheme = p.scheme.lower()
        if scheme not in _PORTS or not p.hostname:
            return None
        return scheme, p.hostname.lower(), p.port or _PORTS[scheme], p.path or "/"
    except ValueError:
        return None


def path_of(url: str) -> str:
    """The path of a URL (no query, no fragment), "/" when there is none."""
    p = _parts(url)
    if p is not None:
        return p[3]
    try:
        return urlsplit(str(url)).path or "/"
    except ValueError:
        return "/"


def _site_id_of(base_url: str) -> str:
    """The site id the server gives this base URL (services/sites.parse_base_url, replicated here to stay standard
    library only): the host lower-cased and IDNA-normalised, without one leading www. (kept when what remains has no
    dot), plus "-<port>" when a port is written, dots replaced by dashes → 127-0-0-1-55643, linkedin-com."""
    p = urlsplit(str(base_url or ""))
    host = (p.hostname or str(base_url or "") or "site").lower()
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        pass
    try:
        port = p.port
    except ValueError:
        port = None
    rest = host.removeprefix("www.")
    host = rest if "." in rest else host
    return (host + (f"-{port}" if port else "")).replace(".", "-")


def _site_desc(base_url: str) -> str:
    """How messages name the site: its site id (linkedin-com), or host:port for a site on an address."""
    p = urlsplit(base_url)
    host = (p.hostname or "").lower()
    if _is_ip(host) or p.port:
        return p.netloc.lower() or base_url
    return _site_id_of(base_url)


class Guard:
    """The safety rules of one local run on the site at `base_url`."""

    def __init__(self, spec: dict, base_url: str):
        self.spec = validate(spec)
        self.base_url = str(base_url).rstrip("/")
        base = _parts(self.base_url)
        if base is None:
            raise _error("safety: the site's base_url must be an http(s) URL")
        self._base = base
        explicit_port = urlsplit(self.base_url).port is not None
        self._exact = _is_ip(base[1]) or explicit_port       # an address or a port: the exact origin only
        self.site_desc = _site_desc(self.base_url)
        self.latched: tuple[str, str, str] | None = None     # (kind, reason, url) of the first latch
        self._attached: list[tuple[object, str, object]] = []

    # -------------------------------------------------------------- same site
    def same_site(self, url: str) -> bool:
        p = _parts(url)
        if p is None:
            return False
        scheme, host, port, _ = p
        b_scheme, b_host, b_port, _ = self._base
        if self._exact:
            return host == b_host and port == b_port and scheme == b_scheme
        if self.spec["same_site"] == "domain":
            bare = _bare(b_host)
            return (host == bare or host.endswith("." + bare)) and port == _PORTS[scheme]
        # origin: one leading www. folded on each side, default ports, https accepted for an http site
        if _bare(host) != _bare(b_host) or port != _PORTS[scheme]:
            return False
        return scheme == b_scheme or (b_scheme == "http" and scheme == "https")

    # -------------------------------------------------------------- rules
    def classify_url(self, url: str) -> str | None:
        """The kind of the first URL rule a same-site URL matches (path only: the query is never read), else
        None."""
        if not self.same_site(url):
            return None
        path = path_of(url).lower()
        segments = [s for s in path.split("/") if s]
        for r in self.spec["url_rules"]:
            if "first_segment" in r:
                hit = bool(segments) and segments[0] in r["first_segment"]
            elif "path_prefix" in r:
                hit = any(path.startswith(p) for p in r["path_prefix"])
            else:
                hit = any(r["segment_contains"] in s for s in segments)
            if hit:
                return r["kind"]
        return None

    def cookie_present(self, context) -> bool:
        """A non-empty, unexpired session cookie for base_url (always true when the block names none). Its value
        is never read beyond "is it empty"."""
        name = self.spec["session_cookie"]
        if not name:
            return True
        try:
            cookies = context.cookies([self.base_url])
        except Exception:  # noqa: BLE001 — the window is gone: no session either
            return False
        now = time.time()
        for c in cookies or []:
            if not isinstance(c, dict) or c.get("name") != name or not c.get("value"):
                continue
            exp = c.get("expires", -1)
            try:
                if exp is None or float(exp) == -1 or float(exp) > now:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _markers(self, page) -> dict:
        mk = self.spec["markers"]
        if not mk["captcha"] and not mk["logout"]:
            return {"captcha": False, "logout": False}
        for attempt in range(2):
            try:
                got = page.evaluate(_MARKERS_JS, {"captcha": mk["captcha"], "logout": mk["logout"]})
                if isinstance(got, dict):
                    return {"captcha": bool(got.get("captcha")), "logout": bool(got.get("logout"))}
            except Exception:  # noqa: BLE001 — a navigation in flight: look once more
                if attempt == 0:
                    try:
                        page.wait_for_timeout(100)
                    except Exception:  # noqa: BLE001
                        pass
        return {"captcha": False, "logout": False}

    def classify(self, page, status: int | None, context) -> tuple[str, str]:
        """→ (kind | "ok" | "http_error", reason), first match: rate-limit status, captcha marker, URL rules,
        session cookie missing, sign-in marker, status >= 400."""
        if status is not None and status in self.spec["rate_limit_statuses"]:
            return "rate_limited", f"status:{status}"
        try:
            url = page.url
        except Exception:  # noqa: BLE001
            url = ""
        marks = self._markers(page)
        if marks["captcha"]:
            return "captcha", "captcha_marker"
        kind = self.classify_url(url)
        if kind is not None:
            return kind, f"path:{path_of(url)}"
        if not self.cookie_present(context):
            return "logout", "no_cookie"
        if marks["logout"]:
            return "logout", "logout_marker"
        if status is not None and status >= 400:
            return "http_error", f"status:{status}"
        return "ok", "ok"

    # -------------------------------------------------------------- latches
    def _latch(self, kind: str, reason: str, url: str) -> None:
        if self.latched is None:
            self.latched = (kind, reason, url)

    def on_response(self, response) -> None:
        if self.latched is not None:
            return
        try:
            url, status = response.url, int(response.status)
        except Exception:  # noqa: BLE001
            return
        if not self.same_site(url):
            return
        if status in self.spec["rate_limit_statuses"]:
            self._latch("rate_limited", f"status:{status}", url)
        elif status == 403 and any(path_of(url).lower().startswith(p.lower()) for p in self.spec["throttle_403_paths"]):
            self._latch("rate_limited", f"status:403 on {path_of(url)}", url)

    def on_navigated(self, frame) -> None:
        if self.latched is not None:
            return
        try:
            if getattr(frame, "parent_frame", None) is not None:      # only the main frame
                return
            url = frame.url
        except Exception:  # noqa: BLE001
            return
        kind = self.classify_url(url)
        if kind is not None:
            self._latch(kind, f"path:{path_of(url)}", url)

    def attach(self, context, page) -> None:
        """Start the latches for the run (removed by detach)."""
        for target, event, handler in ((context, "response", self.on_response),
                                       (page, "framenavigated", self.on_navigated)):
            try:
                target.on(event, handler)
                self._attached.append((target, event, handler))
            except Exception:  # noqa: BLE001 — a closed window: the checks still run
                pass

    def detach(self) -> None:
        for target, event, handler in self._attached:
            try:
                target.remove_listener(event, handler)
            except Exception:  # noqa: BLE001
                pass
        self._attached = []

    # -------------------------------------------------------------- stops
    def message(self, kind: str, reason: str, url: str) -> str:
        where = path_of(url) if url else "/"
        site = self.site_desc
        if kind == "session_missing":
            return (f"{site}: this runner's browser profile has no signed-in session for the site, so nothing was "
                    f"opened. Stop the runner and run: uv run scraper0 agent login {_site_id_of(self.base_url)}")
        if kind == "http_error":
            return f"{site} answered HTTP {reason.split(':', 1)[-1]} at {where}: the runner stopped."
        if kind == "rate_limited":
            status = reason.split(":", 1)[-1].split(" ", 1)[0] if reason.startswith("status:") else "429"
            words = f"a rate limit (HTTP {status})"
        elif kind == "logout" and reason == "no_cookie":
            return (f"{site}: the session ended (the profile is signed out) at {where}: the runner stopped at once "
                    f"and opened nothing more. Sign in in the runner's window, or stop the runner and run: "
                    f"uv run scraper0 agent login {_site_id_of(self.base_url)}")
        else:
            words = _WORDS.get(kind, kind)
        text = (f"{site} showed {words} at {where}: the runner stopped at once and opened nothing more. "
                "Resolve it in the runner's window.")
        if kind == "logout":
            text += f" Or stop the runner and run: uv run scraper0 agent login {_site_id_of(self.base_url)}"
        return text

    def stop(self, kind: str, reason: str, url: str, page=None):
        """The LocalStop of a verdict, with evidence {url (no query), title?}."""
        from scraper0.core.action_plans import LocalStop
        evidence: dict = {}
        page_url = url
        if page is not None:
            try:
                page_url = page.url or url
            except Exception:  # noqa: BLE001
                pass
        try:
            p = urlsplit(str(page_url or url or ""))
            evidence["url"] = f"{p.scheme}://{p.netloc}{p.path}" if p.scheme else (p.path or "")
        except ValueError:
            evidence["url"] = ""
        if page is not None:
            try:
                title = page.title()
                if title:
                    evidence["title"] = str(title)[:200]
            except Exception:  # noqa: BLE001
                pass
        e = LocalStop(CODES[kind], self.message(kind, reason, url or page_url or ""), evidence=evidence)
        e.kind, e.reason = kind, reason
        return e

    def check_latch(self, page=None) -> None:
        """Raise the stop of the first latch, if one fired."""
        if self.latched is not None:
            kind, reason, url = self.latched
            raise self.stop(kind, reason, url, page)

    def before_goto(self, page, context, first: bool) -> None:
        """Before the first goto only the session cookie (missing → session_missing, nothing opened); before
        every later one the latch, then the cookie (missing → logout)."""
        if first:
            if not self.cookie_present(context):
                raise self.stop("session_missing", "no_cookie", self.base_url + "/", None)
            return
        self.check_latch(page)
        if not self.cookie_present(context):
            raise self.stop("logout", "no_cookie", _page_url(page) or self.base_url + "/", page)

    def check(self, page, context, status: int | None = None) -> str:
        """The latch, then the classifier → "ok" (or "http_error" with `http_error: continue`); LocalStop on any
        other verdict."""
        self.check_latch(page)
        kind, reason = self.classify(page, status, context)
        if kind == "ok":
            return "ok"
        if kind == "http_error" and self.spec["http_error"] != "stop":
            return "http_error"
        raise self.stop(kind, reason, _page_url(page), page)


def _page_url(page) -> str:
    try:
        return page.url or ""
    except Exception:  # noqa: BLE001
        return ""
