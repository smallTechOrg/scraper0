"""The fake LinkedIn company-admin site (spec/local-runner.md P5.14; roadmap Phase 5, slice F).

Written from scratch for the tests, never downloaded, never talks to LinkedIn. `tests/fake_linkedin.py` mixes
`AdminState` into `FakeLinkedIn` and sends these routes here; the pages are built in LinkedIn's style: generated-looking
class names, no `h1`, anchors on `data-testid`, `componentkey` / `data-urn`, ARIA roles and labels, visible text and
hrefs. Every admin page is a signed-in page of the fixture (the CSRF meta tag, the hidden token blob and inputs), and
the composer and the delete confirm each carry a hidden `csrfToken` input, so evidence redaction is exercised.

State and knobs (`FakeLinkedIn` attributes; also `POST /__control/pages` with JSON holding any of `pages`,
`scheduled`, `admin_layout`, `admin_rail`, `tz`, `hang_s`, `row_key`, `urn_on_row`):
- `pages`: `{page_id: {"slug", "name", "role": "super_admin" | "content_admin" | "analyst" | None}}`, default
  `DEFAULT_PAGES` (90001 SmallTech Test, content admin; 90002 OtherCorp, no role; 90003 ViewOnly, analyst).
- `scheduled`: `{page_id: [post, ...]}`; seeded by `reset()` (90001: an image, a video, a link card, a document, a
  post without a "Created by" line, a long text behind "…see more"). Use `add_scheduled(...)` to add one and
  `scheduled["90001"] = []` for an empty page.
- `admin_layout`: `"a"` (the first alternatives of P5.11) or `"b"` (only later alternatives); the outputs read from
  either are the same. `admin_rail`: True (pages in the feed's aside) or False (only in the Me menu). `tz`: an IANA
  zone name the pages show and read times in (default the machine's). `hang_s` (60): how long `hang` holds a request.
- `row_key` (None): a layout key (`"expandable-text-box"`) every scheduled row's holder shows in place of its post URN
  (a post dict's own `row_key` does the same for one row): a row that shows no post id.
- `urn_on_row` (False): the row's own opening tag (the `li`) carries the post URN (`data-urn`, layout b
  `componentkey`) and the inner holder carries none; by default only a nested holder does. A row whose post links to
  a LinkedIn post (`/feed/update/…` in its text) shows that link in its link card: with the URN nested only, the row
  shows two post URNs (no id); with `urn_on_row`, the row's own wins.
- `fail(stage, kind)` (also `POST /__control/fail` `{"stage", "kind"}`, `{"off": true}` clears): stage
  `"before_commit"`: `no_schedule_button`, `time_rejected`, `identity_personal`, `restored_draft` (the editor opens
  holding a restored draft that names the page); stage `"after_commit"`:
  `server_500`, `hang`, `hidden`, `rate_limit`. Knobs stay on until `clear_fail()` / `reset()`; before-commit knobs
  apply to pages loaded after they are set. For a delete, `hidden` answers 200 and removes the post but the list
  keeps showing it, and `hang` removes it while the list keeps it until the request is answered.
- `safety("captcha_on_composer")`: the captcha iframe appears inside the composer when it opens.

Routes: `/feed/` (the aside "Pages you manage" and the Me menu); `/company/<slug|id>/admin/…` (302 to
`/company/<id>/admin/dashboard/` for an admin or an analyst, 302 to `/company/<slug>/` for no role or an unknown page);
`/company/<id>/admin/dashboard/` (the admin view; the composer and the scheduler are on it);
`/company/<id>/admin/page-posts/scheduled/` (the list, or "No scheduled posts"); `/company/<slug>/` (the member view);
`POST /voyager/api/scheduled-posts` (schedule), `DELETE /voyager/api/scheduled-posts/<urn>` (delete), `POST
/voyager/api/posts` (publish now: never used by a plan, recorded so a test catches it); `/__assets/test.png`,
`/__assets/not-image.txt`, `/__assets/fake.png`, `/__assets/big.png` (served without a session).

Inspection: `scheduled_posts(page_id)`, `commits()`, `discards()`, `drafts()`, `published()`; `clicks()` (in
fake_linkedin.py) gains `commit_schedule`, `commit_delete`, `commit_publish`, `open_composer`, `discard`,
`save_draft`, `mention_picked`, `see_more`, `row_menu`. Reads over HTTP: `GET /__control/scheduled?page_id=…`,
`/__control/commits`, `/__control/discards`, `/__control/drafts`, `/__control/admin`. Page-side records arrive by
`navigator.sendBeacon`: read them after `wait_quiet()`.
"""
from __future__ import annotations

import copy
import html
import itertools
import json
import os
import re
import struct
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# ------------------------------------------------------------------ content

ROLES = ("super_admin", "content_admin", "analyst")
POSTING_ROLES = ("super_admin", "content_admin")
DEFAULT_PAGES = {
    "90001": {"slug": "smalltech-test", "name": "SmallTech Test", "role": "content_admin"},
    "90002": {"slug": "othercorp", "name": "OtherCorp", "role": None},
    "90003": {"slug": "viewonly", "name": "ViewOnly", "role": "analyst"},
}
PERSON = "Asha Test"                      # the signed-in member (the fixture's /voyager/api/me)
MENTION = "Mention Person"                # what the @-typeahead inserts when Enter picks it
LAYOUTS = ("a", "b")
FAIL_KINDS = {"before_commit": ("no_schedule_button", "time_rejected", "identity_personal", "restored_draft"),
              "after_commit": ("server_500", "hang", "hidden", "rate_limit")}
MIN_AHEAD_S = 3600                        # LinkedIn's scheduler: at least 1 hour ...
MAX_AHEAD_S = 90 * 86400                  # ... and up to 3 months ahead
SLACK_S = 120                             # the server's slack on those bounds (the page checked them at render)
HANG_S = 60.0
LONG_HEAD = 210                           # characters of a long post shown before "…see more"
ERR_SOON = "Choose a time at least 1 hour in the future."
ERR_LATE = "You can schedule posts up to 3 months in advance."
ERR_DATE = "Enter a valid date (mm/dd/yyyy)."
ERR_TIME = "Enter a valid time, in 15-minute steps."
LINK_RE = re.compile(r"https?://[^\s]+")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
GIF = "data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw=="

LONG_TEXT = (
    "Three things we learned shipping SmallTech's first release with a team of six, and what we would do "
    "differently next time.\n"
    "1. Write the contract first. Every argument we had in week two was about a field name that nobody had "
    "written down.\n"
    "2. Test against a copy of the real thing. Our fixture caught most of the bugs before a customer ever saw them, "
    "and the ones it missed taught us what to add to it.\n"
    "3. Keep the release small. The smallest useful version went out on time; the extras followed one by one.\n"
    "Thanks to everyone who tried the preview and sent notes. More soon.")

# (days ahead, hour, minute, text, author, media, shown style)
SEED_POSTS = {
    "90001": [
        (2, 9, 0, "Launch week starts Monday! Here is a first look at the new SmallTech dashboard.\n"
                  "Sign up for the preview below.", PERSON, "image", "full"),
        (3, 11, 30, "Watch: how our team ships a release in one afternoon.", "Ravi Kumar", "video", "short"),
        (4, 14, 15, "Our Q1 roadmap is out. What we are building next, and why.", PERSON, "link", "full"),
        (5, 16, 45, "Download the SmallTech product brochure: four pages on what we do.", "Ravi Kumar", "document",
         "full"),
        (6, 10, 0, "Happy Friday from the SmallTech team!", None, "none", "full"),
        (8, 9, 15, LONG_TEXT, PERSON, "none", "full"),
    ],
    "90002": [(3, 10, 0, "OtherCorp quarterly update.", "Someone Else", "none", "full")],
    "90003": [(4, 12, 0, "ViewOnly news.", "Someone Else", "none", "full")],
}
LINK_CARD = "https://smalltech.example/blog/q1-roadmap"


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def _js(obj) -> str:
    return json.dumps(obj).replace("</", "<\\/")


def machine_zone_name() -> str:
    """The machine's IANA zone (what a runner's Chrome shows LinkedIn in), else "UTC"."""
    cand = (os.environ.get("TZ") or "").lstrip(":")
    if not cand:
        try:
            link = os.path.realpath("/etc/localtime")
            i = link.find("zoneinfo/")
            cand = link[i + len("zoneinfo/"):] if i >= 0 else ""
        except OSError:
            cand = ""
    try:
        ZoneInfo(cand)
        return cand
    except (ZoneInfoNotFoundError, ValueError):
        return "UTC"


def shown_time(at: datetime, zone, style: str = "full") -> str:
    """How the pages show a time: "Mon, Dec 28, 2026 at 10:00 AM" (full) or "Dec 28 at 10:00 AM" (short); English
    names whatever the machine's locale."""
    t = at.astimezone(zone)
    hm = f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"
    if style == "short":
        return f"{MONTHS[t.month - 1]} {t.day} at {hm}"
    return f"{DAYS[t.weekday()]}, {MONTHS[t.month - 1]} {t.day}, {t.year} at {hm}"


