"""A synthetic LinkedIn-like site for the local runner's tests (spec/roadmap.md Phase 2, slice L).

Written from scratch for the tests, never downloaded, and never talks to LinkedIn: a standard-library
`http.server` on 127.0.0.1 (a free port) whose pages carry the DOM shapes the shipped plans in
`src/scraper0/site_plans/linkedin-com/` read, plus the kind of token-bearing markup a signed-in LinkedIn page has
(a `csrf-token` meta tag, a hidden `<code>` data blob, hidden inputs, `li_at` / `JSESSIONID` cookies, a script
calling `/voyager/api/me` with the CSRF value), so the runner's redaction is exercised.

    uv run python tests/fake_linkedin.py [--port N] [--autologin]      # prints its base URL, Ctrl-C to stop

Signed out, every page but `/login`, `/authwall` and `/checkpoint/…` redirects to `/authwall?sessionRedirect=…`.
The sign-in form posts to `/checkpoint/lg/login-submit` (any username and password), which sets `li_at` and
`JSESSIONID` and redirects to `/feed/` (or the `session_redirect` it carried). With `autologin` the form at `/login`
submits itself after 300 ms (the authwall a plan lands on never does). `expire_sessions()` (or `POST /__control/expire`) forgets every session; `challenge = True`
(or `POST /__control/challenge`, body `off` to clear) sends every signed-in page to `/checkpoint/challenge/`.
The profile page's Experience list comes in two shapes (`experience = "single"` or `"grouped"`, the current company's
roles nested under it), each with LinkedIn's legacy classes or without them (`layout = "classic"` or `"fallback"`).

A second server on another port (`other_url`) stands in for "another host": `/in/redirect-away/` redirects there.
"""
from __future__ import annotations

import argparse
import html
import json
import secrets
import string
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

# ------------------------------------------------------------------ the fixture's content (what the plans must read)

PROFILE = {
    "handle": "williamhgates",
    "name": "Bill Gates",
    "headline": "Chair, Gates Foundation and Founder, Breakthrough Energy",
    "location": "Seattle, Washington, United States",
    "followers": "39,000,000",
    "connections": "500+",
    "about": ("Chair of the Gates Foundation. Founder of Breakthrough Energy. Co-founder of Microsoft. "
              "Voracious reader. Avid traveler. Active blogger."),
    "current_title": "Co-chair",
    "current_company": "Gates Foundation",
}

COMPANY = {
    "slug": "microsoft",
    "name": "Microsoft",
    "tagline": "Every company has a mission. What's ours? To empower every person and every organization to "
               "achieve more.",
    "overview": "Every company has a mission. What's ours? To empower every person and every organization to "
                "achieve more. We believe technology can and should be a force for good.",
    "website": "https://news.microsoft.com/",
    "industry": "Software Development",
    "company_size": "10,001+ employees",
    "headquarters": "Redmond, Washington",
    "founded": "1975",
    "specialties": "Business Software, Developer Tools, Home & Educational Software, Tablets, Search, Advertising, "
                   "Servers, Windows Operating System, Windows Applications & Platforms, Smartphones, Cloud "
                   "Computing, Quantum Computing, Future of Work, Productivity, AI, Artificial Intelligence, "
                   "Machine Learning, Laptops, Mixed Reality, Virtual Reality, Gaming, Developers, and IT "
                   "Professional",
    "followers": "24,513,201",
}

PEOPLE = [
    {"handle": "asha-rao-pm", "name": "Asha Rao", "headline": "Senior Product Manager at Flipkart",
     "location": "Bengaluru, Karnataka, India", "urn": "ACoAAB1x2y3z4AAA"},
    {"handle": "vikram-nair-123", "name": "Vikram Nair", "headline": "Product Manager | Payments | ex-Razorpay",
     "location": "Bangalore Urban, Karnataka, India", "urn": "ACoAAC9q8w7e6BBB"},
    {"handle": "meera-iyer", "name": "Meera Iyer", "headline": "Group Product Manager, Swiggy",
     "location": "Bengaluru, Karnataka, India", "urn": "ACoAAD5t4r3e2CCC"},
]
SEARCH_HIT = "product manager"           # keywords containing this get PEOPLE; anything else, "No results found"
NOT_FOUND_TEXT = "This page doesn't exist"


