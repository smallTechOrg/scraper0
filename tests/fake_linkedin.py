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
`layout = "today"` is today's markup (generated class names): the nav is a `[data-testid="primary-nav"]` with no
`#global-nav`, `global-nav__*` class or `<header>`; the profile's top card is a `[componentkey$='Topcard']` section
with the name in an `h2` (no `h1` anywhere on the page), About and Experience are `componentkey` sections; people
results are `[role='list'] > div:has(figure)` rows. `nav_delay_ms` (default 0) renders the nav that long after the
document loads, as LinkedIn's app shell does (a session check sees the page before its nav).
Other names for the same records: `PROFILE_ALIASES` (handles: a non-ASCII one, one containing "login") answer like
`williamhgates`, `COMPANY_ALIASES` (slugs containing "login", "signup", "checkpoint", a non-ASCII one, one with
`.` and `~`) like `microsoft`; a request path is percent-decoded before it is compared.

A second server on another port (`other_url`) stands in for "another host": `/in/redirect-away/` redirects there.

Phase 3 (spec/roadmap.md Phase 3, slice L): the pages sales0's worker reads, shaped like today's LinkedIn (generated
class names; anchors on `data-view-name`, `data-testid`, `componentkey`, ARIA roles and labels, link hrefs) and like
sales0's own fixture (`sales0/linkedin_fixture/`), written from scratch:
- `/search/results/content/?keywords=…`: keywords containing `ai trainer` give 12 `SEARCH_POSTS`, 4 at load and 4
  more per wheel gesture through a same-site `fetch('/voyager/api/search/posts?start=…')`; anything else shows
  "No results found". Each card has an actor block, a truncated text with a "…more" toggle, counts, hashtag links
  and a "…" control menu whose `[role="menu"]` portal offers "Save", "Copy link to post" and "Not interested".
  "Copy link to post" calls `navigator.clipboard.writeText` with `<base>/feed/update/<urn>/` for even cards (0, 2,
  …) and `https://lnkd.in/p/<code>` for odd ones; no card's HTML names its URN (only the page script knows it).
  `feed_layout`: `"sdui"` (default), `"urn"` (legacy cards with `data-urn` and a post link) or `"listitem"` (no
  `data-view-name` anywhere).
- `/in/williamhgates/recent-activity/all/`: 5 posts (3 by him, 2 he reacted to); `/company/microsoft/posts/`: 4;
  `/company/microsoft/`: the company home page (about text, and a recent-posts section that renders after the first
  scroll).