def _wall(at: datetime, zone) -> int:
    """A local wall-clock time as YYYYMMDDHHMM (what the scheduler page compares)."""
    return int(at.astimezone(zone).strftime("%Y%m%d%H%M"))


def _iso_z(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_local(date: str, time_: str, zone) -> datetime | None:
    """The scheduler's fields (`MM/DD/YYYY`, `h:mm AM`) → an aware instant, or None when malformed."""
    md = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", (date or "").strip())
    mt = re.fullmatch(r"(\d{1,2}):(\d{2}) ?([AaPp][Mm])", (time_ or "").strip())
    if not md or not mt:
        return None
    h, mi = int(mt.group(1)), int(mt.group(2))
    if not 1 <= h <= 12 or mi > 59:
        return None
    h = h % 12 + (12 if mt.group(3).lower() == "pm" else 0)
    try:
        return datetime(int(md.group(3)), int(md.group(1)), int(md.group(2)), h, mi, tzinfo=zone)
    except ValueError:
        return None


# ------------------------------------------------------------------ assets (the image tests)

def _png_chunk(kind: bytes, data: bytes) -> bytes:
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def _png(w: int, h: int, rgb=(10, 102, 194)) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(raw)) + _png_chunk(b"IEND", b""))


TEST_PNG = _png(16, 16)
BIG_PNG_SIZE = 6 * 1024 * 1024
_big_png: bytes | None = None


def big_png() -> bytes:
    """A 6 MB file with PNG magic bytes and chunk structure (too big for the runner's 5 MB limit)."""
    global _big_png
    if _big_png is None:
        head = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 4000, 4000, 8, 2, 0, 0, 0))
        n = BIG_PNG_SIZE - len(head) - 12 - 12
        _big_png = head + _png_chunk(b"IDAT", b"\x00" * n) + _png_chunk(b"IEND", b"")
    return _big_png


ASSETS = {
    "/__assets/test.png": ("image/png", lambda: TEST_PNG),
    "/__assets/not-image.txt": ("text/plain; charset=utf-8", lambda: b"this is not an image\n"),
    "/__assets/fake.png": ("image/png", lambda: b"<!DOCTYPE html><html><body><p>not an image</p></body></html>\n"),
    "/__assets/big.png": ("image/png", big_png),
}


# ------------------------------------------------------------------ the state (mixed into FakeLinkedIn)

class AdminState:
    """The company-admin half of `FakeLinkedIn`. Needs `self._lock` and `self.base_url` from the host class."""

    _lock: threading.Lock

    def _admin_init(self) -> None:
        self._urns = itertools.count(1)
        self._admin_stop = threading.Event()
        self._admin_defaults()

    def _admin_defaults(self) -> None:
        self.pages: dict[str, dict] = copy.deepcopy(DEFAULT_PAGES)
        self.admin_layout = "a"
        self.admin_rail = True
        self.row_key: str | None = None   # set: every row's holder shows this layout key instead of its post URN
        self.urn_on_row = False           # set: the row's own li carries the post URN, the inner holder none
        self.tz = machine_zone_name()
        self.hang_s = HANG_S
        self._fail: set[str] = set()
        self._commits: list[dict] = []
        self._discards: list[dict] = []
        self._drafts: list[dict] = []
        self._published: list[dict] = []
        self.scheduled: dict[str, list[dict]] = {}
        self._seed()

    def _admin_reset(self) -> None:
        with self._lock:
            self._admin_defaults()

    def _admin_close(self) -> None:
        self._admin_stop.set()

    # -------------------------------------------------------------- posts
    def _new_urn(self) -> str:
        return f"urn:li:share:7{284190000000000000 + next(self._urns)}"

    def zone(self):
        return ZoneInfo(self.tz)

    def _seed(self) -> None:
        zone = self.zone()
        today = datetime.now(zone).date()
        for pid, rows in SEED_POSTS.items():
            posts = []
            for days, hh, mm, text, author, media, style in rows:
                d = today + timedelta(days=days)
                at = datetime(d.year, d.month, d.day, hh, mm, tzinfo=zone).astimezone(timezone.utc)
                posts.append(self._post(text, at, author, media, style,
                                        link=LINK_CARD if media == "link" else None))
            self.scheduled[pid] = posts

    def _post(self, text: str, at: datetime, author: str | None, media: str, style: str = "full",
              link: str | None = None, image: dict | None = None) -> dict:
        return {"urn": self._new_urn(), "text": text, "scheduled_at": at, "author": author, "media": media,
                "style": style, "link": link, "image": image, "as_page": True, "listed": True, "deleted": False,
                "show_after": 0.0, "ghost_until": 0.0}

    def add_scheduled(self, page_id: str, text: str, scheduled_at, author: str | None = PERSON,
                      media: str = "none", link: str | None = None) -> str:
        """Seed one scheduled post (`scheduled_at`: an aware datetime or ISO 8601 with an offset) → its urn."""
        at = scheduled_at if isinstance(scheduled_at, datetime) else datetime.fromisoformat(
            str(scheduled_at).replace("Z", "+00:00"))
        if at.tzinfo is None:
            raise ValueError("scheduled_at needs an offset")
        if media not in ("none", "image", "video", "document", "link", "other"):
            raise ValueError(f"unknown media {media!r}")
        post = self._post(text, at.astimezone(timezone.utc), author, media, link=link or (
            LINK_CARD if media == "link" else None))
        with self._lock:
            self.scheduled.setdefault(str(page_id), []).append(post)
        return post["urn"]

    def scheduled_posts(self, page_id: str) -> list[dict]:
        """The page's scheduled posts as LinkedIn holds them (deleted ones gone, `listed` false for one the list
        leaves out), in the list's order: {"post_id", "text", "scheduled_at" (UTC, Z), "author", "media", "link",
        "image", "as_page" (false when the composer showed the member, not the page), "listed"}."""
        with self._lock:
            rows = [p for p in self.scheduled.get(str(page_id), []) if not p["deleted"]]
            return [{"post_id": p["urn"], "text": p["text"], "scheduled_at": _iso_z(p["scheduled_at"]),
                     "author": p["author"], "media": p["media"], "link": p["link"],
                     "image": dict(p["image"]) if p["image"] else None, "as_page": p["as_page"],
                     "listed": p["listed"]}
                    for p in _ordered(rows)]

    def _listed(self, page_id: str) -> list[dict]:
        """The rows the scheduled view shows now."""
        now = time.monotonic()
        with self._lock:
            rows = self.scheduled.get(str(page_id), [])
            keep = [p for p in rows if (not p["deleted"] and p["listed"] and p["show_after"] <= now)
                    or (p["deleted"] and p["ghost_until"] > now)]
            return [dict(p) for p in _ordered(keep)]

    # -------------------------------------------------------------- knobs
    def fail(self, stage: str | None = None, kind: str | None = None) -> None:
        """Turn on a failure knob (`fail("after_commit", "hidden")`); `fail()` / `fail("off")` clears them all."""
        if stage in (None, "off"):
            self.clear_fail()
            return
        if stage not in FAIL_KINDS:
            raise ValueError(f"stage is one of {', '.join(FAIL_KINDS)}")
        if kind not in FAIL_KINDS[stage]:
            raise ValueError(f"{stage} kind is one of {', '.join(FAIL_KINDS[stage])}")
        with self._lock:
            self._fail.add(kind)

    def clear_fail(self) -> None:
        with self._lock:
            self._fail.clear()

    def failing(self, kind: str) -> bool:
        with self._lock:
            return kind in self._fail

    # -------------------------------------------------------------- inspection
    def commits(self) -> list[dict]:
        """Every schedule POST, delete DELETE and publish POST received, in order: {"kind": "schedule" | "delete" |
        "publish", "method", "page_id", "post_id", "status" (the answer; None while a hang holds it)}."""
        with self._lock:
            return [dict(c) for c in self._commits]

    def discards(self) -> list[dict]:
        """Every composer closed without a post ({"via": "discard" | "empty"}) and every delete confirm cancelled
        ({"via": "cancel_delete"}): {"page_id", "via", "text"}."""
        with self._lock:
            return [dict(d) for d in self._discards]

    def drafts(self) -> list[dict]:
        """Every composer closed with "Save as draft": {"page_id", "text"}."""
        with self._lock:
            return [dict(d) for d in self._drafts]

    def published(self) -> list[dict]:
        """Posts published now ("Post" in the composer): never expected in Phase 5."""
        with self._lock:
            return [dict(p) for p in self._published]

    def admin_state(self) -> dict:
        with self._lock:
            pages = copy.deepcopy(self.pages)
            knobs = {"admin_layout": self.admin_layout, "admin_rail": self.admin_rail, "tz": self.tz,
                     "hang_s": self.hang_s, "row_key": self.row_key, "urn_on_row": self.urn_on_row,
                     "fail": sorted(self._fail)}
        return {"pages": pages, **knobs, "commits": self.commits(), "discards": self.discards(),
                "drafts": self.drafts(), "published": self.published(),
                "scheduled": {pid: self.scheduled_posts(pid) for pid in list(self.scheduled)}}

    def configure(self, spec: dict) -> None:
        """`POST /__control/pages`: set any of `pages`, `scheduled`, `admin_layout`, `admin_rail`, `tz`, `hang_s`,
        `row_key`, `urn_on_row`."""
        if not isinstance(spec, dict):
            raise ValueError("a JSON object")
        if "admin_layout" in spec and spec["admin_layout"] not in LAYOUTS:
            raise ValueError("admin_layout is a or b")
        if "admin_rail" in spec and not isinstance(spec["admin_rail"], bool):
            raise ValueError("admin_rail is true or false")
        if "urn_on_row" in spec and not isinstance(spec["urn_on_row"], bool):
            raise ValueError("urn_on_row is true or false")
        if "row_key" in spec and spec["row_key"] is not None and (
                not isinstance(spec["row_key"], str) or not spec["row_key"]):
            raise ValueError("row_key is a non-empty string or null")
        if "tz" in spec:
            try:
                ZoneInfo(str(spec["tz"]))
            except (ZoneInfoNotFoundError, ValueError) as e:
                raise ValueError(f"unknown time zone {spec['tz']!r}") from e
        if "hang_s" in spec and (isinstance(spec["hang_s"], bool) or not isinstance(spec["hang_s"], (int, float))):
            raise ValueError("hang_s is a number")
        pages = spec.get("pages")
        if pages is not None:
            if not isinstance(pages, dict):
                raise ValueError("pages is an object keyed by page id")
            for pid, p in pages.items():
                if not str(pid).isdigit() or not isinstance(p, dict) or not p.get("name") or \
                        p.get("role") not in (*ROLES, None):
                    raise ValueError(f"page {pid!r}: needs a numeric id, a name and a role of {ROLES} or null")
        sched = spec.get("scheduled")
        if sched is not None and not isinstance(sched, dict):
            raise ValueError("scheduled is an object keyed by page id")
        with self._lock:
            if pages is not None:
                self.pages = {str(k): {"slug": v.get("slug"), "name": v["name"], "role": v.get("role")}
                              for k, v in pages.items()}
            for key in ("admin_layout", "admin_rail", "tz", "hang_s", "row_key", "urn_on_row"):
                if key in spec:
                    setattr(self, key, spec[key])
        if sched is not None:
            for pid, rows in sched.items():
                with self._lock:
                    self.scheduled[str(pid)] = []
                for r in rows or []:
                    self.add_scheduled(str(pid), r["text"], r["scheduled_at"], r.get("author", PERSON),
                                       r.get("media", "none"), r.get("link"))

    # -------------------------------------------------------------- lookups
    def _find_page(self, key: str) -> tuple[str | None, dict | None]:
        with self._lock:
            if key in self.pages:
                return key, dict(self.pages[key])
            for pid, p in self.pages.items():
                if p.get("slug") and p["slug"] == key:
                    return pid, dict(p)
        return None, None

    def _record(self, bucket: str, rec: dict) -> dict:
        with self._lock:
            getattr(self, bucket).append(rec)
        return rec