def _token(n: int, alphabet: str = string.ascii_letters + string.digits + "_-") -> str:
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _e(s) -> str:
    return html.escape(str(s), quote=True)


# ------------------------------------------------------------------ the server

class FakeLinkedIn:
    """The fixture. `start()` → serves on a free 127.0.0.1 port; `stop()` stops both servers.

    Token attributes (for the tests' "never leaves the machine" checks): `li_at` and `jsessionid` (the last
    session issued, `None` before any sign-in), `login_csrf` (the sign-in form's hidden `loginCsrfParam`),
    `page_token` (a hidden `trackingId`-style input on every signed-in page), and `token_values()` (every token
    value ever issued, with and without the `ajax:` prefix)."""

    def __init__(self, port: int = 0, autologin: bool = False):
        self.autologin = autologin
        self.challenge = False
        self.layout = "classic"            # "fallback": the profile and search pages drop LinkedIn's legacy classes
        self.experience = "single"         # "grouped": the current company's roles grouped under it (P2.10)
        self.sessions: dict[str, str] = {}  # li_at → JSESSIONID value
        self.issued: list[str] = []
        self.li_at: str | None = None
        self.jsessionid: str | None = None
        self.login_csrf = "ajax:" + _token(19, string.digits)
        self.page_token = _token(32, string.ascii_letters + string.digits + "+/")
        self.hits: list[str] = []
        self.searches: list[str] = []      # the decoded `keywords` of every search page served
        self.voyager: list[dict] = []      # {"csrf_header", "csrf_query"} of every /voyager/api/me call
        self.logins = 0
        self._lock = threading.Lock()
        self._srv = _Server(("127.0.0.1", port), _Handler, self)
        self._other = _Server(("127.0.0.1", 0), _OtherHandler, self)
        self._threads: list[threading.Thread] = []

    # -------------------------------------------------------------- lifecycle
    def start(self) -> FakeLinkedIn:
        for srv in (self._srv, self._other):
            t = threading.Thread(target=srv.serve_forever, name="fake-linkedin", daemon=True)
            t.start()
            self._threads.append(t)
        return self

    def stop(self) -> None:
        for srv in (self._srv, self._other):
            srv.shutdown()
            srv.server_close()

    def __enter__(self) -> FakeLinkedIn:
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self._srv.server_address[1]}"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}"

    @property
    def other_host(self) -> str:
        return f"127.0.0.1:{self._other.server_address[1]}"

    @property
    def other_url(self) -> str:
        return f"http://{self.other_host}"

    # -------------------------------------------------------------- state
    def new_session(self) -> tuple[str, str]:
        li_at = "AQEDA" + _token(40)
        jsession = "ajax:" + _token(19, string.digits)
        with self._lock:
            self.sessions[li_at] = jsession
            self.issued += [li_at, jsession]
            self.li_at, self.jsessionid = li_at, jsession
            self.logins += 1
        return li_at, jsession

    def expire_sessions(self) -> None:
        with self._lock:
            self.sessions.clear()

    def token_values(self) -> list[str]:
        """Every secret value this fixture ever put on a page, in a cookie or in a URL."""
        vals = [*self.issued, self.login_csrf, self.page_token]
        return sorted({v for v in vals} | {v.removeprefix("ajax:") for v in vals if v.startswith("ajax:")})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, site: FakeLinkedIn):
        super().__init__(addr, handler)
        self.site = site


# ------------------------------------------------------------------ pages

STYLE = ("<style>body{font-family:sans-serif;margin:0} header{background:#fff;border-bottom:1px solid #ddd;"
         "padding:4px 16px} main{padding:16px;max-width:900px} .visually-hidden{position:absolute;width:1px;"
         "height:1px;overflow:hidden;clip:rect(0 0 0 0)} .inline{display:inline}</style>")


def _doc(title: str, body: str, head: str = "") -> str:
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{_e(title)}</title>{head}{STYLE}'
            f"</head><body>{body}</body></html>")