- Safety controls (also `POST /__control/safety` with `{"kind", "after"?}`): `safety("rate_limit", after=N)` (the
  first N voyager calls answer, every later one is 429), `safety("doc_999")`, `safety("doc_403")` (signed-in pages
  answer 999 / 403), `safety("captcha")` (pages get `iframe[src*="captcha"]`; with `after=N` a later voyager call
  makes the page show one), `safety("checkpoint")` (gotos and voyager calls redirect to `/checkpoint/challenge/`;
  with `after=N` from the (N+1)th voyager call on, and the page follows it), `safety("logout_after", N)` (the (N+1)th
  voyager call ends the session, deletes `li_at` and the page goes to `/login`); `drop_cookie()` (the next response
  deletes `li_at`, `POST /__control/drop_cookie`); `clicks()` (every click the page saw, by element: `see_more`,
  `menu_trigger`, `menu_item` with its label, or `other`; `GET /__control/clicks`); `clipboard_calls()` (calls of
  the page's own `Clipboard.prototype.writeText`/`write`, spied before any other script; `GET
  /__control/clipboard_calls`); `reset()` (`POST /__control/reset`). Every voyager call is counted
  (`voyager_calls`); a page's `/voyager/api/me` call is the first of each page load.

Phase 5 (spec/local-runner.md P5.14, roadmap Phase 5 slice F): the company-admin pages (the feed's "Pages you manage"
aside and Me menu, the admin view, the composer and scheduler, the scheduled-posts view, the delete confirm, the
schedule and delete calls, the image assets) live in tests/fake_linkedin_admin.py, mixed in as `AdminState`; its
docstring lists the state, knobs and inspection. `safety("captcha_on_composer")` shows the captcha iframe when the
composer opens; `reset()` also restores the admin defaults.
"""
from __future__ import annotations

import argparse
import html
import json
import secrets
import string
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

import fake_linkedin_admin as admin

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
     "location": "Bengaluru, Karnataka, India", "urn": "ACoAAB1x2y3z4AAA",
     # P3.13: the "Current:" line wraps ("Senior PM at\nFlipkart" in the row's text); the plan collapses it
     "current": ("Senior PM at", "Flipkart")},
    {"handle": "vikram-nair-123", "name": "Vikram Nair", "headline": "Product Manager | Payments | ex-Razorpay",
     "location": "Bangalore Urban, Karnataka, India", "urn": "ACoAAC9q8w7e6BBB"},
    {"handle": "meera-iyer", "name": "Meera Iyer", "headline": "Group Product Manager, Swiggy",
     "location": "Bengaluru, Karnataka, India", "urn": "ACoAAD5t4r3e2CCC"},
]
SEARCH_HIT = "product manager"           # keywords containing this get PEOPLE; anything else, "No results found"
NOT_FOUND_TEXT = "This page doesn't exist"

# ------------------------------------------------------------------ Phase 3: posts (synthetic, never real people)

POST_HIT = "ai trainer"                  # post searches whose keywords contain this get SEARCH_POSTS
PAGE_SIZE = 4                            # cards at load, and per wheel gesture
LOAD_LATENCY_S = 0.3                     # a voyager page of results takes this long, like LinkedIn's XHR paging
FEED_LAYOUTS = ("sdui", "urn", "listitem")
SAFETY_KINDS = ("rate_limit", "doc_999", "doc_403", "captcha", "checkpoint", "logout_after", "captcha_on_composer")


def _post(i: int, handle: str, name: str, headline: str, age: str, head: str, tail: str, hashtags=(),
          reactions: int = 0, comments: int = 0, reposts: int = 0, kind: str = "in", reacted_by: str | None = None,
          series: int = 74) -> dict:
    """One synthetic post. `text` is what a reader sees after "see more": `head` + `tail` + the hashtags."""
    tags = " ".join("#" + t for t in hashtags)
    full_tail = tail + (("\n" + tags) if tags else "")
    return {"index": i, "key": f"Kq{series}{i:02d}xZ9aB3dE", "urn": f"urn:li:activity:{series}1234567890123{i:04d}",
            "short": f"https://lnkd.in/p/d{series}{i:02d}Xk", "handle": handle, "name": name, "headline": headline,
            "age": age, "head": head, "tail": full_tail, "hashtags": list(hashtags), "text": head + full_tail,
            "reactions": reactions, "comments": comments, "reposts": reposts, "kind": kind,
            "reacted_by": reacted_by}


SEARCH_POSTS = [
    _post(0, "priya-menon-ld", "Priya Menon", "Head of Learning & Development at Northwind Logistics", "2d",
          "We are hiring an AI trainer for a 2-day Generative AI workshop for 30 managers in Mumbai.",
          "\nOffline, first week of December. Topics: prompt writing and practical AI use cases for operations. "
          "Please send proposals and per-day rates to learning@northwind.example.", ("aitrainer", "hiring"), 128, 14, 3),
    _post(1, "rahul-verma-hr", "Rahul Verma", "HR Business Partner | Talent | Culture", "5h",
          "Looking for an AI trainer who can run a hands-on ChatGPT session for our sales team.",
          " Half a day, in person in Pune, for about 40 people. DM me with your profile and availability.",
          ("aitraining",), 56, 9, 1),
    _post(2, "ananya-iyer", "Ananya Iyer", "Founder, BrightPath Academy", "1w",
          "Our college needs an AI trainer for a 5-day faculty development programme on machine learning.",
          "\nOnline sessions in January, 2 hours a day. Share your syllabus and fees with us.",
          ("facultydevelopment", "machinelearning"), 210, 33, 12),
    _post(3, "karan-shah-ops", "Karan Shah", "Operations Director at Meridian Foods", "3d",
          "Requirement: corporate AI trainer for a data analytics bootcamp for 25 analysts.",
          " Hyderabad, mid January, three days. Please share commercials and past client list.", ("requirement",),
          17, 4, 0),
    _post(4, "neha-kapoor", "Neha Kapoor", "L&D Manager | Leadership Programmes", "4d",
          "Seeking an AI trainer to design a prompt engineering course for 60 support agents.",
          "\nBlended format: two live sessions and self-paced material. Budget approved for this quarter.",
          ("promptengineering", "aitrainer"), 89, 11, 2),
    _post(5, "arjun-reddy-cto", "Arjun Reddy", "CTO at Lattice Health", "6d",
          "We want an AI trainer to upskill our engineers on retrieval-augmented generation.",
          " Two workshops in Bengaluru next month. Recommendations welcome in the comments.", ("genai",), 301, 47, 9),
    _post(6, "fatima-khan-pm", "Fatima Khan", "Programme Manager, SkillBridge Foundation", "1d",
          "Calling AI trainers: we are building a free AI literacy course for 500 school teachers.",
          "\nVolunteer and paid roles. Kannada or Hindi speakers preferred. Apply through our website.",
          ("ailiteracy", "education"), 412, 58, 40),
    _post(7, "vikas-gupta", "Vikas Gupta", "Head of Training, Orion Bank", "2w",
          "Orion Bank is empanelling AI trainers for its 2026 leadership calendar.",
          " Corporate trainers with BFSI experience, please write to training@orion.example with your deck.",
          ("empanelment", "bfsi"), 73, 6, 5),
    _post(8, "sneha-pillai", "Sneha Pillai", "Talent Acquisition Lead at Quanta Retail", "8h",
          "Hiring: full-time AI trainer to join our L&D team in Chennai.",
          "\nYou will run weekly AI tools clinics for store managers. Five years of training experience needed.",
          ("hiring", "chennaijobs"), 44, 8, 1),
    _post(9, "manoj-kumar-ld", "Manoj Kumar", "Learning Consultant", "5d",
          "Any recommendations for an AI trainer for a one-day executive briefing?",
          " Audience is the board and CXOs, about 12 people, Delhi. Practical, not theory.", (), 19, 22, 0),
    _post(10, "divya-joshi", "Divya Joshi", "People & Culture, Nimbus Software", "3w",
          "We are looking for an AI trainer for a three-week programme on AI for product managers.",
          "\nHybrid, Gurugram office. Please share outlines; we decide by the end of the month.", ("productmanagement",),
          65, 10, 2),
    _post(11, "rohit-bansal", "Rohit Bansal", "Founder, Kite Labs", "1mo",
          "Wanted: AI trainer for our startup's quarterly offsite, a two-hour hands-on session.",
          " Goa, 20 people. Fun and practical. Ping me with your rate card.", ("startups",), 33, 5, 1),
]

GATES = "williamhgates"
# other handles / slugs served with the same records (audit L2, L3): non-ASCII, `.` and `~`, and names containing the
# words of LinkedIn's sign-in URLs (`/login`, `/signup`, `/checkpoint/`), which must not read as a sign-in page
PROFILE_ALIASES = ("jos\u00e9-garc\u00eda", "loginova-maria")
COMPANY_ALIASES = ("loginradius", "signupgenius", "checkpoint", "soci\u00e9t\u00e9-exemple", "acme.labs~eu")
LAYOUTS = ("classic", "fallback", "today")
ACTIVITY_POSTS = [
    _post(0, GATES, "Bill Gates", "Chair, Gates Foundation and Founder, Breakthrough Energy", "1d",
          "Malaria deaths have fallen by more than half since 2000.",
          "\nNew tools could finish the job in our lifetime. Here is what I learned on my trip.", ("malaria",),
          5120, 312, 140, series=75),
    _post(1, "sunita-rao-climate", "Sunita Rao", "Climate researcher", "2d",
          "Our team published a new study on low-carbon cement this week.",
          " The results surprised us: the cost gap is closing faster than expected.", (), 820, 41, 12,
          reacted_by="Bill Gates likes this", series=75),
    _post(2, GATES, "Bill Gates", "Chair, Gates Foundation and Founder, Breakthrough Energy", "4d",
          "Five books I loved this year, and why each one stuck with me.",
          "\nThe list is a mix of history, science and one novel I could not put down.", ("books",), 9300, 870, 410,
          series=75),
    _post(3, "dev-mehta-health", "Dev Mehta", "Public health physician", "5d",
          "Community health workers in our district now reach every village each month.",
          " A simple phone app made the difference for the schedules.", (), 1290, 77, 30,
          reacted_by="Bill Gates celebrates this", series=75),
    _post(4, GATES, "Bill Gates", "Chair, Gates Foundation and Founder, Breakthrough Energy", "1w",
          "AI tutors are starting to help teachers in real classrooms.",
          "\nI visited a school where every student gets feedback on their writing the same day.", ("education",),
          7400, 640, 220, series=75),
]
COMPANY_POSTS = [
    _post(i, "microsoft", "Microsoft", "24,513,201 followers", age, head, tail, tags, kind="company", series=76)
    for i, (age, head, tail, tags) in enumerate([
        ("1d", "Introducing new AI features for small businesses.",
         "\nThey help with invoices, scheduling and customer email.", ("AI",)),
        ("3d", "Meet the engineers building our next datacenter in Pune.",
         " The site runs on renewable power from day one.", ()),
        ("1w", "Our skilling programme reached 2 million learners in India this year.",
         "\nFree courses on cloud, data and AI remain open.", ("skills",)),
        ("2w", "A look back at this year's developer conference.", " Watch the keynotes on demand.", ()),
    ])
]
COMPANY_HOME = {
    "about": "Software Development · Redmond, Washington · 24,513,201 followers",
    "lazy_heading": "Page posts",
    "lazy_posts": ["Microsoft opens a new AI skilling centre in Hyderabad with 200 seats.",
                   "Our latest sustainability report is out: 100% renewable energy across Indian datacenters."],
}


def _token(n: int, alphabet: str = string.ascii_letters + string.digits + "_-") -> str:
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _e(s) -> str:
    return html.escape(str(s), quote=True)


# ------------------------------------------------------------------ the server

class FakeLinkedIn(admin.AdminState):
    """The fixture. `start()` → serves on a free 127.0.0.1 port; `stop()` stops both servers.

    Token attributes (for the tests' "never leaves the machine" checks): `li_at` and `jsessionid` (the last
    session issued, `None` before any sign-in), `login_csrf` (the sign-in form's hidden `loginCsrfParam`),
    `page_token` (a hidden `trackingId`-style input on every signed-in page), and `token_values()` (every token
    value ever issued, with and without the `ajax:` prefix)."""

    def __init__(self, port: int = 0, autologin: bool = False):
        self.autologin = autologin
        self.challenge = False
        self.layout = "classic"            # "fallback": the profile and search pages drop LinkedIn's legacy classes;
        #                                    "today": today's nav, profile top card and people rows (module docstring)
        self.nav_delay_ms = 0              # > 0: the nav is rendered by a script that long after the document loads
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
        # Phase 3
        self.feed_layout = "sdui"          # "urn" | "listitem": the post cards' markup (search, activity, posts)
        self.voyager_calls = 0             # every /voyager/api/ call (the page's /me call and lazy loading)
        self.post_searches: list[str] = [] # the decoded `keywords` of every post search page served
        self._safety: dict[str, dict] = {}  # kind → {"after", "base", "live"}
        self._drop_cookie = False
        self._clicks: list[dict] = []
        self._clipboard: list[dict] = []
        self._lock = threading.Lock()
        self._admin_init()                 # Phase 5: the company-admin pages' state (fake_linkedin_admin.py)
        self._srv = _Server(("127.0.0.1", port), _Handler, self)
        self._other = _Server(("127.0.0.1", 0), _OtherHandler, self)
        self._threads: list[threading.Thread] = []

    # -------------------------------------------------------------- lifecycle
    def start(self) -> FakeLinkedIn:
        for srv in (self._srv, self._other):
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, name="fake-linkedin",
                                 daemon=True)
            t.start()
            self._threads.append(t)
        return self

    def stop(self) -> None:
        self._admin_close()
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

    # -------------------------------------------------------------- Phase 3 controls
    def safety(self, kind: str, after: int | None = None) -> None:
        """Turn on one of LinkedIn's safety pages (see the module docstring). `after` counts voyager calls from
        now: the first `after` calls answer normally. `logout_after` needs it (`safety("logout_after", 2)`)."""
        if kind not in SAFETY_KINDS:
            raise ValueError(f"unknown safety kind {kind!r} (known: {', '.join(SAFETY_KINDS)})")
        if after is not None and (isinstance(after, bool) or not isinstance(after, int) or after < 0):
            raise ValueError("after is a non-negative integer")
        if kind == "logout_after" and after is None:
            raise ValueError("logout_after needs the number of voyager calls that still answer")
        if kind == "rate_limit" and after is None:
            after = 0
        with self._lock:
            self._safety[kind] = {"after": after, "base": self.voyager_calls, "live": after is None}

    def drop_cookie(self) -> None:
        """The next response (other than the controls') deletes the browser's `li_at` cookie; the server keeps the
        session, so the page itself still renders signed in."""
        with self._lock:
            self._drop_cookie = True

    def clicks(self) -> list[dict]:
        """Every click the pages saw, in order: {"kind": "see_more" | "menu_trigger" | "menu_item" | "other",
        "label"?, "tag"?, "text"?}. Reported by the page with `navigator.sendBeacon`, so a test reads it after the
        run (see `wait_quiet`)."""
        with self._lock:
            return [dict(c) for c in self._clicks]

    def clipboard_calls(self) -> list[dict]:
        """Calls of the page's own `Clipboard.prototype.writeText` / `write` ({"method", "text"}), spied before any
        other script on the page. A runner whose clipboard hook works leaves this empty."""
        with self._lock:
            return [dict(c) for c in self._clipboard]

    def wait_quiet(self, s: float = 0.4) -> None:
        """Give the page's last beacons (clicks, clipboard calls) time to arrive."""
        time.sleep(s)

    def reset(self) -> None:
        """Every Phase 3 control off and its records cleared (the feed layout and the sessions are kept), and the
        Phase 5 admin state back to its defaults (pages, seeded scheduled posts, layout, rail, zone, failure knobs,
        commits, discards and drafts)."""
        with self._lock:
            self._safety.clear()
            self._drop_cookie = False
            self._clicks.clear()
            self._clipboard.clear()
            self.challenge = False
        self._admin_reset()

    def _live(self, kind: str) -> bool:
        s = self._safety.get(kind)
        return bool(s and s["live"])

    def _voyager_verdict(self) -> str | None:
        """Count one voyager call → what it answers: "logout", "checkpoint", "rate_limit", "captcha" or None."""
        with self._lock:
            self.voyager_calls += 1
            for s in self._safety.values():
                if not s["live"] and s["after"] is not None and self.voyager_calls - s["base"] > s["after"]:
                    s["live"] = True
            for kind, verdict in (("logout_after", "logout"), ("checkpoint", "checkpoint"),
                                  ("rate_limit", "rate_limit"), ("captcha", "captcha")):
                if self._live(kind):
                    if kind == "logout_after":
                        del self._safety[kind]
                        self.sessions.clear()
                    return verdict
        return None

    def _take_drop_cookie(self) -> bool:
        with self._lock:
            take, self._drop_cookie = self._drop_cookie, False
            return take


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


# The first script of every signed-in page: the page's own clipboard, spied (P3.3 says the runner never calls it).
# The recorder never touches the OS clipboard either; it reports each call to the fixture.
CLIPBOARD_SPY_JS = (
    "<script>(function(){try{var P=window.Clipboard&&window.Clipboard.prototype;if(!P)return;"
    "var rec=function(m,t){try{navigator.sendBeacon('/__control/record/clipboard',"
    "JSON.stringify({method:m,text:String(t==null?'':t)}));}catch(e){}};"
    "P.writeText=function(t){rec('writeText',t);return Promise.resolve();};"
    "P.write=function(){rec('write','');return Promise.resolve();};}catch(e){}})();</script>")

# The chrome's script: `window.__voy(url)` (a same-site voyager call carrying the CSRF header, the way LinkedIn's
# pages call their API; a redirect to a security check or a 401 sends the page there, as LinkedIn's app does), the
# page's own /voyager/api/me call, and a click recorder (by element) for the tests.
CHROME_JS = r"""<script>(function(){
  var t = document.querySelector('meta[name="csrf-token"]').content;
  window.__voy = function (url) {
    return fetch(url, {headers: {'csrf-token': t}, credentials: 'include'}).then(function (r) {
      if (r.redirected && r.url.indexOf('/checkpoint/') >= 0) { location.assign(r.url); return null; }
      if (r.status === 401) { location.assign('/login?session_redirect=' + encodeURIComponent(location.href)); return null; }
      return r.text().then(function (s) {
        var d = null; try { d = JSON.parse(s); } catch (e) {}
        if (d && d.captcha && !document.querySelector('iframe[title="captcha"]')) {
          var f = document.createElement('iframe'); f.title = 'captcha'; f.width = 300; f.height = 100;
          f.src = '/checkpoint/captcha-frame?captcha=1'; document.body.appendChild(f);
        }
        return {status: r.status, data: d};
      });
    }).catch(function () { return null; });
  };
  window.__voy('/voyager/api/me?csrfToken=' + encodeURIComponent(t));
  var describe = function (el) {
    if (!el || !el.closest) return {kind: 'other'};
    if (window.__fxDescribe) { var own = window.__fxDescribe(el); if (own) return own; }
    var m = el.closest('[data-testid="expandable-text-button"], button[aria-label*="see more" i]');
    if (m) return {kind: 'see_more'};
    m = el.closest('button[aria-label^="Open control menu for post by"]');
    if (m) return {kind: 'menu_trigger', label: m.getAttribute('aria-label')};
    m = el.closest('[role="menuitem"]');
    if (m) return {kind: 'menu_item', label: (m.innerText || m.textContent || '').trim()};
    var b = el.closest('a, button, [role="button"]') || el;
    return {kind: 'other', tag: b.tagName.toLowerCase(), text: (b.innerText || b.textContent || '').trim().slice(0, 60)};
  };
  document.addEventListener('click', function (ev) {
    try { navigator.sendBeacon('/__control/record/click', JSON.stringify(describe(ev.target))); } catch (e) {}
  }, true);
})();</script>"""


def _signed_in_doc(site: FakeLinkedIn, jsession: str, title: str, main: str, search_value: str = "",
                   extra: str = "") -> str:
    """The chrome every signed-in page shares: the global nav (the plans' sign-in anchors), the CSRF meta tag,
    a hidden data blob and input carrying session values, and a script calling the voyager API with the token.
    `extra` goes after `main` (a page's own scripts: never inside `main`, so no card's HTML carries them)."""
    blob = _e(json.dumps({"JSESSIONID": jsession, "csrfToken": jsession, "clientPageInstanceId": _token(12)}))
    head = (CLIPBOARD_SPY_JS + f'<meta name="csrf-token" content="{_e(jsession)}">'
            '<meta name="pageKey" content="d_flagship3">')
    if site._live("captcha"):              # a captcha challenge laid over the page
        main = ('<div class="c8pz1"><h2>Please verify you are a human</h2><iframe title="captcha" '
                'src="/checkpoint/captcha-frame?captcha=1" width="300" height="100"></iframe></div>' + main)
    if site.layout == "today":         # today's nav: a data-testid, generated classes, no <header>, no #global-nav
        nav = ('<div class="t9bq2 _p0k3" role="banner"><nav data-testid="primary-nav" aria-label="Primary" '
               'class="r4vx1"><a class="h2kd8" href="/feed/" aria-label="Home">Home</a>'
               '<a class="h2kd8" href="/jobs/">Jobs</a><a class="h2kd8" href="/messaging/">Messaging</a>'
               '<button type="button" class="h2kd8" aria-label="Me">Me</button></nav></div>')
    else:
        nav = _classic_nav(search_value)
    if site.nav_delay_ms > 0:          # the app shell renders the nav late: a <template> is not on the page
        nav = (f'<template id="fx-nav">{nav}</template><script>setTimeout(function(){{'
               "var t=document.getElementById('fx-nav');document.body.prepend(t.content.cloneNode(true));"
               f"}}, {int(site.nav_delay_ms)});</script>")
    tail = (
        f'<code id="bpr-guid-1001" style="display: none">{blob}</code>'
        f'<form id="hidden-tracking" style="display:none"><input type="hidden" name="csrfToken" value="{_e(jsession)}">'
        f'<input type="hidden" name="trackingId" value="{_e(site.page_token)}"></form>'
        + CHROME_JS + extra)
    return _doc(title, nav + main + tail, head)


def _classic_nav(search_value: str) -> str:
    """The older global nav (LinkedIn's legacy `global-nav__*` classes)."""
    return (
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


def _profile_today(site: FakeLinkedIn) -> str:
    """Today's profile page: no h1; the top card is a `componentkey` section (name h2, then headline and current
    company paragraphs, then the location line and the counts), About and Experience are `componentkey` sections."""
    p = PROFILE
    top = ('<section class="k3v9q" componentkey="com.linkedin.sdui.profile.card.ref.Topcard">'
           f'<div class="a8kq1"><div class="b2nw0"><h2 class="o2ty5">{_e(p["name"])}</h2></div>'
           f'<p class="v8sd2">{_e(p["headline"])}</p><p class="v8sd2">{_e(p["current_company"])}</p>'
           f'<div class="c4lz9"><p class="v8sd2">{_e(p["location"])}</p>'
           '<p class="v8sd2"><a href="#contact-info">Contact info</a></p></div>'
           f'<div class="c4lz9"><p class="v8sd2">{_e(p["followers"])} followers</p>'
           f'<p class="v8sd2">{_e(p["connections"])} connections</p></div></div></section>')
    about = ('<section class="k3v9q" componentkey="com.linkedin.sdui.profile.card.ref.About">'
             '<h2 class="o2ty5">About</h2>'
             f'<div class="e2mc8"><span data-testid="expandable-text-box">{_e(p["about"])}</span></div></section>')
    experience = ('<section class="k3v9q" componentkey="com.linkedin.sdui.profile.card.ref.Experience">'
                  '<div id="experience"></div><h2 class="o2ty5">Experience</h2>'
                  f'<ul class="m1yq4">{_experience_items(site)}</ul></section>')
    return f'<main class="q7cx2 _n4fa" role="main">{top}{about}{experience}</main>'


def _plain(site: FakeLinkedIn) -> bool:
    """Experience lines without LinkedIn's legacy classes (the fallback and today's layouts)."""
    return site.layout in ("fallback", "today")


def _profile_main(site: FakeLinkedIn) -> str:
    p = PROFILE
    if site.layout == "today":
        return _profile_today(site)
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
    fallback = _plain(site)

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
    item = "pvs-list__item" if _plain(site) else "artdeco-list__item pvs-list__item--line-separated"
    sub = "" if _plain(site) else ' class="pvs-list__paged-list-item"'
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
    item = "pvs-list__item" if _plain(site) else "artdeco-list__item pvs-list__item--line-separated"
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


def _current(p: dict) -> str:
    """The "Current: …" summary line of a people result, its company in a nested element (so the row's text breaks
    the line, as LinkedIn's does)."""
    if not p.get("current"):
        return ""
    role, company = p["current"]
    return (f'<p class="entity-result__summary t-12 t-black--light">Current: {_e(role)} '
            f'<strong>{_e(company)}</strong></p>')


def _search_main(site: FakeLinkedIn, keywords: str) -> str:
    if SEARCH_HIT not in keywords.lower():
        return ('<main class="scaffold-layout__main" role="main"><div class="search-results-container">'
                '<section class="artdeco-empty-state"><h2 class="artdeco-empty-state__headline">No results found</h2>'
                "<p>Try shortening or rephrasing your search.</p></section></div></main>")
    items = []
    if site.layout == "today":            # today's rows: a figure, then a div of p's and divs, no list classes
        for p in PEOPLE:
            href = f'{site.base_url}/in/{p["handle"]}?miniProfileUrn=urn%3Ali%3Afs_miniProfile%3A{p["urn"]}'
            current = (f'<p class="v8sd2">Current: {_e(p["current"][0])} <strong>{_e(p["current"][1])}</strong></p>'
                       if p.get("current") else "")
            items.append(
                '<div class="y6ob2 _r1qa"><figure class="f3kd0"><img alt="" width="48" height="48" '
                'src="data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw=="></figure>'
                f'<div class="d9wq2"><p class="v8sd2"><a class="h2kd8" href="{_e(href)}">{_e(p["name"])}</a></p>'
                f'<div class="c4lz9"><p class="v8sd2">{_e(p["headline"])}</p></div>'
                f'<div class="c4lz9"><p class="v8sd2">{_e(p["location"])}</p></div>{current}</div>'
                '<button type="button" class="b7lm2">Connect</button></div>')
        return ('<main class="w2jd5" role="main"><div class="k3v9q">'
                f'<h2 class="o2ty5">About {len(PEOPLE)} results</h2>'
                f'<div role="list" class="e2mc8">{"".join(items)}</div></div></main>')
    for p in PEOPLE:
        href = f'{site.base_url}/in/{p["handle"]}?miniProfileUrn=urn%3Ali%3Afs_miniProfile%3A{p["urn"]}'
        if site.layout == "fallback":     # newer markup: obfuscated classes, only the list role and hrefs stay
            items.append(
                '<li class="xq1h3o"><div class="ab12cd">'
                f'<a class="zz9y" href="{_e(href)}"><span dir="ltr"><span aria-hidden="true">{_e(p["name"])}</span>'
                f'<span class="visually-hidden">View {_e(p["name"])}\u2019s profile</span></span></a>'
                f'<div class="t-14 t-black t-normal">{_e(p["headline"])}</div>'
                f'<div class="t-14 t-normal">{_e(p["location"])}</div>{_current(p)}</div></li>')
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
                f'{_current(p)}</div></div></div></div></li>')
    list_class = "" if site.layout == "fallback" else ' class="reusable-search__entity-result-list list-style-none"'
    return ('<main class="scaffold-layout__main" role="main"><div class="search-results-container">'
            f'<h2 class="pb2 t-black--light t-14">About {len(PEOPLE)} results</h2>'
            f'<div><ul role="list"{list_class}>{"".join(items)}</ul></div></div></main>')


# ------------------------------------------------------------------ Phase 3: post cards and feed pages

def _tail_html(base: str, post: dict) -> str:
    """The hidden part of a post's text, its hashtags as LinkedIn's hashtag links."""
    out = _e(post["tail"])
    for tag in post["hashtags"]:
        out = out.replace(_e("#" + tag), f'<a href="{_e(base)}/feed/hashtag/?keywords={_e(tag.lower())}">'
                                         f'#{_e(tag)}</a>', 1)
    return out


def _author_href(base: str, post: dict) -> str:
    return f'{base}/{"company" if post["kind"] == "company" else "in"}/{post["handle"]}/'


def _counts(post: dict) -> str:
    return ('<div class="s0cn4"><span class="r4ct2">'
            f'{post["reactions"]} reactions</span> <button type="button" class="b7lm2">{post["comments"]} comments'
            f'</button> <span class="r4ct2">{post["reposts"]} reposts</span></div>')


def _card_sdui(base: str, post: dict, feed: str) -> str:
    """Today's SDUI result card (sales0 `_sdui_card.html`): no URN, no post link anywhere in it."""
    href = _author_href(base, post)
    header = ""
    if post["reacted_by"]:                 # "Bill Gates likes this": outside the actor block, as LinkedIn has it
        who = PROFILE["name"]
        verb = post["reacted_by"].removeprefix(who)
        header = (f'<div data-view-name="feed-header-text" class="h3dr1"><a class="a1lp4" '
                  f'href="{_e(base)}/in/{GATES}/">{_e(who)}</a>{_e(verb)}</div>')
    return (
        f'<div role="listitem" componentkey="expanded{post["key"]}FeedType_{feed}" class="y6ob2">'
        f'<div componentkey="{post["key"]}" class="k3v9q _s7dq"><div data-view-name="feed-full-update" class="z5wr2">'
        '<h2 class="h2fp4"><span class="_vh3k">Feed post</span></h2>' + header +
        f'<div data-view-name="feed-actor" class="a7ct1"><a class="a1lp4 _g8wz" '
        f'href="{_e(href)}?miniProfileUrn=urn%3Ali%3Afsd_profile%3AACoAAx{post["index"]:02d}" '
        f'aria-label="View {_e(post["name"])}\u2019s profile"><img class="i9av2" alt="" src="data:,"></a></div>'
        f'<div data-view-name="feed-actor" class="a7ct2"><a class="a1lp4 d9zh3" href="{_e(href)}">'
        f'<span aria-hidden="true">{_e(post["name"])}</span></a><span class="_s4tv">\u2022 3rd+</span>'
        f'<p class="e2mc8">{_e(post["headline"])}</p><p class="e2mc8"><span class="r2tm6">{_e(post["age"])} \u2022 '
        '</span></p><button type="button" class="b7lm2 _f4lw">Follow</button></div>'
        '<div data-view-name="feed-control-menu" class="c4mn8"><button type="button" class="b7lm2 _t2rg" '
        f'aria-label="Open control menu for post by {_e(post["name"])}" aria-expanded="false">\u2026</button></div>'
        '<div data-view-name="feed-commentary" class="ch2vt"><span data-testid="expandable-text-box" class="t5wq1">'
        f'{_e(post["head"])}<span class="r8ne4" hidden>{_tail_html(base, post)}</span></span>'
        '<button type="button" class="b7lm2 _c3ps" data-testid="expandable-text-button">\u2026more</button></div>'
        + _counts(post) +
        '<div class="s3bx7"><button type="button" class="b7lm2" aria-label="React Like">Like</button>'
        '<button type="button" class="b7lm2">Comment</button><button type="button" class="b7lm2">Repost</button>'
        '<button type="button" class="b7lm2">Send</button></div></div></div></div>')


def _card_urn(base: str, post: dict) -> str:
    """The legacy card: a `data-urn` holder, LinkedIn's `update-components-*` classes and a post link."""
    href = _author_href(base, post)
    header = (f'<div class="update-components-header"><span>{_e(post["reacted_by"])}</span></div>'
              if post["reacted_by"] else "")
    return (
        f'<li class="y6ob2"><div class="feed-shared-update-v2 k3v9q" data-urn="{post["urn"]}" role="article">'
        + header +
        f'<div class="update-components-actor"><a class="update-components-actor__meta-link" href="{_e(href)}">'
        f'<span class="update-components-actor__title"><span aria-hidden="true">{_e(post["name"])}</span></span>'
        f'<span class="update-components-actor__description"><span aria-hidden="true">{_e(post["headline"])}'
        '</span></span><span class="update-components-actor__sub-description"><span aria-hidden="true">'
        f'{_e(post["age"])} \u2022 </span></span></a></div>'
        '<div class="feed-shared-control-menu"><button type="button" class="b7lm2" '
        f'aria-label="Open control menu for post by {_e(post["name"])}">\u2026</button></div>'
        '<div class="feed-shared-update-v2__description"><div class="update-components-text t5wq1" dir="ltr">'
        f'<span>{_e(post["head"])}<span hidden>{_tail_html(base, post)}</span></span></div>'
        '<button type="button" class="feed-shared-inline-show-more-text__see-more-less-toggle b7lm2" '
        'aria-label="\u2026see more, visually reveals content which is already detected by screen readers">'
        '\u2026see more</button></div>' + _counts(post) +
        f'<a class="f6yu1" href="{_e(base)}/feed/update/{post["urn"]}/">View post</a></div></li>')


def _card_listitem(base: str, post: dict) -> str:
    """The variant without any `data-view-name` (sales0 `_bulk_cards.html`, listitem)."""
    href = _author_href(base, post)
    header = f'<div class="h3dr1"><span>{_e(post["reacted_by"])}</span></div>' if post["reacted_by"] else ""
    return (
        f'<div role="listitem" componentkey="update-card-focus{post["key"]}" class="y6ob2"><div class="k3v9q">'
        f'<div componentkey="{post["key"]}"><h2 class="h2fp4"><span class="_vh3k">Feed post</span></h2>' + header +
        f'<div><a class="a1lp4" href="{_e(href)}?miniProfileUrn=x" tabindex="0"><img class="i9av2" '
        f'alt="View {_e(post["name"])}\u2019s profile" src="data:,"></a></div>'
        f'<div class="a7ct2"><a class="a1lp4 d9zh3" href="{_e(href)}"><div aria-label="{_e(post["name"])} 3rd+" '
        f'class="n5me1">{_e(post["name"])}</div></a><p class="e2mc8"><span>{_e(post["headline"])}</span></p>'
        f'<p class="e2mc8"><span>{_e(post["age"])} \u2022</span></p><button type="button" class="b7lm2" '
        f'aria-label="Follow {_e(post["name"])}"><span>Follow</span></button></div>'
        f'<button type="button" class="b7lm2 _t2rg" aria-label="Open control menu for post by {_e(post["name"])}" '
        'aria-haspopup="menu"><span>\u2026</span></button></div>'
        f'<p><span tabindex="-1" data-testid="expandable-text-box" class="t5wq1">{_e(post["head"])}'
        f'<span class="r8ne4" hidden>{_tail_html(base, post)}</span><button type="button" class="b7lm2 _c3ps" '
        'data-testid="expandable-text-button"><span>\u2026</span><span>more</span></button></span></p>'
        + _counts(post) + '</div></div>')


def _cards(site: FakeLinkedIn, posts: list[dict], feed: str = "FLAGSHIP_SEARCH") -> str:
    base = site.base_url
    if site.feed_layout == "urn":
        return "".join(_card_urn(base, p) for p in posts)
    if site.feed_layout == "listitem":
        return "".join(_card_listitem(base, p) for p in posts)
    return "".join(_card_sdui(base, p, feed) for p in posts)


def _copy_links(site: FakeLinkedIn, posts: list[dict]) -> dict[str, str]:
    """What "Copy link to post" copies, by the card's key (its component key, or its URN in the legacy layout):
    a same-site post link for even cards, a short link for odd ones."""
    key = "urn" if site.feed_layout == "urn" else "key"
    return {p[key]: (f'{site.base_url}/feed/update/{p["urn"]}/' if p["index"] % 2 == 0 else p["short"])
            for p in posts}


def _column(site: FakeLinkedIn, cards: str) -> str:
    if site.feed_layout == "urn":
        return f'<ul role="list" class="u5rt7 _b2xe scaffold-finite-scroll__content">{cards}</ul>'
    return f'<div data-testid="lazy-column" class="u5rt7 _b2xe">{cards}</div>'


def _feed_script(site: FakeLinkedIn, posts: list[dict], more: str | None, loaded: int) -> str:
    """The page's own behaviour: "…more" reveals the text; the "…" trigger opens a `[role="menu"]` portal whose
    "Copy link to post" writes the card's link with `navigator.clipboard.writeText`; Escape or a click elsewhere
    closes it; with `more`, a wheel gesture (one load at a time, wheel events less than 250 ms apart are one
    gesture) loads the next cards through `__voy(more + "&start=N")`. The links live here, never in a card."""
    cfg = {"copy": _copy_links(site, posts), "more": more, "loaded": loaded,
           "column": 'main ul[role="list"]' if site.feed_layout == "urn" else 'main [data-testid="lazy-column"]',
           "keyed": "urn" if site.feed_layout == "urn" else "key"}
    return "<script>(function(){var CFG = " + json.dumps(cfg).replace("</", "<\\/") + ";" + r"""
  var COPY = CFG.copy, portal = null, loading = false, done = !CFG.more, lastWheel = 0;
  var closeMenu = function () { if (portal) { portal.remove(); portal = null; } };
  var toast = function (msg) {
    var box = document.createElement('div'); box.className = 'tq4s5'; box.setAttribute('role', 'status');
    box.textContent = msg; document.body.appendChild(box); setTimeout(function () { box.remove(); }, 3000);
  };
  var copy = function (url) {
    try { var p = navigator.clipboard && navigator.clipboard.writeText(url); if (p && p.catch) p.catch(function () {}); }
    catch (e) {}
    toast('Link copied to clipboard.');
  };
  var keyOf = function (trigger) {
    if (CFG.keyed === 'urn') { var h = trigger.closest('[data-urn]'); return h ? h.getAttribute('data-urn') : null; }
    var k = trigger.closest('[componentkey]:not([role="listitem"])'); return k ? k.getAttribute('componentkey') : null;
  };
  var openMenu = function (trigger) {
    var r = trigger.getBoundingClientRect();
    portal = document.createElement('div');
    portal.setAttribute('role', 'menu'); portal.className = 'm6pq3';
    portal.style.cssText = 'position:fixed;top:' + Math.round(r.bottom + 4) + 'px;left:' + Math.max(8, Math.round(r.right - 220)) + 'px';
    portal.__key = keyOf(trigger); portal.__trigger = trigger;
    ['Save', 'Copy link to post', 'Not interested'].forEach(function (label) {
      var item = document.createElement('div'); item.setAttribute('role', 'menuitem'); item.tabIndex = -1;
      item.className = 'm2it5';
      item.innerHTML = '<svg width="16" height="16" aria-hidden="true"></svg><span></span>';
      item.querySelector('span').textContent = label; portal.appendChild(item);
    });
    document.body.appendChild(portal);
    trigger.setAttribute('aria-expanded', 'true');
  };
  document.addEventListener('click', function (ev) {
    var t = ev.target;
    var more = t.closest('[data-testid="expandable-text-button"], button[aria-label*="see more" i]');
    if (more) {
      var box = more.closest('[data-testid="expandable-text-box"]')
        || more.parentElement.querySelector('[data-testid="expandable-text-box"], [dir="ltr"]');
      if (box) box.querySelectorAll('[hidden]').forEach(function (n) { n.hidden = false; });
      more.remove(); return;
    }
    var item = t.closest('[role="menuitem"]');
    if (item && portal && portal.contains(item)) {
      var label = (item.innerText || item.textContent || '').trim().toLowerCase();
      if (label === 'copy link to post' && COPY[portal.__key]) copy(COPY[portal.__key]);
      closeMenu(); return;
    }
    var trig = t.closest('button[aria-label^="Open control menu for post by"]');
    if (trig) { var same = portal && portal.__trigger === trig; closeMenu(); if (!same) openMenu(trig); return; }
    closeMenu();
  });
  document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') closeMenu(); });
  var col = document.querySelector(CFG.column);
  var load = function () {
    loading = true;
    window.__voy(CFG.more + '&start=' + CFG.loaded).then(function (res) {
      if (res && res.status === 200 && res.data) {
        if (res.data.html) {
          col.insertAdjacentHTML('beforeend', res.data.html);
          CFG.loaded += res.data.count;
          for (var k in res.data.copy) COPY[k] = res.data.copy[k];
        } else { done = true; }
      }
      loading = false;
    });
  };
  document.addEventListener('wheel', function () {
    var now = Date.now(), gap = now - lastWheel; lastWheel = now;
    if (gap < 250 || loading || done || !col) return;
    load();
  }, {passive: true});
})();</script>"""


def _posts_for(keywords: str) -> list[dict]:
    return SEARCH_POSTS if POST_HIT in " ".join(keywords.lower().split()) else []


def _post_search_main(site: FakeLinkedIn, keywords: str) -> tuple[str, str]:
    """The content search page → (main, its script)."""
    posts = _posts_for(keywords)
    if not posts:
        return ('<main class="w2jd5" role="main"><h1 class="_vh3k">Search results</h1><div class="k3v9q _n4ow">'
                '<h2 class="o2ty5">No results found</h2><p class="e2mc8">Try shortening or rephrasing your search.</p>'
                "</div></main>", "")
    first = posts[:PAGE_SIZE]
    more = "/voyager/api/search/posts?keywords=" + quote(keywords, safe="") + "&count=" + str(PAGE_SIZE)
    main = ('<main class="w2jd5" role="main"><h1 class="_vh3k">Search results</h1>'
            '<div data-sdui-screen="com.linkedin.sdui.flagshipnav.search.SearchResultsContent" class="w8sc2">'
            f'{_column(site, _cards(site, first))}</div></main>')
    return main, _feed_script(site, first, more, len(first))


def _activity_main(site: FakeLinkedIn, title: str, posts: list[dict], feed: str) -> tuple[str, str]:
    """A person's recent activity or a company's posts: the same cards, all of them at load."""
    main = (f'<main class="w2jd5" role="main"><section class="k3v9q"><h2 class="o2ty5">{_e(title)}</h2>'
            '<div class="e2mc8"><button type="button" class="b7lm2" aria-pressed="true">Posts</button>'
            '<button type="button" class="b7lm2">Comments</button><button type="button" class="b7lm2">Reactions'
            f'</button></div></section>{_column(site, _cards(site, posts, feed))}</main>')
    return main, _feed_script(site, posts, None, len(posts))


def _company_home_main() -> tuple[str, str]:
    """The company home page: the top card and about text at load, the recent posts after the first scroll."""
    c, h = COMPANY, COMPANY_HOME
    lazy = (f'<section class="k3v9q" aria-label="Recent posts"><h2 class="o2ty5">{_e(h["lazy_heading"])}</h2>'
            + "".join(f'<div role="listitem" class="y6ob2"><p class="v8sd2">{_e(t)}</p></div>' for t in h["lazy_posts"])
            + "</section>")
    main = ('<main class="q7cx2 _n4fa" role="main">'
            f'<section class="k3v9q" componentkey="com.linkedin.sdui.company.Topcard"><h2 class="o2ty5">{_e(c["name"])}'
            f'</h2><p class="v8sd2">{_e(c["tagline"])}</p><p class="v8sd2">{_e(h["about"])}</p></section>'
            f'<section class="k3v9q" aria-label="About"><h2 class="o2ty5">Overview</h2>'
            f'<p class="v8sd2">{_e(c["overview"])}</p>'
            f'<p class="v8sd2">Industry: {_e(c["industry"])}</p></section><div id="fx-lazy-posts"></div></main>')
    script = ("<script>(function(){var html = " + json.dumps(lazy).replace("</", "<\\/") + r""";
  var shown = false;
  // rendered on the first scroll gesture (at once: the tests run the plan's pace at 1% of its length)
  var show = function () { if (shown) return; shown = true;
    document.getElementById('fx-lazy-posts').innerHTML = html; };
  document.addEventListener('wheel', show, {passive: true});
  window.addEventListener('scroll', show, {passive: true});
})();</script>""")
    return main, script


def _blocked_main() -> str:
    return ('<main class="app__content" role="main"><section class="k3v9q"><h2 class="o2ty5">You can\u2019t access '
            "this page</h2><p>Request denied.</p></section></main>")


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
        if not self.path.startswith("/__control/") and self.site._take_drop_cookie():
            self.send_header("Set-Cookie", "li_at=; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT")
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

    # -------------------------------------------------------------- Phase 3
    def _voyager_posts(self, query: dict) -> None:
        """The next page of post results, as the page script appends it: {"html", "count", "copy"}."""
        site = self.site
        time.sleep(LOAD_LATENCY_S)
        posts = _posts_for((query.get("keywords") or [""])[0])
        try:
            start = max(0, int((query.get("start") or ["0"])[0]))
        except ValueError:
            start = 0
        page = posts[start:start + PAGE_SIZE]
        body = {"html": _cards(site, page), "count": len(page), "copy": _copy_links(site, page)} if page else \
            {"html": "", "count": 0, "copy": {}}
        return self._send(200, json.dumps(body), "application/json")

    def _control_read(self, path: str) -> None:
        site = self.site
        if path == "/__control/clicks":
            return self._send(200, json.dumps(site.clicks()), "application/json")
        if path == "/__control/clipboard_calls":
            return self._send(200, json.dumps(site.clipboard_calls()), "application/json")
        if path == "/__control/state":
            with site._lock:
                state = {"voyager_calls": site.voyager_calls, "feed_layout": site.feed_layout,
                         "safety": {k: dict(v) for k, v in site._safety.items()}}
            return self._send(200, json.dumps(state), "application/json")
        return self._send(404, "", "text/plain")

    def _control_post(self, path: str, body: str) -> None:
        site = self.site
        ok = '{"ok": true}'
        if path in ("/__control/record/click", "/__control/record/clipboard"):
            try:
                rec = json.loads(body)
            except ValueError:
                rec = None
            if isinstance(rec, dict):
                rec = {k: v for k, v in rec.items() if isinstance(k, str) and isinstance(v, (str, int))}
                with site._lock:
                    (site._clicks if path.endswith("click") else site._clipboard).append(rec)
            return self._send(204, "")
        if path == "/__control/safety":
            try:
                spec = json.loads(body or "{}")
                site.safety(str(spec.get("kind")), spec.get("after"))
            except (ValueError, AttributeError) as e:
                return self._send(400, json.dumps({"error": str(e)}), "application/json")
            return self._send(200, ok, "application/json")
        if path == "/__control/drop_cookie":
            site.drop_cookie()
            return self._send(200, ok, "application/json")
        if path == "/__control/reset":
            site.reset()
            return self._send(200, ok, "application/json")
        if path == "/__control/layout":
            layout = body.strip()
            if layout not in FEED_LAYOUTS:
                return self._send(400, json.dumps({"error": f"layout is one of {', '.join(FEED_LAYOUTS)}"}),
                                  "application/json")
            site.feed_layout = layout
            return self._send(200, ok, "application/json")
        if path in ("/__control/clicks", "/__control/clipboard_calls", "/__control/state"):
            return self._control_read(path)
        return self._send(404, "", "text/plain")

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
        if path.startswith("/__assets/"):        # Phase 5 image tests: no session needed (downloaded without cookies)
            return admin.serve_asset(self, path)
        if path.startswith("/__control/"):
            if admin.control_get(self, path, query):
                return None
            return self._control_read(path)
        jsession = self._session()
        if path in ("/login", "/uas/login"):
            if jsession:
                return self._redirect("/feed/")
            # autologin only for the agent's own sign-in page, never for a page the site sent the browser to
            auto = site.autologin and path == "/login" and "session_redirect" not in query
            return self._send(200, _sign_in_page(site, (query.get("session_redirect") or ["/feed/"])[0], auto=auto))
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
        challenge = ("/checkpoint/challenge/AgG1Hc?ut=" + _token(12) + "&csrfToken="   # carries the CSRF value,
                     + quote(jsession, safe=""))                                    # as LinkedIn's can
        if path.startswith("/voyager/api/"):
            verdict = site._voyager_verdict()
            if verdict == "logout":      # the session ended: the cookie goes, the page goes to the sign-in page
                return self._send(401, '{"status": 401}', "application/json",
                                  [("Set-Cookie", "li_at=; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT")])
            if verdict == "checkpoint":
                return self._redirect(challenge)
            if verdict == "rate_limit":
                return self._send(429, '{"status": 429, "message": "Too many requests"}', "application/json")
            if verdict == "captcha":
                return self._send(200, '{"captcha": true}', "application/json")
        elif site.challenge or site._live("checkpoint"):
            return self._redirect(challenge)
        if path == "/voyager/api/search/posts":
            return self._voyager_posts(query)
        if path == "/voyager/api/me":
            site.voyager.append({"csrf_header": self.headers.get("csrf-token"),
                                 "csrf_query": (query.get("csrfToken") or [None])[0]})
            ok = self.headers.get("csrf-token") == jsession
            body = {"plainId": 1234567, "miniProfile": {"firstName": "Asha", "lastName": "Test"},
                    "csrfToken": jsession} if ok else {"status": 403}
            return self._send(200 if ok else 403, json.dumps(body), "application/json")
        if not path.startswith("/voyager/api/"):
            if site._live("doc_999"):
                return self._send(999, "<html><body>Request denied</body></html>")
            if site._live("doc_403"):
                return self._send(403, _signed_in_doc(site, jsession, "LinkedIn", _blocked_main()))
            if admin.handle_get(self, path, query, jsession, _signed_in_doc):   # Phase 5: admin and member views
                return None
        if path == "/search/results/content/":
            keywords = (query.get("keywords") or [""])[0]
            site.post_searches.append(keywords)
            main, script = _post_search_main(site, keywords)
            return self._send(200, _signed_in_doc(site, jsession, f"{keywords} | Search | LinkedIn", main,
                                                  search_value=keywords, extra=script))
        if path == "/feed/":
            return self._send(200, _signed_in_doc(site, jsession, "Feed | LinkedIn",
                                                  '<main class="scaffold-layout__main" role="main">'
                                                  "<h2>Start a post</h2><p>Your feed</p></main>",
                                                  extra=admin.feed_extra(site)))
        if path == "/in/redirect-away/":
            return self._redirect(site.other_url + "/landing")
        if path.startswith("/in/") and path.rstrip("/").endswith("/recent-activity/all"):
            handle = path[len("/in/"):].split("/")[0]
            if unquote(handle) in (PROFILE["handle"], *PROFILE_ALIASES):
                main, script = _activity_main(site, f'{PROFILE["name"]}\u2019s activity', ACTIVITY_POSTS,
                                              "PROFILE_ACTIVITY")
                return self._send(200, _signed_in_doc(site, jsession, f'Activity | {PROFILE["name"]} | LinkedIn',
                                                      main, extra=script))
            return self._send(404, _signed_in_doc(site, jsession, "Page not found | LinkedIn", _not_found_main()))
        if path.startswith("/in/"):
            handle = path[len("/in/"):].strip("/")
            if unquote(handle) in (PROFILE["handle"], *PROFILE_ALIASES):
                return self._send(200, _signed_in_doc(site, jsession, f'{PROFILE["name"]} | LinkedIn',
                                                      _profile_main(site)))
            return self._send(404, _signed_in_doc(site, jsession, "Page not found | LinkedIn", _not_found_main()))
        if path.startswith("/company/"):
            rest = path[len("/company/"):].strip("/").split("/")
            if rest and unquote(rest[0]) in (COMPANY["slug"], *COMPANY_ALIASES):
                if rest[1:] == []:
                    main, script = _company_home_main()
                    return self._send(200, _signed_in_doc(site, jsession, f'{COMPANY["name"]} | LinkedIn', main,
                                                          extra=script))
                if rest[1:] == ["posts"]:
                    main, script = _activity_main(site, f'{COMPANY["name"]} posts', COMPANY_POSTS, "COMPANY_POSTS")
                    return self._send(200, _signed_in_doc(site, jsession, f'{COMPANY["name"]}: Posts | LinkedIn',
                                                          main, extra=script))
                if rest[1:] != ["about"]:
                    return self._redirect(f"/company/{rest[0]}/about/")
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
        if path.startswith("/__control/"):
            if admin.control_post(self, path, body):
                return None
            return self._control_post(path, body)
        if admin.handle_write(self, "POST", path, body, self._session()):    # Phase 5: schedule (and publish)
            return None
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

    def do_DELETE(self):  # noqa: N802
        site = self.site
        site.hits.append("DELETE " + self.path)
        path = urlsplit(self.path).path
        body = self._body()
        if admin.handle_write(self, "DELETE", path, body, self._session()):  # Phase 5: delete a scheduled post
            return None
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
    ap.add_argument("--tz", help="the IANA zone the admin pages show times in (default: the machine's)")
    ap.add_argument("--admin-layout", choices=admin.LAYOUTS, default="a", help="the admin pages' markup")
    args = ap.parse_args(argv)
    site = FakeLinkedIn(args.port, autologin=args.autologin)
    site.configure({"admin_layout": args.admin_layout, **({"tz": args.tz} if args.tz else {})})
    site.start()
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