def _ordered(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda p: p["scheduled_at"])


# ------------------------------------------------------------------ pages

def feed_extra(site) -> str:
    """The feed's aside (pages the member manages, when `admin_rail`) and the Me menu with the same links."""
    base = site.base_url
    with site._lock:
        managed = [(pid, p["name"]) for pid, p in site.pages.items() if p.get("role") in ROLES]
    links = "".join(
        f'<li class="y6ob2"><a class="h2kd8 _r7pa" href="{_e(base)}/company/{_e(pid)}/admin/dashboard/">'
        f'<img class="i9av2" alt="" width="24" height="24" src="{GIF}"><span class="d9zh3">{_e(name)}</span></a>'
        '<p class="e2mc8">Activity \u00b7 3 new</p></li>' for pid, name in managed)
    rail = (f'<section class="k3v9q"><h3 class="o2ty5">Pages you manage</h3><ul class="m1yq4">{links}</ul></section>'
            if site.admin_rail and managed else "")
    aside = (f'<aside class="p2ld7 _x3rl" aria-label="Pages and follows">{rail}'
             '<section class="k3v9q"><h3 class="o2ty5">Following</h3>'
             f'<a class="h2kd8" href="{_e(base)}/company/microsoft/">Microsoft</a></section></aside>')
    menu = ('<div class="m6pq3" role="menu" aria-label="Me">'
            f'<a class="m2it5" role="menuitem" href="{_e(base)}/in/asha-test/">View Profile</a>'
            '<h3 class="o2ty5">Account</h3>'
            f'<a class="m2it5" role="menuitem" href="{_e(base)}/psettings/">Settings &amp; Privacy</a>'
            '<h3 class="o2ty5">Manage</h3>'
            f'<a class="m2it5" role="menuitem" href="{_e(base)}/in/asha-test/recent-activity/all/">Posts &amp; '
            'Activity</a>'
            + "".join(f'<a class="m2it5" role="menuitem" href="{_e(base)}/company/{_e(pid)}/admin/dashboard/">'
                      f'{_e(name)}</a>' for pid, name in managed)
            + f'<a class="m2it5" role="menuitem" href="{_e(base)}/m/logout/">Sign Out</a></div>')
    script = ("<script>(function(){var MENU = " + _js(menu) + r""";
  var portal = null;
  var close = function () { if (portal) { portal.remove(); portal = null; } };
  document.addEventListener('click', function (ev) {
    var b = ev.target.closest && ev.target.closest('button');
    var isMe = b && (b.getAttribute('aria-label') === 'Me' || b.classList.contains('global-nav__primary-link-me-menu-trigger'));
    if (isMe) {
      if (portal) { close(); return; }
      var r = b.getBoundingClientRect();
      var box = document.createElement('div'); box.innerHTML = MENU; portal = box.firstChild;
      portal.style.cssText = 'position:fixed;background:#fff;border:1px solid #ccc;padding:8px;display:flex;flex-direction:column;top:' + Math.round(r.bottom + 4) + 'px;left:' + Math.max(8, Math.round(r.left - 120)) + 'px';
      document.body.appendChild(portal); b.setAttribute('aria-expanded', 'true'); return;
    }
    if (portal && !portal.contains(ev.target)) close();
  });
  document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') close(); });
})();</script>""")
    return aside + script


def _admin_title(page: dict, what: str) -> str:
    return f"{what} | {page['name']} | LinkedIn"


def _shell(site, pid: str, page: dict, sub: str, center: str) -> str:
    """The admin view's frame: the page card (name, "View as member") and the admin nav, then `center`."""
    base, layout = site.base_url, site.admin_layout
    name = (f'<div class="o2ty5 _t1nm" data-testid="org-name">{_e(page["name"])}</div>' if layout == "a"
            else f'<h2 class="o2ty5 _t1nm">{_e(page["name"])}</h2>')
    member = ""
    if page.get("slug"):
        href = (f'{base}/company/{quote(page["slug"], safe="")}/?viewAsMember=true' if layout == "a"
                else f'{base}/company/{quote(page["slug"], safe="")}/')
        member = f'<a class="h2kd8 _m4vw" href="{_e(href)}">View as member</a>'
    adm = f"{base}/company/{pid}/admin"
    current = ' aria-current="page"'
    nav = "".join(
        f'<li class="y6ob2"><a class="h2kd8" href="{_e(adm)}/{path}/"{current if path == sub else ""}>{label}</a></li>'
        for path, label in (("dashboard", "Dashboard"), ("page-posts/published", "Page posts"),
                            ("page-posts/scheduled", "Scheduled"), ("analytics", "Analytics")))
    return (
        '<main class="q7cx2 _a4dm" role="main"><div class="o9rl2">'
        '<section class="k3v9q" componentkey="com.linkedin.sdui.organization.admin.Topcard">'
        f'<img class="i9av2" alt="" width="64" height="64" src="{GIF}">{name}'
        '<p class="v8sd2">Software Development \u00b7 1,204 followers</p>'
        f'{member}</section><nav class="r4vx1" aria-label="Page admin"><ul class="m1yq4">{nav}</ul></nav></div>'
        f'<div class="w8sc2">{center}</div></main>')