def _signed_in_doc(site: FakeLinkedIn, jsession: str, title: str, main: str, search_value: str = "") -> str:
    """The chrome every signed-in page shares: the global nav (the plans' sign-in anchors), the CSRF meta tag,
    a hidden data blob and input carrying session values, and a script calling the voyager API with the token."""
    blob = _e(json.dumps({"JSESSIONID": jsession, "csrfToken": jsession, "clientPageInstanceId": _token(12)}))
    head = f'<meta name="csrf-token" content="{_e(jsession)}"><meta name="pageKey" content="d_flagship3">'
    nav = (
        '<header id="global-nav" class="global-nav" role="banner"><div class="global-nav__content">'
        f'<a href="/feed/" class="global-nav__logo">Fake-in</a>'
        '<input class="search-global-typeahead__input" placeholder="Search" aria-label="Search" '
        f'value="{_e(search_value)}">'
        '<nav class="global-nav__nav"><ul class="global-nav__primary-items">'
        '<li><a class="global-nav__primary-link" href="/feed/">Home</a></li>'
        '<li><a class="global-nav__primary-link" href="/mynetwork/">My Network</a></li>'
        '<li><button class="global-nav__primary-link global-nav__primary-link-me-menu-trigger" type="button">'
        '<img class="global-nav__me-photo" width="24" height="24" alt="Asha Test" '
        'src="data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw=="> Me</button></li>'
        "</ul></nav></div></header>")
    tail = (
        f'<code id="bpr-guid-1001" style="display: none">{blob}</code>'
        f'<form id="hidden-tracking" style="display:none"><input type="hidden" name="csrfToken" value="{_e(jsession)}">'
        f'<input type="hidden" name="trackingId" value="{_e(site.page_token)}"></form>'
        "<script>(function(){var t=document.querySelector('meta[name=\"csrf-token\"]').content;"
        "fetch('/voyager/api/me?csrfToken='+encodeURIComponent(t),{headers:{'csrf-token':t}})"
        ".then(function(r){return r.text()}).catch(function(){});})();</script>")
    return _doc(title, nav + main + tail, head)


def _sign_in_page(site: FakeLinkedIn, redirect: str, title: str = "LinkedIn Login, Sign in | LinkedIn",
                  auto: bool = False) -> str:
    """The sign-in form. `auto` (only `/login` with `autologin`; never the authwall a plan lands on) submits it."""
    auto = ("<script>setTimeout(function(){document.querySelector('form.login__form').submit();}, 300);</script>"
            if auto else "")
    form = (
        '<main class="app__content"><h1 class="header__content__heading">Sign in</h1>'
        '<form class="login__form" method="post" action="/checkpoint/lg/login-submit">'
        f'<input type="hidden" name="loginCsrfParam" value="{_e(site.login_csrf)}">'
        f'<input type="hidden" name="session_redirect" value="{_e(redirect)}">'
        '<label for="username">Email or phone</label>'
        '<input id="username" name="session_key" type="text" value="asha@example.org" autocomplete="username">'
        '<label for="password">Password</label>'
        '<input id="password" name="session_password" type="password" value="not-a-real-password">'
        '<button class="btn__primary--large" type="submit" aria-label="Sign in">Sign in</button>'
        f"</form></main>{auto}")
    return _doc(title, form)


def _profile_main(site: FakeLinkedIn) -> str:
    p = PROFILE
    if site.layout == "fallback":       # newer markup: no legacy text-heading / artdeco classes on the top card
        top = (f'<section class="pv-top"><div class="ph5"><h1>{_e(p["name"])}</h1>'
               f'<div class="text-body-medium">{_e(p["headline"])}</div>'
               f'<div><span class="text-body-small">{_e(p["location"])}</span></div>')
    else:
        top = (
            '<section class="artdeco-card pv-top-card" data-member-id="1234567"><div class="ph5 pb5">'
            '<div class="mt2 relative"><div><h1 class="text-heading-xlarge inline t-24 v-align-middle break-words">'
            f'{_e(p["name"])}</h1></div>'
            f'<div class="text-body-medium break-words">{_e(p["headline"])}</div>'
            '<div class="mt2"><span class="text-body-small inline t-black--light break-words">'
            f'{_e(p["location"])}</span> <span class="pv-text-details__separator">·</span> '
            '<a href="#contact-info" class="link-without-visited-state">Contact info</a></div></div>')
    top += ('<ul class="pv-top-card--list">'
            f'<li class="text-body-small"><span class="t-bold">{_e(p["followers"])}</span> followers</li>'
            f'<li class="text-body-small"><span class="t-bold">{_e(p["connections"])}</span> connections</li>'
            "</ul></div></section>")
    about = (
        '<section class="artdeco-card pv-profile-card"><div id="about" class="pv-profile-card__anchor"></div>'
        '<div class="pvs-header__container"><h2 class="pvs-header__title"><span aria-hidden="true">About</span>'
        '<span class="visually-hidden">About</span></h2></div>'
        '<div class="display-flex ph5 pv3"><div class="inline-show-more-text full-width">'
        f'<span aria-hidden="true">{_e(p["about"])}</span><span class="visually-hidden">{_e(p["about"])}</span>'
        "</div></div></section>")
    exp_items = _experience_items(site)
    experience = (
        '<section class="artdeco-card pv-profile-card"><div id="experience" class="pv-profile-card__anchor"></div>'
        '<div class="pvs-header__container"><h2 class="pvs-header__title"><span aria-hidden="true">Experience</span>'
        f'</h2></div><ul class="pvs-list">{exp_items}</ul></section>')
    return f'<main class="scaffold-layout__main" id="main" role="main">{top}{about}{experience}</main>'


def _role(site: FakeLinkedIn, title: str, company: str | None, dates: str, description: str = "") -> str:
    """One role's lines: the bold first line, then (single layout) the company line and the dates; a role with a
    description carries it in a nested sub-list with no bold line, as LinkedIn does."""
    fallback = site.layout == "fallback"

    def line(cls: str, text: str) -> str:
        if fallback:
            return f'<span class="{cls.split()[0]}"><span>{_e(text)}</span></span>'
        return (f'<span class="{cls}"><span aria-hidden="true">{_e(text)}</span>'
                f'<span class="visually-hidden">{_e(text)}</span></span>')
    if fallback:
        bold = f'<div class="t-bold"><span>{_e(title)}</span></div>'
    else:
        bold = ('<div class="display-flex align-items-center mr1 t-bold">'
                f'<span aria-hidden="true">{_e(title)}</span><span class="visually-hidden">{_e(title)}</span></div>')
    out = bold + (line("t-14 t-normal", company) if company else "") + line("t-14 t-normal t-black--light", dates)
    if description:
        out += ('<div class="pvs-entity__sub-components"><ul><li><div class="inline-show-more-text">'
                f'<span aria-hidden="true">{_e(description)}</span></div></li></ul></div>')
    return out


def _group(site: FakeLinkedIn, company: str, tenure: str, roles: list[tuple[str, str]]) -> str:
    """Several roles at one company, as LinkedIn groups them: the company in the bold first line (inside the link
    to the company), the tenure under it, the roles in a nested list, each with its own bold title line."""
    item = "pvs-list__item" if site.layout == "fallback" else "artdeco-list__item pvs-list__item--line-separated"
    sub = "" if site.layout == "fallback" else ' class="pvs-list__paged-list-item"'
    head = _role(site, company, None, tenure).replace(
        '<div class="', '<a href="/company/1234/"><div class="', 1).replace("</div>", "</div></a>", 1)
    nested = "".join(f"<li{sub}>{_role(site, t, None, d, f'What the {t} role covered.')}</li>" for t, d in roles)
    return (f'<li class="{item}"><div class="display-flex flex-column">{head}</div>'
            f'<div class="pvs-entity__sub-components"><ul class="pvs-list">{nested}</ul></div></li>')