def _composer_template(site, pid: str, page: dict, jsession: str) -> str:
    """The composer dialog (cloned into the page when it opens): the identity, the editor, the media editor and the
    scheduler as three views of one dialog, and a hidden CSRF input."""
    a = site.admin_layout == "a"
    who = PERSON if site.failing("identity_personal") else page["name"]
    draft = _e(f"Draft: news from {page['name']}") if site.failing("restored_draft") else ""
    editor = ('<div class="ql-editor _q2ed" contenteditable="true" role="textbox" aria-multiline="true" '
              'aria-label="Text editor for creating content" data-placeholder="What do you want to talk about?">'
              f'{draft}</div>' if a else
              '<div class="_q2ed" contenteditable="true" role="textbox" aria-multiline="true" '
              f'data-placeholder="What do you want to talk about?">{draft}</div>')
    clock = ('<button type="button" class="b7lm2 _ck1" aria-label="Schedule post"><svg width="16" height="16" '
             'aria-hidden="true"></svg></button>' if a else
             '<button type="button" class="b7lm2 _ck1"><svg width="16" height="16" aria-hidden="true"></svg>'
             '<span class="_s2lb">Schedule post</span></button>')

    def field(label: str, placeholder: str) -> str:
        if a:
            return (f'<div class="f4dl1"><label class="l8bq2">{label}</label><input type="text" class="i3nt7" '
                    f'aria-label="{label}" placeholder="{placeholder}" data-f="{label.lower()}">'
                    f'<p class="e9rr2" role="alert" data-err="{label.lower()}" hidden></p></div>')
        return (f'<div class="f4dl1"><label class="l8bq2">{label}<input type="text" class="i3nt7" '
                f'placeholder="{placeholder}" data-f="{label.lower()}"></label>'
                f'<p class="e9rr2" role="alert" data-err="{label.lower()}" hidden></p></div>')
    tzname = datetime.now(site.zone()).tzname()
    adm = f"{site.base_url}/company/{pid}/admin"
    return (
        '<template id="fx-composer"><div class="s9dl3 _c0mp" role="dialog" aria-modal="true" '
        'aria-labelledby="fx-share-title">'
        '<div class="h4dr2"><h2 class="o2ty5" id="fx-share-title">Create post</h2>'
        '<button type="button" class="b7lm2 _x1cl" aria-label="Dismiss">\u00d7</button></div>'
        # the compose view
        '<div class="v1cm5" data-view="compose">'
        f'<div class="a7ct2" data-testid="share-identity"><img class="i9av2" alt="" width="40" height="40" '
        f'src="{GIF}"><div><span class="visually-hidden">Posting as </span><span class="d9zh3">{_e(who)}</span>'
        '<button type="button" class="b7lm2 _vz2">Post to Anyone</button></div></div>'
        f'<div class="ql-container _q1ct">{editor}</div>'
        '<div class="p7lk3" data-slot="link"></div><div class="p7lk3" data-testid="share-media" data-slot="media"></div>'
        '<p class="v8sd2 _sl4" data-testid="share-schedule-line" hidden></p>'
        '<p class="e9rr2" role="alert" data-err="compose" hidden></p>'
        '<div class="t0lb1"><button type="button" class="b7lm2 _md2" aria-label="Add media"><svg width="16" '
        f'height="16" aria-hidden="true"></svg></button>{clock}'
        '<button type="button" class="b7lm2 _pr1" data-slot="primary" disabled>Post</button></div></div>'
        # the media editor
        '<div class="v1cm5" data-view="media" hidden><h3 class="o2ty5">Editor</h3>'
        '<label class="b7lm2 _up3">Upload from computer<input type="file" accept="image/*,video/*" '
        'style="display:none"></label>'
        '<div class="p7lk3" data-testid="media-preview" hidden></div>'
        '<p class="e9rr2" role="alert" data-err="media" hidden></p>'
        '<div class="t0lb1"><button type="button" class="b7lm2" data-slot="media-back">Back</button>'
        '<button type="button" class="b7lm2 _pr1" data-slot="media-next" disabled>Next</button></div></div>'
        # the scheduler
        '<div class="v1cm5" data-view="schedule" hidden><h3 class="o2ty5">Schedule post</h3>'
        f'<p class="v8sd2">{_e(tzname)} (based on your location)</p>'
        + field("Date", "mm/dd/yyyy") + field("Time", "h:mm AM") +
        f'<a class="h2kd8" href="{adm}/page-posts/scheduled/">View all scheduled posts</a>'
        '<div class="t0lb1"><button type="button" class="b7lm2" data-slot="sched-back">Back</button>'
        '<button type="button" class="b7lm2 _pr1" data-slot="sched-next">Next</button></div></div>'
        f'<form style="display:none"><input type="hidden" name="csrfToken" value="{_e(jsession)}"></form>'
        '</div></template>'
        '<template id="fx-discard"><div class="s9dl3 _d1sc" role="alertdialog" aria-modal="true" '
        'aria-labelledby="fx-discard-title"><h2 class="o2ty5" id="fx-discard-title">Discard post?</h2>'
        '<p class="v8sd2">You can save it as a draft and finish it later.</p>'
        '<div class="t0lb1"><button type="button" class="b7lm2" data-slot="draft">Save as draft</button>'
        '<button type="button" class="b7lm2 _pr1" data-slot="discard">Discard</button></div></div></template>')