def _experience_items(site: FakeLinkedIn) -> str:
    """The Experience list. `site.experience == "single"`: the current role on its own (title in bold, company under
    it, with a description sub-list), then an earlier company with grouped roles. `"grouped"`: the current company
    first with its roles grouped under it (company in bold, the newest role first in the nested list)."""
    p = PROFILE
    item = "pvs-list__item" if site.layout == "fallback" else "artdeco-list__item pvs-list__item--line-separated"
    earlier = _group(site, "Microsoft", "44 yrs", [("Technology Advisor", "2014 - Present"),
                                                   ("Co-founder", "Apr 1975 - Present")])
    if site.experience == "grouped":
        return _group(site, p["current_company"], "25 yrs", [(p["current_title"], "Jan 2000 - Present"),
                                                              ("Trustee", "1999 - 2000")]) + earlier
    current = _role(site, p["current_title"], p["current_company"], "Jan 2000 - Present",
                    "Sharing our wealth with the world.")
    return f'<li class="{item}"><div class="display-flex flex-column">{current}</div></li>{earlier}'


def _not_found_main() -> str:
    return ('<main class="app__content" role="main"><section class="not-found">'
            f'<h2 class="not-found__title">{_e(NOT_FOUND_TEXT)}</h2>'
            "<p>Please check your URL or return to LinkedIn home.</p>"
            '<a href="/feed/">Go to your feed</a></section></main>')


def _company_main() -> str:
    c = COMPANY

    def row(label, value, link=False):
        v = f'<a href="{_e(value)}" rel="noopener noreferrer">{_e(value)}</a>' if link else _e(value)
        return f'<dt><h3 class="text-heading-medium">{_e(label)}</h3></dt><dd class="mb4 t-black--light">{v}</dd>'
    details = (row("Website", c["website"], link=True) + row("Industry", c["industry"])
               + row("Company size", c["company_size"])
               + '<dd class="t-black--light text-body-medium mb1">228,104 associated members</dd>'
               + row("Headquarters", c["headquarters"]) + row("Founded", c["founded"])
               + row("Specialties", c["specialties"]))
    return (
        '<main class="scaffold-layout__main" id="main" role="main">'
        '<section class="org-top-card artdeco-card"><div class="org-top-card__primary-content">'
        f'<h1 class="org-top-card-summary__title" title="{_e(c["name"])}">{_e(c["name"])}</h1>'
        f'<p class="org-top-card-summary__tagline">{_e(c["tagline"])}</p>'
        '<div class="org-top-card-summary-info-list">'
        f'<div class="org-top-card-summary-info-list__info-item">{_e(c["industry"])}</div>'
        f'<div class="org-top-card-summary-info-list__info-item">{_e(c["headquarters"])}</div>'
        f'<div class="org-top-card-summary-info-list__info-item">{_e(c["followers"])} followers</div>'
        "</div></div>"
        '<nav class="org-page-navigation"><ul><li><a href="/company/microsoft/">Home</a></li>'
        '<li><a href="/company/microsoft/about/" aria-current="page">About</a></li>'
        '<li><a href="/company/microsoft/posts/">Posts</a></li><li><a href="/company/microsoft/jobs/">Jobs</a></li>'
        "</ul></nav></section>"
        '<section class="org-page-details-module__card-spacing artdeco-card">'
        '<h2 class="text-heading-xlarge">Overview</h2>'
        f'<p class="break-words white-space-pre-wrap t-black--light text-body-medium">{_e(c["overview"])}</p>'
        f'<dl class="overflow-hidden">{details}</dl></section></main>')