DASHBOARD_JS = r"""
  var csrf = document.querySelector('meta[name="csrf-token"]').content;
  var beacon = function (url, obj) { try { navigator.sendBeacon(url, JSON.stringify(obj)); } catch (e) {} };
  var click = function (kind) { beacon('/__control/record/click', {kind: kind}); };
  var record = function (ev, text) { beacon('/__control/record/compose', {event: ev, page_id: CFG.pageId, text: text || ''}); };
  window.__fxDescribe = function (el) {
    for (var n = el; n && n !== document; n = n.parentNode) { if (n.__fxKind) return {kind: n.__fxKind}; }
    return null;
  };
  var D = null, S = null, menu = null, confirmBox = null, lb = null;
  var $ = function (sel) { return D.querySelector(sel); };
  var show = function (view) {
    D.querySelectorAll('[data-view]').forEach(function (v) { v.hidden = v.getAttribute('data-view') !== view; });
  };
  var editor = function () { return $('[role="textbox"]'); };
  // the post's text, line by line as the editor holds it (Chrome: the first line a text node, each later line a
  // <div>, a blank line <div><br></div>), so a blank line is one empty line, not innerText's extra newline
  var textOf = function () {
    var lines = [], cur = null;
    editor().childNodes.forEach(function (n) {
      if (n.nodeName === 'BR') { if (cur !== null) { lines.push(cur); cur = null; } return; }
      if (/^(DIV|P)$/.test(n.nodeName)) { if (cur !== null) { lines.push(cur); cur = null; } lines.push(n.textContent); return; }
      cur = (cur === null ? '' : cur) + n.textContent;
    });
    if (cur !== null) lines.push(cur);
    return lines.join('\n').replace(/\u00a0/g, ' ').replace(/\n+$/, '');
  };
  var err = function (slot, msg) { var p = $('[data-err="' + slot + '"]'); if (!p) return; p.textContent = msg || ''; p.hidden = !msg; };
  var toast = function (msg, href, label) {
    var box = document.createElement('div'); box.className = 'tq4s5'; box.setAttribute('role', 'status');
    box.textContent = msg + ' ';
    if (href) { var a = document.createElement('a'); a.href = href; a.textContent = label; box.appendChild(a); }
    document.body.appendChild(box); setTimeout(function () { box.remove(); }, 10000);
  };
  var captcha = function (where) {
    if (document.querySelector('iframe[title="captcha"]')) return;
    var f = document.createElement('iframe'); f.title = 'captcha'; f.width = 300; f.height = 100;
    f.src = '/checkpoint/captcha-frame?captcha=1'; (where || document.body).appendChild(f);
  };
  var updatePrimary = function () {
    var p = $('[data-slot="primary"]');
    if (S.schedule && CFG.noScheduleButton) { p.hidden = true; return; }
    p.hidden = false;
    p.textContent = S.schedule ? 'Schedule' : 'Post';
    p.__fxKind = S.schedule ? 'commit_schedule' : 'commit_publish';
    p.disabled = !textOf().trim() || S.busy;
  };
  var updateLink = function () {
    var slot = $('[data-slot="link"]'); var m = /https?:\/\/[^\s]+/.exec(textOf());
    if (!m || S.image) { slot.innerHTML = ''; S.link = null; return; }
    if (S.link === m[0]) return;
    S.link = m[0]; slot.innerHTML = '';
    var art = document.createElement('article'); art.className = 'l5pv2';
    var a = document.createElement('a'); a.href = m[0]; a.textContent = m[0].replace(/^https?:\/\//, '').split('/')[0] + ' \u00b7 Link preview';
    art.appendChild(a); slot.appendChild(art);
  };
  // the @-typeahead: open while the text before the caret ends with "@word"; Enter picks, Escape closes
  var closeLb = function () { if (lb) { lb.remove(); lb = null; } };
  var caretQuery = function () {
    var sel = window.getSelection(); if (!sel.rangeCount) return null;
    var r = sel.getRangeAt(0), n = r.startContainer;
    if (n.nodeType !== 3 || !editor().contains(n)) return null;
    var before = n.textContent.slice(0, r.startOffset), m = /(^|\s)@([\w.\-]*)$/.exec(before);
    return m ? {node: n, start: r.startOffset - m[2].length - 1, end: r.startOffset} : null;
  };
  var updateLb = function () {
    var q = caretQuery(); if (!q) { closeLb(); return; }
    if (lb) return;
    lb = document.createElement('div'); lb.className = 'm6pq3 _ta1'; lb.setAttribute('role', 'listbox');
    lb.setAttribute('aria-label', 'Mention suggestions');
    var o = document.createElement('div'); o.className = 'm2it5'; o.setAttribute('role', 'option');
    o.setAttribute('aria-selected', 'true'); o.textContent = CFG.mention; lb.appendChild(o);
    o.addEventListener('mousedown', function (ev) { ev.preventDefault(); pick(); });
    D.appendChild(lb);
  };
  var pick = function () {
    var q = caretQuery(); closeLb(); if (!q) return;
    var rr = document.createRange(); rr.setStart(q.node, q.start); rr.setEnd(q.node, q.end);
    var sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(rr);
    document.execCommand('insertText', false, '@' + CFG.mention);
    click('mention_picked'); onInput();
  };
  var onInput = function () { updateLb(); updateLink(); updatePrimary(); };
  var close = function (ev) {
    if (!D) return;
    var text = textOf();
    closeLb(); if (confirmBox) { confirmBox.remove(); confirmBox = null; }
    D.remove(); D = null; S = null;
    if (ev) record(ev, text);
  };
  var requestClose = function () {
    if (!D) return;
    if (!textOf().trim() && !S.image && !S.schedule) { record('discard_empty', ''); close(null); return; }
    if (confirmBox) return;
    confirmBox = document.getElementById('fx-discard').content.firstElementChild.cloneNode(true);
    confirmBox.querySelector('[data-slot="discard"]').__fxKind = 'discard';
    confirmBox.querySelector('[data-slot="draft"]').__fxKind = 'save_draft';
    document.body.appendChild(confirmBox);
  };
  // the scheduler: compares local wall-clock times against the bounds the server rendered
  var validate = function () {
    var d = $('[data-f="date"]').value.trim(), t = $('[data-f="time"]').value.trim();
    var md = /^(\d{2})\/(\d{2})\/(\d{4})$/.exec(d), mt = /^(\d{1,2}):(\d{2}) ?([AaPp][Mm])$/.exec(t);
    var dErr = '', tErr = '', wall = null, y, mo, da, h, mi;
    if (md) {
      y = +md[3]; mo = +md[1]; da = +md[2];
      var probe = new Date(Date.UTC(y, mo - 1, da));
      if (probe.getUTCFullYear() !== y || probe.getUTCMonth() !== mo - 1 || probe.getUTCDate() !== da) md = null;
    }
    if (!md) dErr = CFG.errDate;
    if (mt) { h = +mt[1]; mi = +mt[2]; if (h < 1 || h > 12 || mi % 15 !== 0) mt = null; }
    if (!mt) tErr = CFG.errTime;
    if (md && mt) {
      var h24 = h % 12 + (/p/i.test(mt[3]) ? 12 : 0);
      wall = (((y * 100 + mo) * 100 + da) * 100 + h24) * 100 + mi;
      if (wall < CFG.minWall) tErr = CFG.errSoon; else if (wall > CFG.maxWall) dErr = CFG.errLate;
    }
    if (CFG.timeRejected) tErr = CFG.errSoon;
    err('date', dErr); err('time', tErr);
    $('[data-slot="sched-next"]').disabled = !!(dErr || tErr);
    if (dErr || tErr) return null;
    var wd = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'][new Date(Date.UTC(y, mo - 1, da)).getUTCDay()];
    var mn = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][mo - 1];
    return {date: d, time: t, label: 'Scheduled for ' + wd + ', ' + mn + ' ' + da + ', ' + y + ' at ' + h + ':' + mt[2] + ' ' + mt[3].toUpperCase()};
  };
  var send = function (url, body, done) {
    fetch(url, {method: 'POST', credentials: 'include', headers: {'csrf-token': csrf, 'content-type': 'application/json'},
                body: JSON.stringify(body)}).then(function (r) {
      if (r.redirected && r.url.indexOf('/checkpoint/') >= 0) { location.assign(r.url); return; }
      if (r.status === 401) { location.assign('/login?session_redirect=' + encodeURIComponent(location.href)); return; }
      return r.text().then(function (s) { var d = null; try { d = JSON.parse(s); } catch (e) {}
        if (d && d.captcha) { captcha(D); return; }
        done(r.status, d);
      });
    }).catch(function () { done(0, null); });
  };
  var commit = function () {
    var p = $('[data-slot="primary"]'); S.busy = true; p.disabled = true; err('compose', '');
    var body = {pageId: CFG.pageId, text: textOf(), author: CFG.identityPersonal ? 'person' : 'page',
                image: S.image ? {name: S.image.name, type: S.image.type, size: S.image.size, head: S.image.head} : null};
    var scheduled = !!S.schedule;
    if (scheduled) { body.date = S.schedule.date; body.time = S.schedule.time; }
    send(scheduled ? '/voyager/api/scheduled-posts' : '/voyager/api/posts', body, function (status, d) {
      if (status === 201) {
        close(null);
        if (scheduled) toast('Your post was scheduled.', CFG.scheduledUrl, 'View scheduled posts');
        else toast('Post successful.', null, null);
        return;
      }
      if (!D) return;
      S.busy = false; updatePrimary();
      err('compose', status === 429 ? 'You\u2019ve reached the limit for now. Try again later.'
                                    : 'Something went wrong. Please try again.');
    });
  };
  var readHead = function (dataUrl) {
    try { var b = atob(dataUrl.split(',')[1].slice(0, 24)), out = '';
      for (var i = 0; i < Math.min(8, b.length); i++) out += ('0' + b.charCodeAt(i).toString(16)).slice(-2);
      return out; } catch (e) { return ''; }
  };
  var open = function () {
    if (D) return;
    D = document.getElementById('fx-composer').content.firstElementChild.cloneNode(true);
    S = {schedule: null, image: null, link: null, busy: false};
    document.body.appendChild(D);
    $('[data-f="date"]').value = CFG.defaultDate; $('[data-f="time"]').value = CFG.defaultTime;
    if (CFG.captchaOnComposer) captcha(D);
    var ed = editor();
    ed.addEventListener('keydown', function (ev) {
      if (!lb) return;
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); closeLb(); }
      else if (ev.key === 'Enter') { ev.preventDefault(); ev.stopPropagation(); pick(); }
    });
    ed.addEventListener('input', onInput);
    ed.addEventListener('keyup', function (ev) { if (ev.key !== 'Escape' && ev.key !== 'Enter') updateLb(); });
    ed.addEventListener('blur', function () { setTimeout(function () { if (D && document.activeElement !== editor()) closeLb(); }, 0); });
    $('[aria-label="Dismiss"]').addEventListener('click', requestClose);
    $('[data-slot="primary"]').addEventListener('click', function () { if (!this.disabled) commit(); });
    D.querySelector('._md2').addEventListener('click', function () { err('media', ''); show('media'); });
    D.querySelector('._ck1').addEventListener('click', function () { show('schedule'); validate(); });
    $('[data-slot="media-back"]').addEventListener('click', function () { show('compose'); });
    $('[data-slot="sched-back"]').addEventListener('click', function () { show('compose'); });
    var file = $('input[type="file"]');
    file.addEventListener('change', function () {
      var f = file.files[0]; if (!f) return;
      if (!/^image\//.test(f.type)) { err('media', 'This file type isn\u2019t supported.'); return; }
      var rd = new FileReader();
      rd.onload = function () {
        if (!D) return;
        S.pending = {name: f.name, type: f.type, size: f.size, url: rd.result, head: readHead(rd.result)};
        var pv = $('[data-testid="media-preview"]'); pv.innerHTML = '';
        var im = document.createElement('img'); im.alt = 'Image preview'; im.src = rd.result; im.width = 120;
        pv.appendChild(im); pv.hidden = false; $('[data-slot="media-next"]').disabled = false;
      };
      rd.readAsDataURL(f);
    });
    $('[data-slot="media-next"]').addEventListener('click', function () {
      if (!S.pending) return;
      S.image = S.pending; S.pending = null;
      var slot = $('[data-slot="media"]'); slot.innerHTML = '';
      var im = document.createElement('img'); im.alt = 'Attached image'; im.src = S.image.url; im.width = 120;
      slot.appendChild(im); show('compose'); updateLink(); updatePrimary();
    });
    ['date', 'time'].forEach(function (k) {
      var inp = $('[data-f="' + k + '"]');
      inp.addEventListener('input', validate);
      inp.addEventListener('keydown', function (ev) { if (ev.key === 'Enter') { ev.preventDefault(); validate(); } });
    });
    $('[data-slot="sched-next"]').addEventListener('click', function () {
      var v = validate(); if (!v) return;
      S.schedule = v; var line = $('[data-testid="share-schedule-line"]'); line.textContent = v.label; line.hidden = false;
      show('compose'); updatePrimary();
    });
    ed.focus(); updatePrimary();
  };
  // the "Create" menu (layout b) and the "Start a post" controls
  var closeMenu = function () { if (menu) { menu.remove(); menu = null; } };
  document.addEventListener('click', function (ev) {
    var t = ev.target;
    if (confirmBox && confirmBox.contains(t)) {
      var b = t.closest('button'); if (!b) return;
      if (b.getAttribute('data-slot') === 'discard') close('discard');
      else if (b.getAttribute('data-slot') === 'draft') close('draft');
      return;
    }
    var item = t.closest('[role="menuitem"]');
    if (item && menu && menu.contains(item)) { var go = item.__fxKind === 'open_composer'; closeMenu(); if (go) open(); return; }
    var c = t.closest('button[aria-haspopup="menu"]');
    if (c && c.__fxCreate) {
      if (menu) { closeMenu(); return; }
      var r = c.getBoundingClientRect();
      menu = document.createElement('div'); menu.className = 'm6pq3'; menu.setAttribute('role', 'menu');
      menu.style.cssText = 'position:fixed;background:#fff;border:1px solid #ccc;top:' + Math.round(r.bottom + 4) + 'px;left:' + Math.round(r.left) + 'px';
      ['Start a post', 'Create an event', 'Write an article'].forEach(function (label, i) {
        var it = document.createElement('div'); it.setAttribute('role', 'menuitem'); it.tabIndex = -1; it.className = 'm2it5';
        it.textContent = label; if (i === 0) it.__fxKind = 'open_composer'; menu.appendChild(it);
      });
      document.body.appendChild(menu); return;
    }
    closeMenu();
    var s = t.closest('button'); if (s && s.__fxKind === 'open_composer' && !D) open();
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Escape') return;
    if (menu) { closeMenu(); return; }
    if (confirmBox) { confirmBox.remove(); confirmBox = null; return; }
    if (D) requestClose();
  });
  var startBtn = document.querySelector('[data-fx-start]');
  if (startBtn) { startBtn.__fxKind = 'open_composer'; startBtn.removeAttribute('data-fx-start'); }
  var createBtn = document.querySelector('[data-fx-create]');
  if (createBtn) { createBtn.__fxCreate = true; createBtn.removeAttribute('data-fx-create'); }
"""


def dashboard(site, pid: str, page: dict, jsession: str) -> tuple[str, str]:
    """The admin view → (main, its templates and script). Admins get the create control (layout a: the share box's
    "Start a post"; layout b: a "Create" menu); an analyst gets none."""
    zone = site.zone()
    now = datetime.now(timezone.utc)
    if page.get("role") in POSTING_ROLES:
        if site.admin_layout == "a":
            create = ('<section class="k3v9q _s7bx"><img class="i9av2" alt="" width="40" height="40" '
                      f'src="{GIF}"><button type="button" class="b7lm2 _sb1" data-testid="org-admin-create-post" '
                      'data-fx-start="1">Start a post</button><div class="s3bx7"><button type="button" class="b7lm2"'
                      ' aria-label="Add a photo">Photo</button><button type="button" class="b7lm2">Video</button>'
                      '</div></section>')
        else:
            create = ('<div class="c4mn8 _cb2"><button type="button" class="b7lm2 _cr8" aria-haspopup="menu" '
                      'aria-expanded="false" data-fx-create="1">Create</button></div>')
    else:
        create = ('<section class="k3v9q _an5"><p class="v8sd2">You have analyst access to this page. Ask a super '
                  'admin for content admin access to post as the page.</p></section>')
    center = (create + '<section class="k3v9q"><h2 class="o2ty5">Page activity</h2>'
              '<p class="v8sd2">12 new followers \u00b7 340 post impressions in the last 7 days</p></section>')
    main = _shell(site, pid, page, "dashboard", center)
    if page.get("role") not in POSTING_ROLES:
        return main, ""
    first = now + timedelta(hours=2)
    first = (first + timedelta(minutes=(15 - first.minute % 15) % 15)).replace(second=0, microsecond=0)
    local = first.astimezone(zone)
    cfg = {"pageId": pid, "mention": MENTION, "layout": site.admin_layout,
           "identityPersonal": site.failing("identity_personal"),
           "noScheduleButton": site.failing("no_schedule_button"), "timeRejected": site.failing("time_rejected"),
           "captchaOnComposer": site._live("captcha_on_composer"),
           "minWall": _wall(now + timedelta(seconds=MIN_AHEAD_S), zone),
           "maxWall": _wall(now + timedelta(seconds=MAX_AHEAD_S), zone),
           "defaultDate": local.strftime("%m/%d/%Y"),
           "defaultTime": f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}",
           "scheduledUrl": f"{site.base_url}/company/{pid}/admin/page-posts/scheduled/",
           "errSoon": ERR_SOON, "errLate": ERR_LATE, "errDate": ERR_DATE, "errTime": ERR_TIME}
    script = "<script>(function(){var CFG = " + _js(cfg) + ";" + DASHBOARD_JS + "})();</script>"
    return main, _composer_template(site, pid, page, jsession) + script


def _lines(text: str) -> str:
    """A post's text as LinkedIn renders it: escaped, a `<br>` per newline."""
    return "<br>".join(_e(line) for line in text.split("\n"))


def _row(site, pid: str, post: dict) -> str:
    """One scheduled post: the page (an author block with the page's URN, ahead of the post's), the post's menu
    ("More actions"; layout b: "Open control menu for post by …"), the "Scheduled for …" line, the text (a long one
    behind "…see more"), the media, "Created by …", an "Edit" link."""
    a = site.admin_layout == "a"
    base, urn = site.base_url, post["urn"]
    text = post["text"]
    if len(text) > LONG_HEAD + 40:
        cut = text.rfind(" ", 0, LONG_HEAD)
        cut = cut if cut > 0 else LONG_HEAD
        body = (f'{_lines(text[:cut])}<span class="r8ne4" hidden>{_lines(text[cut:])}</span>'
                '<button type="button" class="b7lm2 _c3ps" data-fx-more="1">\u2026see more</button>')
    else:
        body = _lines(text)
    text_box = (f'<div class="t5wq1 _pw3" data-testid="scheduled-post-text" dir="ltr">{body}</div>' if a
                else f'<div class="t5wq1 _pw3" dir="ltr">{body}</div>')
    media = post["media"]
    if media == "image":
        m = (f'<div class="m8ed1"><img alt="image: post visual" width="120" height="60" src="{GIF}"></div>' if a
             else f'<div class="m8ed1" data-testid="feed-image"><img alt="" width="120" height="60" src="{GIF}"></div>')
    elif media == "video":
        m = ('<div class="m8ed1"><video width="160" height="90" muted></video></div>' if a
             else '<div class="m8ed1" data-testid="video-player"><span class="v8sd2">0:42</span></div>')
    elif media == "document":
        m = ('<div class="m8ed1" data-testid="document-carousel"><span class="v8sd2">Brochure.pdf \u00b7 4 pages'
             '</span></div>' if a else
             '<div class="m8ed1"><iframe title="Document viewer" width="160" height="90" src="about:blank"></iframe>'
             '</div>')
    elif media == "link":
        href = post.get("link") or LINK_CARD
        host = re.sub(r"^https?://", "", href).split("/")[0]
        m = (f'<article class="l5pv2"><a class="h2kd8" href="{_e(href)}">{_e(host)} \u00b7 Read more</a>'
             '</article>')
    elif media == "other":
        m = '<div class="m8ed1" data-testid="media-poll"><span class="v8sd2">Poll</span></div>'
    else:
        m = ""
    by = f'<p class="e2mc8">Created by {_e(post["author"])}</p>' if post["author"] else ""
    edit = f"{base}/company/{pid}/admin/page-posts/scheduled/edit/?postUrn={quote(urn, safe='')}"
    shown = post.get("row_key") or site.row_key or urn    # a row that shows a layout key, not its post URN
    holder = f'data-urn="{_e(shown)}"' if a else f'componentkey="{_e(shown)}"'
    own, holder = (f" {holder}", "") if site.urn_on_row else ("", f" {holder}")   # on the li, else the inner holder
    # the author block carries the page's own URN and comes before the post's: an id read from the first URN in
    # the row would be the page's, the same for every row
    org = f"urn:li:organization:{pid}"
    org_attr = f'data-urn="{_e(org)}"' if a else f'componentkey="{_e(org)}"'
    name = _e(site.pages.get(pid, {}).get("name", ""))
    label = "More actions" if a else f"Open control menu for post by {name}"
    li = f'<li role="listitem" class="y6ob2"{own}>' if a else f'<li class="y6ob2"{own}>'
    return (
        f'{li}<div class="a7ct2 _au5" {org_attr}><span class="d9zh3">{name}</span></div>'
        f'<div class="k3v9q _s7dq"{holder}>'
        f'<div class="c4mn8"><button type="button" class="b7lm2 _t2rg" aria-label="{label}" aria-haspopup="menu" '
        'aria-expanded="false">\u2026</button></div>'
        f'<p class="v8sd2 _sc1">Scheduled for {_e(shown_time(post["scheduled_at"], site.zone(), post["style"]))}</p>'
        f'{text_box}{m}{by}<a class="h2kd8 _ed4" href="{_e(edit)}">Edit</a></div></li>')