def _search_main(site: FakeLinkedIn, keywords: str) -> str:
    if SEARCH_HIT not in keywords.lower():
        return ('<main class="scaffold-layout__main" role="main"><div class="search-results-container">'
                '<section class="artdeco-empty-state"><h2 class="artdeco-empty-state__headline">No results found</h2>'
                "<p>Try shortening or rephrasing your search.</p></section></div></main>")
    items = []
    for p in PEOPLE:
        href = f'{site.base_url}/in/{p["handle"]}?miniProfileUrn=urn%3Ali%3Afs_miniProfile%3A{p["urn"]}'
        if site.layout == "fallback":     # newer markup: obfuscated classes, only the list role and hrefs stay
            items.append(
                '<li class="xq1h3o"><div class="ab12cd">'
                f'<a class="zz9y" href="{_e(href)}"><span dir="ltr"><span aria-hidden="true">{_e(p["name"])}</span>'
                f'<span class="visually-hidden">View {_e(p["name"])}\u2019s profile</span></span></a>'
                f'<div class="t-14 t-black t-normal">{_e(p["headline"])}</div>'
                f'<div class="t-14 t-normal">{_e(p["location"])}</div></div></li>')
        else:
            items.append(
                '<li class="reusable-search__result-container"><div class="entity-result">'
                '<div class="entity-result__item"><div class="entity-result__universal-image">'
                f'<a class="app-aware-link" href="{_e(href)}" aria-hidden="true" tabindex="-1">'
                f'<img alt="{_e(p["name"])}" width="48" height="48"></a></div>'
                '<div class="entity-result__content"><div class="mb1"><div class="t-roman t-sans">'
                '<span class="entity-result__title-line"><span class="entity-result__title-text t-16">'
                f'<a class="app-aware-link" href="{_e(href)}"><span dir="ltr">'
                f'<span aria-hidden="true"><!---->{_e(p["name"])}<!----></span>'
                f'<span class="visually-hidden">View {_e(p["name"])}\u2019s profile</span></span></a></span>'
                '<span class="entity-result__badge t-14 t-normal t-black--light"> · 2nd</span></span></div>'
                f'<div class="entity-result__primary-subtitle t-14 t-black t-normal">{_e(p["headline"])}</div>'
                f'<div class="entity-result__secondary-subtitle t-14 t-normal">{_e(p["location"])}</div>'
                "</div></div></div></div></li>")
    list_class = "" if site.layout == "fallback" else ' class="reusable-search__entity-result-list list-style-none"'
    return ('<main class="scaffold-layout__main" role="main"><div class="search-results-container">'
            f'<h2 class="pb2 t-black--light t-14">About {len(PEOPLE)} results</h2>'
            f'<div><ul role="list"{list_class}>{"".join(items)}</ul></div></div></main>')


# ------------------------------------------------------------------ handler