LIST_JS = r"""
  var csrf = document.querySelector('meta[name="csrf-token"]').content;
  var beacon = function (url, obj) { try { navigator.sendBeacon(url, JSON.stringify(obj)); } catch (e) {} };
  window.__fxDescribe = function (el) {
    for (var n = el; n && n !== document; n = n.parentNode) { if (n.__fxKind) return {kind: n.__fxKind}; }
    return null;
  };
  document.querySelectorAll('[data-fx-more]').forEach(function (b) { b.__fxKind = 'see_more'; b.removeAttribute('data-fx-more'); });
  document.querySelectorAll('button[aria-label="More actions"], button[aria-label^="Open control menu"]').forEach(function (b) { b.__fxKind = 'row_menu'; });
  var menu = null, box = null;
  var holder = function (el) { return el.closest('[data-urn], [componentkey]'); };
  var urnOf = function (h) { return h.getAttribute('data-urn') || h.getAttribute('componentkey'); };
  var closeMenu = function () { if (menu) { menu.remove(); menu = null; } };
  var toast = function (msg) {
    var t = document.createElement('div'); t.className = 'tq4s5'; t.setAttribute('role', 'status'); t.textContent = msg;
    document.body.appendChild(t); setTimeout(function () { t.remove(); }, 5000);
  };
  var cancel = function () {
    if (!box) return; box.remove(); box = null;
    beacon('/__control/record/compose', {event: 'cancel_delete', page_id: CFG.pageId, text: ''});
  };
  var confirmDelete = function (h) {
    box = document.getElementById('fx-delete').content.firstElementChild.cloneNode(true);
    box.__urn = urnOf(h); box.__row = h.closest('li');
    box.querySelector('[data-slot="cancel"]').__fxKind = 'discard';
    box.querySelector('[data-slot="delete"]').__fxKind = 'commit_delete';
    document.body.appendChild(box);
  };
  var doDelete = function () {
    var b = box, btn = b.querySelector('[data-slot="delete"]'); btn.disabled = true;
    fetch('/voyager/api/scheduled-posts/' + encodeURIComponent(b.__urn), {method: 'DELETE', credentials: 'include',
          headers: {'csrf-token': csrf}}).then(function (r) {
      if (r.redirected && r.url.indexOf('/checkpoint/') >= 0) { location.assign(r.url); return; }
      if (r.status === 401) { location.assign('/login?session_redirect=' + encodeURIComponent(location.href)); return; }
      if (r.status === 200 || r.status === 204) {
        var list = b.__row && b.__row.parentNode; if (b.__row) b.__row.remove();
        b.remove(); if (box === b) box = null; toast('Scheduled post deleted.');
        if (list && !list.querySelector('li')) { var p = document.createElement('p'); p.className = 'v8sd2'; p.textContent = 'No scheduled posts'; list.parentNode.appendChild(p); }
        return;
      }
      var e = b.querySelector('[role="alert"]'); e.hidden = false;
      e.textContent = r.status === 429 ? 'You\u2019ve reached the limit for now. Try again later.' : 'Something went wrong. Please try again.';
      btn.disabled = false;
    }).catch(function () { btn.disabled = false; });
  };
  document.addEventListener('click', function (ev) {
    var t = ev.target;
    if (box && box.contains(t)) {
      var b = t.closest('button'); if (!b) return;
      if (b.getAttribute('data-slot') === 'cancel') cancel(); else if (b.getAttribute('data-slot') === 'delete') doDelete();
      return;
    }
    var more = t.closest('button');
    if (more && more.__fxKind === 'see_more') {
      var tb = more.parentNode; tb.querySelectorAll('[hidden]').forEach(function (n) { n.hidden = false; });
      more.remove(); return;
    }
    var item = t.closest('[role="menuitem"]');
    if (item && menu && menu.contains(item)) {
      var label = (item.textContent || '').trim(), h = menu.__holder; closeMenu();
      if (label === 'Delete') confirmDelete(h); else if (label === 'Edit') location.assign(h.querySelector('a._ed4').href);
      return;
    }
    if (more && more.__fxKind === 'row_menu') {
      var same = menu && menu.__trigger === more; closeMenu(); if (same) return;
      var r = more.getBoundingClientRect();
      menu = document.createElement('div'); menu.className = 'm6pq3'; menu.setAttribute('role', 'menu');
      menu.__holder = holder(more); menu.__trigger = more;
      menu.style.cssText = 'position:fixed;background:#fff;border:1px solid #ccc;top:' + Math.round(r.bottom + 4) + 'px;left:' + Math.max(8, Math.round(r.right - 180)) + 'px';
      ['Edit', 'Delete'].forEach(function (label) {
        var it = document.createElement('div'); it.setAttribute('role', 'menuitem'); it.tabIndex = -1; it.className = 'm2it5';
        it.textContent = label; menu.appendChild(it);
      });
      document.body.appendChild(menu); more.setAttribute('aria-expanded', 'true'); return;
    }
    closeMenu();
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Escape') return;
    if (menu) { closeMenu(); return; }
    if (box) cancel();
  });
"""


def scheduled_list(site, pid: str, page: dict, jsession: str) -> tuple[str, str]:
    """The scheduled-posts view → (main, the delete confirm template and the page script)."""
    rows = site._listed(pid)
    items = "".join(_row(site, pid, p) for p in rows)
    empty = ('<div class="k3v9q _em7"><p class="o2ty5">No scheduled posts</p>'
             '<p class="v8sd2">Posts you schedule will show here.</p></div>') if not rows else ""
    if site.admin_layout == "a":
        center = ('<section class="k3v9q" aria-label="Scheduled posts"><h2 class="o2ty5">Scheduled</h2>'
                  f'<ul role="list" class="m1yq4 _l9st">{items}</ul>{empty}</section>')
    else:
        center = ('<section class="k3v9q"><h2 class="o2ty5">Scheduled</h2>'
                  f'<div class="w8sc2" data-testid="scheduled-posts-list"><ul class="m1yq4 _l9st">{items}</ul></div>'
                  f'{empty}</section>')
    main = _shell(site, pid, page, "page-posts/scheduled", center)
    tpl = ('<template id="fx-delete"><div class="s9dl3 _d1sc" role="alertdialog" aria-modal="true" '
           'aria-labelledby="fx-delete-title"><h2 class="o2ty5" id="fx-delete-title">Delete scheduled post?</h2>'
           '<p class="v8sd2">This scheduled post will be permanently removed. This can\u2019t be undone.</p>'
           f'<form style="display:none"><input type="hidden" name="csrfToken" value="{_e(jsession)}"></form>'
           '<p class="e9rr2" role="alert" hidden></p><div class="t0lb1">'
           '<button type="button" class="b7lm2" data-slot="cancel">Cancel</button>'
           '<button type="button" class="b7lm2 _pr1" data-slot="delete">Delete</button></div></div></template>')
    script = "<script>(function(){var CFG = " + _js({"pageId": pid}) + ";" + LIST_JS + "})();</script>"
    return main, tpl + script


def simple_admin(site, pid: str, page: dict, sub: str, title: str, text: str) -> str:
    return _shell(site, pid, page, sub, f'<section class="k3v9q"><h2 class="o2ty5">{_e(title)}</h2>'
                                        f'<p class="v8sd2">{_e(text)}</p></section>')


def member_view(site, page: dict) -> str:
    """The public page (what a member without a role, or "View as member", sees): no admin control."""
    return ('<main class="q7cx2 _n4fa" role="main">'
            f'<section class="k3v9q" componentkey="com.linkedin.sdui.company.Topcard"><h2 class="o2ty5">'
            f'{_e(page["name"])}</h2><p class="v8sd2">Software Development \u00b7 1,204 followers</p>'
            '<button type="button" class="b7lm2">Follow</button></section>'
            f'<section class="k3v9q" aria-label="About"><h2 class="o2ty5">Overview</h2>'
            f'<p class="v8sd2">{_e(page["name"])} builds small, useful software.</p></section></main>')


# ------------------------------------------------------------------ the routes (called by fake_linkedin._Handler)

def send_bytes(h, status: int, data: bytes, ctype: str) -> None:
    h.send_response(status)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    if h.command != "HEAD":
        h.wfile.write(data)


def serve_asset(h, path: str) -> None:
    """`/__assets/…`: served with no session (the runner downloads an image without cookies)."""
    if path not in ASSETS:
        return send_bytes(h, 404, b"", "text/plain")
    ctype, data = ASSETS[path]
    return send_bytes(h, 200, data(), ctype)


def handle_get(h, path: str, query: dict, jsession: str, doc) -> bool:
    """The admin and member views of `pages`; False when the path is not one of them."""
    site = h.site
    if not path.startswith("/company/"):
        return False
    raw = path[len("/company/"):].strip("/").split("/")
    key = unquote(raw[0])
    pid, page = site._find_page(key)
    if len(raw) >= 2 and raw[1] == "admin":
        if page is None or page.get("role") is None:     # no role, or no such page: LinkedIn shows the public page
            h._redirect(f"/company/{quote(page['slug'], safe='') if page and page.get('slug') else raw[0]}/")
            return True
        sub = "/".join(raw[2:])
        if key != pid or not sub:
            h._redirect(f"/company/{pid}/admin/{sub or 'dashboard'}/")
            return True
        analyst = page.get("role") not in POSTING_ROLES
        if sub == "dashboard":
            main, extra = dashboard(site, pid, page, jsession)
            h._send(200, doc(site, jsession, _admin_title(page, "Dashboard"), main, extra=extra))
            return True
        if analyst and sub != "analytics":
            h._redirect(f"/company/{pid}/admin/dashboard/")
            return True
        if sub in ("page-posts/scheduled", "page-posts/scheduled/edit"):
            main, extra = scheduled_list(site, pid, page, jsession)
            h._send(200, doc(site, jsession, _admin_title(page, "Scheduled posts"), main, extra=extra))
            return True
        if sub == "page-posts/published":
            h._send(200, doc(site, jsession, _admin_title(page, "Page posts"),
                             simple_admin(site, pid, page, sub, "Page posts", "Posts published as the page.")))
            return True
        if sub == "analytics":
            h._send(200, doc(site, jsession, _admin_title(page, "Analytics"),
                             simple_admin(site, pid, page, sub, "Analytics", "Followers, visitors and posts.")))
            return True
        h._redirect(f"/company/{pid}/admin/dashboard/")
        return True
    if page is not None and len(raw) == 1:
        if key == pid and page.get("slug"):
            h._redirect(f"/company/{quote(page['slug'], safe='')}/")
            return True
        h._send(200, doc(site, jsession, f"{page['name']} | LinkedIn", member_view(site, page)))
        return True
    return False


def _verdict(h) -> bool:
    """The fixture's voyager safety verdict for a write call; True when it answered."""
    site = h.site
    verdict = site._voyager_verdict()
    if verdict == "logout":
        h._send(401, '{"status": 401}', "application/json",
                [("Set-Cookie", "li_at=; Path=/; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT")])
    elif verdict == "checkpoint":
        h._redirect("/checkpoint/challenge/AgG1Hc?ut=x")
    elif verdict == "rate_limit":
        h._send(429, '{"status": 429, "message": "Too many requests"}', "application/json")
    elif verdict == "captcha":
        h._send(200, '{"captcha": true}', "application/json")
    else:
        return False
    return True


def _json(h, status: int, obj) -> None:
    try:
        h._send(status, json.dumps(obj), "application/json")
    except OSError:                       # the page went away while a hang held the request
        pass


def _answer(h, rec: dict, status: int, obj) -> None:
    with h.site._lock:
        rec["status"] = status
    _json(h, status, obj)


def handle_write(h, method: str, path: str, body: str, jsession: str | None) -> bool:
    """`POST /voyager/api/scheduled-posts`, `DELETE /voyager/api/scheduled-posts/<urn>`, `POST /voyager/api/posts`."""
    site = h.site
    if path == "/voyager/api/scheduled-posts" and method == "POST":
        kind = "schedule"
    elif path.startswith("/voyager/api/scheduled-posts/") and method == "DELETE":
        kind = "delete"
    elif path == "/voyager/api/posts" and method == "POST":
        kind = "publish"
    else:
        return False
    if not jsession:
        h._send(401, '{"status": 401}', "application/json")
        return True
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    post_id = unquote(path.rsplit("/", 1)[1]) if kind == "delete" else None
    rec = site._record("_commits", {"kind": kind, "method": method, "page_id": str(data.get("pageId") or "") or None,
                                    "post_id": post_id, "status": None})
    if h.headers.get("csrf-token") != jsession:
        _answer(h, rec, 403, {"status": 403, "message": "CSRF check failed"})
        return True
    if _verdict(h):
        with site._lock:
            rec["status"] = "safety"
        return True
    if site.failing("rate_limit"):
        _answer(h, rec, 429, {"status": 429, "message": "Too many requests"})
        return True
    if site.failing("server_500"):
        _answer(h, rec, 500, {"status": 500, "message": "Something went wrong"})
        return True
    if kind == "delete":
        return _delete(h, rec, post_id) or True
    pid = rec["page_id"]
    _, page = site._find_page(pid or "")
    if page is None or page.get("role") not in POSTING_ROLES:
        _answer(h, rec, 403, {"status": 403, "message": "You can't post as this page"})
        return True
    text = str(data.get("text") or "")
    if not text.strip() or len(text) > 3000:
        _answer(h, rec, 400, {"status": 400, "message": "The post needs text, at most 3000 characters"})
        return True
    zone = site.zone()
    image = data.get("image") if isinstance(data.get("image"), dict) else None
    media = "image" if image else ("link" if LINK_RE.search(text) else "none")
    link = None if image else (LINK_RE.search(text).group(0) if LINK_RE.search(text) else None)
    if kind == "publish":
        site._record("_published", {"page_id": pid, "text": text, "media": media})
        _answer(h, rec, 201, {"urn": site._new_urn()})
        return True
    at = parse_local(str(data.get("date") or ""), str(data.get("time") or ""), zone)
    now = datetime.now(timezone.utc)
    if at is None or at.minute % 15:
        _answer(h, rec, 400, {"status": 400, "message": ERR_TIME})
        return True
    ahead = (at - now).total_seconds()
    if ahead < MIN_AHEAD_S - SLACK_S or site.failing("time_rejected"):
        _answer(h, rec, 400, {"status": 400, "message": ERR_SOON})
        return True
    if ahead > MAX_AHEAD_S + SLACK_S:
        _answer(h, rec, 400, {"status": 400, "message": ERR_LATE})
        return True
    # the list's "Created by" line names the member who scheduled it
    post = site._post(text, at.astimezone(timezone.utc), PERSON, media, link=link,
                      image={k: image.get(k) for k in ("name", "type", "size", "head")} if image else None)
    post["as_page"] = data.get("author") != "person"
    hang = site.failing("hang")
    if site.failing("hidden"):
        post["listed"] = False
    if hang:
        post["show_after"] = time.monotonic() + float(site.hang_s)
    with site._lock:
        site.scheduled.setdefault(pid, []).append(post)
        rec["post_id"] = post["urn"]
    if hang:
        site._admin_stop.wait(float(site.hang_s))
    _answer(h, rec, 201, {"urn": post["urn"], "scheduledAt": _iso_z(post["scheduled_at"])})
    return True


def _delete(h, rec: dict, urn: str) -> None:
    site = h.site
    found = None
    with site._lock:
        for pid, rows in site.scheduled.items():
            role = (site.pages.get(pid) or {}).get("role")
            for p in rows:
                if p["urn"] == urn and not p["deleted"] and role in POSTING_ROLES:
                    found = (pid, p)
        if found:
            rec["page_id"] = found[0]
    if not found:
        _answer(h, rec, 404, {"status": 404, "message": "This post doesn't exist"})
        return
    _, post = found
    hang, hidden = site.failing("hang"), site.failing("hidden")
    with site._lock:
        post["deleted"] = True
        if hidden:
            post["ghost_until"] = float("inf")
        elif hang:
            post["ghost_until"] = time.monotonic() + float(site.hang_s)
    if hang:
        site._admin_stop.wait(float(site.hang_s))
    _answer(h, rec, 200, {"urn": urn, "deleted": True})


def control_get(h, path: str, query: dict) -> bool:
    site = h.site
    if path == "/__control/scheduled":
        pid = (query.get("page_id") or ["90001"])[0]
        _json(h, 200, site.scheduled_posts(pid))
    elif path == "/__control/commits":
        _json(h, 200, site.commits())
    elif path == "/__control/discards":
        _json(h, 200, site.discards())
    elif path == "/__control/drafts":
        _json(h, 200, site.drafts())
    elif path == "/__control/admin":
        _json(h, 200, site.admin_state())
    else:
        return False
    return True


def control_post(h, path: str, body: str) -> bool:
    site = h.site
    if path == "/__control/record/compose":
        try:
            rec = json.loads(body)
        except ValueError:
            rec = None
        if isinstance(rec, dict):
            ev, pid, text = rec.get("event"), str(rec.get("page_id") or ""), str(rec.get("text") or "")[:5000]
            if ev in ("discard", "discard_empty", "cancel_delete"):
                via = {"discard": "discard", "discard_empty": "empty", "cancel_delete": "cancel_delete"}[ev]
                site._record("_discards", {"page_id": pid, "via": via, "text": text})
            elif ev == "draft":
                site._record("_drafts", {"page_id": pid, "text": text})
        h._send(204, "")
        return True
    if path == "/__control/pages":
        try:
            site.configure(json.loads(body or "{}"))
        except (ValueError, KeyError, TypeError) as e:
            _json(h, 400, {"error": str(e)})
            return True
        _json(h, 200, {"ok": True})
        return True
    if path == "/__control/fail":
        try:
            spec = json.loads(body or "{}")
            if not isinstance(spec, dict):
                raise ValueError("a JSON object")
            if spec.get("off"):
                site.clear_fail()
            else:
                site.fail(spec.get("stage"), spec.get("kind"))
        except ValueError as e:
            _json(h, 400, {"error": str(e)})
            return True
        _json(h, 200, {"ok": True, "fail": sorted(site._fail)})
        return True
    if path in ("/__control/scheduled", "/__control/commits", "/__control/discards", "/__control/drafts",
                "/__control/admin"):
        return control_get(h, path, {})
    return False