class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # quiet
        pass

    @property
    def site(self) -> FakeLinkedIn:
        return self.server.site

    # -------------------------------------------------------------- plumbing
    def _send(self, status: int, body: str = "", ctype: str = "text/html; charset=utf-8",
              headers: list[tuple[str, str]] | None = None) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers or []:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _redirect(self, location: str, headers: list[tuple[str, str]] | None = None) -> None:
        self._send(302, "", headers=[("Location", location), *(headers or [])])

    def _cookies(self) -> dict[str, str]:
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k:
                out[k] = v
        return out

    def _session(self) -> str | None:
        """The JSESSIONID value of a live session, or None (signed out)."""
        li_at = self._cookies().get("li_at")
        return self.site.sessions.get(li_at) if li_at else None

    def _body(self) -> str:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode("utf-8", "replace") if n else ""

    # -------------------------------------------------------------- routes
    def do_HEAD(self):  # noqa: N802
        self.do_GET()

    def do_GET(self):  # noqa: N802
        site = self.site
        site.hits.append(self.path)
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        if path == "/favicon.ico":
            return self._send(404, "", "text/plain")
        jsession = self._session()
        if path in ("/login", "/uas/login"):
            if jsession:
                return self._redirect("/feed/")
            return self._send(200, _sign_in_page(site, (query.get("session_redirect") or ["/feed/"])[0],
                                                auto=site.autologin))
        if path == "/authwall":
            redirect = (query.get("sessionRedirect") or ["/feed/"])[0]
            return self._send(200, _sign_in_page(site, redirect, "Sign Up | LinkedIn"))
        if path.startswith("/checkpoint/"):
            return self._send(200, _doc("Security Verification | LinkedIn",
                                        '<main class="app__content"><h1>Let\'s do a quick security check</h1>'
                                        "<p>We noticed some unusual activity. Please verify it's you.</p></main>"))
        if not jsession:
            here = site.base_url + self.path
            return self._redirect("/authwall?trk=bf&trkInfo=AQE&sessionRedirect=" + quote(here, safe=""))
        if site.challenge:              # the challenge URL carries the session's CSRF value, as LinkedIn's can
            return self._redirect("/checkpoint/challenge/AgG1Hc?ut=" + _token(12) + "&csrfToken="
                                  + quote(jsession, safe=""))
        if path == "/voyager/api/me":
            site.voyager.append({"csrf_header": self.headers.get("csrf-token"),
                                 "csrf_query": (query.get("csrfToken") or [None])[0]})
            ok = self.headers.get("csrf-token") == jsession
            body = {"plainId": 1234567, "miniProfile": {"firstName": "Asha", "lastName": "Test"},
                    "csrfToken": jsession} if ok else {"status": 403}
            return self._send(200 if ok else 403, json.dumps(body), "application/json")
        if path == "/feed/":
            return self._send(200, _signed_in_doc(site, jsession, "Feed | LinkedIn",
                                                  '<main class="scaffold-layout__main" role="main">'
                                                  "<h2>Start a post</h2><p>Your feed</p></main>"))
        if path == "/in/redirect-away/":
            return self._redirect(site.other_url + "/landing")
        if path.startswith("/in/"):
            handle = path[len("/in/"):].strip("/")
            if unquote(handle) == PROFILE["handle"]:
                return self._send(200, _signed_in_doc(site, jsession, f'{PROFILE["name"]} | LinkedIn',
                                                      _profile_main(site)))
            return self._send(404, _signed_in_doc(site, jsession, "Page not found | LinkedIn", _not_found_main()))
        if path.startswith("/company/"):
            rest = path[len("/company/"):].strip("/").split("/")
            if rest and rest[0] == COMPANY["slug"]:
                if rest[1:] != ["about"]:
                    return self._redirect(f"/company/{COMPANY['slug']}/about/")
                return self._send(200, _signed_in_doc(site, jsession, f'{COMPANY["name"]}: About | LinkedIn',
                                                      _company_main()))
            return self._send(404, _signed_in_doc(site, jsession, "Page not found | LinkedIn", _not_found_main()))
        if path == "/search/results/people/":
            keywords = (query.get("keywords") or [""])[0]
            site.searches.append(keywords)
            return self._send(200, _signed_in_doc(site, jsession, f"{keywords} | Search | LinkedIn",
                                                  _search_main(site, keywords), search_value=keywords))
        return self._send(404, _signed_in_doc(site, jsession, "Page not found | LinkedIn", _not_found_main()))

    def do_POST(self):  # noqa: N802
        site = self.site
        site.hits.append("POST " + self.path)
        path = urlsplit(self.path).path
        body = self._body()
        if path == "/__control/expire":
            site.expire_sessions()
            return self._send(200, '{"ok": true}', "application/json")
        if path == "/__control/challenge":
            site.challenge = body.strip().lower() != "off"
            return self._send(200, json.dumps({"challenge": site.challenge}), "application/json")
        if path == "/checkpoint/lg/login-submit":
            form = parse_qs(body)
            if (form.get("loginCsrfParam") or [None])[0] != site.login_csrf or not form.get("session_key"):
                return self._send(400, _doc("Sign in | LinkedIn", "<main><h1>Something went wrong</h1></main>"))
            li_at, jsession = site.new_session()
            target = (form.get("session_redirect") or ["/feed/"])[0]
            if not target.startswith(site.base_url + "/") and not target.startswith("/"):
                target = "/feed/"
            cookies = [("Set-Cookie", f"li_at={li_at}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000"),
                       ("Set-Cookie", f'JSESSIONID="{jsession}"; Path=/; SameSite=Lax; Max-Age=31536000'),
                       ("Set-Cookie", "lang=v=2&lang=en-us; Path=/")]
            return self._redirect(target, cookies)
        return self._send(404, "", "text/plain")


class _OtherHandler(BaseHTTPRequestHandler):
    """Another host: where `/in/redirect-away/` sends the browser."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def do_GET(self):  # noqa: N802
        data = _doc("Elsewhere", "<main><h1>Elsewhere</h1><p>not the site</p></main>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="A synthetic LinkedIn-like site for the local runner's tests.")
    ap.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: a free one)")
    ap.add_argument("--autologin", action="store_true", help="the sign-in page submits itself after 300 ms")
    args = ap.parse_args(argv)
    site = FakeLinkedIn(args.port, autologin=args.autologin).start()
    print(site.base_url, flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        site.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
