"""The fake LinkedIn company-admin site (spec/local-runner.md P5.14; roadmap Phase 5, slice F).

Offline (plain HTTP with the fixture's own session cookie): the admin redirect for an admin, an analyst, a member
without a role and an unknown page; the admin view's anchors in both layouts; the scheduled list's seeded rows, the
times in the fixture's zone, and the empty marker; `POST` / `DELETE` of `/voyager/api/scheduled-posts` changing
`scheduled_posts()` and `commits()`; each `fail` knob; the safety pages on the admin pages; the image assets;
the control endpoints; `reset()`.

`browser` (plain Playwright Chromium on the fixture only, never LinkedIn): the page scripts behind the plans'
anchors: the composer as the page, the @-typeahead (dismissed and picked), the scheduler's errors, attaching an
image, Schedule, the discard dialog, the Create menu and label-only fields of layout b, see more, the delete menu
and confirm, the Me menu."""
from __future__ import annotations

import http.client
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import fake_linkedin_admin as adm
import pytest
from fake_linkedin import NOT_FOUND_TEXT, FakeLinkedIn

ADMIN_ID, OTHER_ID, VIEW_ID = "90001", "90002", "90003"
ZONE = "Asia/Kolkata"


@pytest.fixture
def site():
    s = FakeLinkedIn()
    s.tz = ZONE
    s.start()
    yield s
    s.stop()


class Client:
    """Plain HTTP with the fixture's session cookie (no redirect following)."""

    def __init__(self, site: FakeLinkedIn, signed_in: bool = True):
        self.site = site
        self.port = site._srv.server_address[1]
        self.li_at, self.jsession = site.new_session() if signed_in else (None, None)

    def call(self, method: str, path: str, body=None, headers: dict | None = None, cookie: bool = True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = dict(headers or {})
        if cookie and self.li_at:
            h["Cookie"] = f"li_at={self.li_at}"
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, dict(r.getheaders()), raw

    def get(self, path: str, **kw):
        status, headers, raw = self.call("GET", path, **kw)
        return status, headers, raw.decode("utf-8", "replace")

    def write(self, method: str, path: str, body=None, csrf: bool = True):
        h = {"content-type": "application/json"}
        if csrf:
            h["csrf-token"] = self.jsession
        status, _, raw = self.call(method, path, body, h)
        try:
            return status, json.loads(raw or b"null")
        except ValueError:
            return status, raw.decode()


@pytest.fixture
def client(site):
    return Client(site)


def local_slot(days: int = 10, hour: int = 10, minute: int = 0, zone: str = ZONE) -> tuple[str, str, datetime]:
    """A scheduler date and time `days` ahead in `zone` → ("MM/DD/YYYY", "h:mm AM", the instant)."""
    z = ZoneInfo(zone)
    d = datetime.now(z).date() + timedelta(days=days)
    at = datetime(d.year, d.month, d.day, hour, minute, tzinfo=z)
    return at.strftime("%m/%d/%Y"), f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}", at


def soon_slot(minutes: int, zone: str = ZONE) -> tuple[str, str]:
    at = datetime.now(ZoneInfo(zone)) + timedelta(minutes=minutes)
    at = at + timedelta(minutes=(15 - at.minute % 15) % 15)
    return at.strftime("%m/%d/%Y"), f"{at.hour % 12 or 12}:{at.minute:02d} {'AM' if at.hour < 12 else 'PM'}"


def schedule_body(text: str = "Hello from the test", days: int = 10, page: str = ADMIN_ID, **kw) -> dict:
    date, time_, _ = local_slot(days)
    return {"pageId": page, "text": text, "date": date, "time": time_, "author": "page", **kw}


def cfg_of(html_text: str) -> dict:
    m = re.search(r"var CFG = (\{.*?\});", html_text)
    assert m, "the page has no CFG"
    return json.loads(m.group(1))


def main_of(html_text: str) -> str:
    return html_text[html_text.index("<main"):html_text.index("</main>")]


def template_of(html_text: str, tid: str) -> str:
    start = html_text.index(f'<template id="{tid}">')
    return html_text[start:html_text.index("</template>", start)]


def list_ids(html_text: str, attr: str = "data-urn") -> list[str]:
    return re.findall(rf'{attr}="(urn:li:share:\d+)"', main_of(html_text))


SCHEDULED = f"/company/{ADMIN_ID}/admin/page-posts/scheduled/"
DASHBOARD = f"/company/{ADMIN_ID}/admin/dashboard/"


# ------------------------------------------------------------------ the admin redirect

@pytest.mark.parametrize("path, location", [
    ("/company/smalltech-test/admin/", f"/company/{ADMIN_ID}/admin/dashboard/"),     # slug → numeric id
    (f"/company/{ADMIN_ID}/admin/", f"/company/{ADMIN_ID}/admin/dashboard/"),         # id → the same page
    (f"/company/{ADMIN_ID}/admin", f"/company/{ADMIN_ID}/admin/dashboard/"),
    ("/company/smalltech-test/admin/page-posts/scheduled/", SCHEDULED),
    ("/company/viewonly/admin/", f"/company/{VIEW_ID}/admin/dashboard/"),            # an analyst: the admin view
    ("/company/othercorp/admin/", "/company/othercorp/"),                            # no role: the public page
    (f"/company/{OTHER_ID}/admin/", "/company/othercorp/"),
    ("/company/no-such-page/admin/", "/company/no-such-page/"),                      # unknown: the same answer
    ("/company/99999999/admin/", "/company/99999999/"),
    ("/company/microsoft/admin/", "/company/microsoft/"),                            # a Phase 3 company, not a page
])
def test_admin_redirect(client, path, location):
    status, headers, _ = client.get(path)
    assert status == 302 and headers["Location"] == location


def test_no_role_and_unknown_pages_land_off_the_admin_view(client):
    status, _, body = client.get("/company/othercorp/")
    assert status == 200 and "OtherCorp" in body and "/admin" not in main_of(body)
    assert "Start a post" not in body and 'aria-haspopup="menu"' not in body
    assert client.get(f"/company/{OTHER_ID}/")[1]["Location"] == "/company/othercorp/"
    status, _, body = client.get("/company/no-such-page/")
    assert status == 404 and adm._e(NOT_FOUND_TEXT) in body
    status, _, body = client.get("/company/microsoft/")              # Phase 3's company home is unchanged
    assert status == 200 and "Microsoft" in body


def test_signed_out_admin_view_goes_to_the_authwall(site):
    status, headers, _ = Client(site, signed_in=False).get(DASHBOARD)
    assert status == 302 and headers["Location"].startswith("/authwall?")


# ------------------------------------------------------------------ the admin view

def test_dashboard_layout_a_anchors(client):
    status, _, body = client.get(DASHBOARD)
    assert status == 200
    main = main_of(body)
    assert "<h1" not in body
    assert '<div class="o2ty5 _t1nm" data-testid="org-name">SmallTech Test</div>' in main
    assert 'data-testid="org-admin-create-post"' in main and ">Start a post</button>" in main
    assert re.search(r'href="[^"]*/company/smalltech-test/\?viewAsMember=true"', main)
    assert f'href="{client.site.base_url}/company/{ADMIN_ID}/admin/page-posts/scheduled/"' in main
    tpl = template_of(body, "fx-composer")
    assert 'role="dialog"' in tpl and 'contenteditable="true" role="textbox"' in tpl
    assert 'aria-label="Text editor for creating content"' in tpl and "ql-editor" in tpl
    assert '<span class="d9zh3">SmallTech Test</span>' in tpl                        # the identity: the page
    assert 'aria-label="Add media"' in tpl and 'aria-label="Schedule post"' in tpl
    assert 'aria-label="Date"' in tpl and 'aria-label="Time"' in tpl
    assert f'name="csrfToken" value="{client.jsession}"' in tpl                     # a planted token in the dialog
    assert ">Discard</button>" in template_of(body, "fx-discard")
    cfg = cfg_of(body)
    assert cfg["pageId"] == ADMIN_ID and cfg["layout"] == "a"
    assert not (cfg["identityPersonal"] or cfg["noScheduleButton"] or cfg["timeRejected"] or cfg["captchaOnComposer"])
    assert client.site.page_token in body and f'content="{client.jsession}"' in body   # the signed-in chrome


def test_dashboard_layout_b_has_only_later_alternatives(site, client):
    site.admin_layout = "b"
    _, _, body = client.get(DASHBOARD)
    main = main_of(body)
    assert "<h1" not in body and 'data-testid="org-name"' not in main
    assert re.search(r"<h2[^>]*>([^<]*)</h2>", main).group(1) == "SmallTech Test"   # the first h2 in main
    assert 'data-testid' not in main and "viewAsMember" not in main
    assert re.search(r'href="[^"]*/company/smalltech-test/">View as member', main)
    assert re.search(r'<button[^>]*aria-haspopup="menu"[^>]*>Create</button>', main)
    assert "Start a post</button>" not in main
    tpl = template_of(body, "fx-composer")
    assert 'contenteditable="true" role="textbox"' in tpl
    assert "Text editor" not in tpl and "ql-editor" not in tpl
    assert 'aria-label="Date"' not in tpl and "<label class=\"l8bq2\">Date<input" in tpl
    assert 'aria-label="Schedule post"' not in tpl and ">Schedule post</span>" in tpl


def test_analyst_sees_the_admin_view_without_a_create_control(client):
    _, _, body = client.get(f"/company/{VIEW_ID}/admin/dashboard/")
    main = main_of(body)
    assert "ViewOnly" in main
    assert "Start a post" not in body and 'aria-haspopup="menu"' not in main
    assert "create-post" not in main and "fx-composer" not in body
    assert not re.search(r"<button[^>]*>Create</button>", main)
    status, headers, _ = client.get(f"/company/{VIEW_ID}/admin/page-posts/scheduled/")
    assert status == 302 and headers["Location"] == f"/company/{VIEW_ID}/admin/dashboard/"


# ------------------------------------------------------------------ the scheduled list

def test_scheduled_list_seeded_rows_layout_a(site, client):
    _, _, body = client.get(SCHEDULED)
    posts = site.scheduled_posts(ADMIN_ID)
    assert len(posts) == 6
    assert list_ids(body) == [p["post_id"] for p in posts]                          # DOM order = the list's order
    main = main_of(body)
    assert 'aria-label="Scheduled posts"' in main and main.count('role="listitem"') == 6
    assert [p["media"] for p in posts] == ["image", "video", "link", "document", "none", "none"]
    assert 'img alt="image: post visual"' in main and "<video" in main and 'data-testid="document-carousel"' in main
    assert re.search(r'<article class="l5pv2"><a class="h2kd8" href="https://smalltech\.example/', main)
    assert main.count("Created by ") == 5 and [p["author"] for p in posts].count(None) == 1
    assert main.count('data-testid="scheduled-post-text"') == 6 and main.count('href="') >= 6
    assert main.count("/page-posts/scheduled/edit/?postUrn=urn%3Ali%3Ashare%3A") == 6
    long_post = posts[-1]
    assert len(long_post["text"]) > 500 and "\u2026see more</button>" in main
    head, tail = long_post["text"][:40], long_post["text"][-40:]
    assert adm._e(head) in main and adm._e(tail) in main and '<span class="r8ne4" hidden>' in main
    zone = ZoneInfo(ZONE)
    shown = re.findall(r"Scheduled for ([^<]+)</p>", main)
    assert shown[0] == adm.shown_time(datetime.fromisoformat(posts[0]["scheduled_at"].replace("Z", "+00:00")), zone)
    assert re.fullmatch(r"[A-Z][a-z]{2} \d{1,2} at \d{1,2}:\d{2} [AP]M", shown[1])   # the short form: no year
    assert all(re.fullmatch(r"[A-Z][a-z]{2}, [A-Z][a-z]{2} \d{1,2}, \d{4} at \d{1,2}:\d{2} [AP]M", s)
               for i, s in enumerate(shown) if i != 1)
    assert "No scheduled posts" not in main and "<h1" not in body


def test_scheduled_list_layout_b_same_rows_other_anchors(site, client):
    _, _, a = client.get(SCHEDULED)
    site.admin_layout = "b"
    _, _, b = client.get(SCHEDULED)
    main = main_of(b)
    assert list_ids(b, "componentkey") == list_ids(a) and "data-urn" not in main
    assert 'data-testid="scheduled-posts-list"' in main and 'role="listitem"' not in main
    assert 'aria-label="Scheduled posts"' not in main and "scheduled-post-text" not in main
    assert main.count('dir="ltr"') == 6
    assert 'data-testid="feed-image"' in main and 'data-testid="video-player"' in main
    assert 'iframe title="Document viewer"' in main and "<article" in main
    assert re.findall(r"Scheduled for ([^<]+)</p>", main) == re.findall(r"Scheduled for ([^<]+)</p>", main_of(a))


def test_rows_carry_the_pages_urn_ahead_of_the_posts(site, client):
    """Each row's author block holds the page's own URN before the post's (an id read from a row's first URN would
    be the page's); layout b's menu is LinkedIn's "Open control menu for post by …"."""
    for layout, attr in (("a", "data-urn"), ("b", "componentkey")):
        site.admin_layout = layout
        main = main_of(client.get(SCHEDULED)[2])
        rows = [r for r in re.findall(r"<li\b[^>]*>(.*?)</li>", main) if "Scheduled for" in r]
        assert len(rows) == 6
        for row in rows:
            urns = re.findall(rf'{attr}="(urn:li:[^"]+)"', row)
            assert urns[0] == f"urn:li:organization:{ADMIN_ID}" and urns[1].startswith("urn:li:share:"), urns
        labels = re.findall(r'aria-label="([^"]*)" aria-haspopup="menu"', main)
        want = "More actions" if layout == "a" else "Open control menu for post by SmallTech Test"
        assert labels == [want] * 6


def rows_of(html_text: str) -> list[tuple[str, str]]:
    """The scheduled list's rows → [(the li's opening tag, its body)]."""
    return [(m.group(1), m.group(2)) for m in re.finditer(r"(<li\b[^>]*>)(.*?)</li>", main_of(html_text), re.S)
            if "Scheduled for" in m.group(2)]


@pytest.mark.parametrize("layout, attr", [("a", "data-urn"), ("b", "componentkey")])
def test_row_key_shows_a_layout_key_in_place_of_the_post_urn(site, client, layout, attr):
    """`row_key` (every row) and a post's own `row_key` (one row): the holder shows the layout key, no post URN; the
    page's author block keeps its URN; the state (`scheduled_posts`) keeps the real ids."""
    site.admin_layout = layout
    ids = [p["post_id"] for p in site.scheduled_posts(ADMIN_ID)]
    site.scheduled[ADMIN_ID][2]["row_key"] = "auto-component-abc123"
    rows = rows_of(client.get(SCHEDULED)[2])
    assert len(rows) == 6
    for i, (_, body) in enumerate(rows):
        shown = re.findall(rf'{attr}="([^"]+)"', body)
        assert shown[0] == f"urn:li:organization:{ADMIN_ID}"
        assert shown[1] == ("auto-component-abc123" if i == 2 else ids[i]), shown
    site.row_key = "expandable-text-box"
    rows = rows_of(client.get(SCHEDULED)[2])
    assert [re.findall(rf'{attr}="([^"]+)"', body)[1] for _, body in rows] == \
        [("auto-component-abc123" if i == 2 else "expandable-text-box") for i in range(6)]
    assert not any(re.search(rf'{attr}="urn:li:share:', tag + body) for tag, body in rows)
    assert [p["post_id"] for p in site.scheduled_posts(ADMIN_ID)] == ids
    assert client.write("POST", "/__control/pages", {"row_key": None})[0] == 200 and site.row_key is None
    assert client.write("POST", "/__control/pages", {"row_key": 5})[0] == 400
    assert client.write("POST", "/__control/pages", {"row_key": "k"})[0] == 200 and site.row_key == "k"
    assert json.loads(client.get("/__control/admin")[2])["row_key"] == "k"


@pytest.mark.parametrize("layout, attr", [("a", "data-urn"), ("b", "componentkey")])
def test_urn_on_row_puts_the_post_urn_on_the_li(site, client, layout, attr):
    """`urn_on_row`: the row's own li carries the post URN and the inner holder none; the menu and Delete still find
    the post (the row's own URN is its holder); a post linking a LinkedIn post shows that link in its card."""
    site.admin_layout = layout
    ids = [p["post_id"] for p in site.scheduled_posts(ADMIN_ID)]
    foreign = "https://www.linkedin.com/feed/update/urn:li:activity:7777777/"
    urn = site.add_scheduled(ADMIN_ID, f"Coverage {foreign}", local_slot(12)[2], media="link", link=foreign)
    default = rows_of(client.get(SCHEDULED)[2])
    assert all(attr not in tag for tag, _ in default)                    # by default only a nested holder
    assert client.write("POST", "/__control/pages", {"urn_on_row": True})[0] == 200 and site.urn_on_row is True
    assert client.write("POST", "/__control/pages", {"urn_on_row": "yes"})[0] == 400
    rows = rows_of(client.get(SCHEDULED)[2])
    assert sorted(re.search(rf'{attr}="([^"]+)"', tag).group(1) for tag, _ in rows) == sorted(ids + [urn])
    for _, body in rows:
        assert re.findall(rf'{attr}="([^"]+)"', body) == [f"urn:li:organization:{ADMIN_ID}"]   # the holder: none
    [card] = [body for tag, body in rows if urn in tag]
    assert f'href="{foreign}"' in card
    assert json.loads(client.get("/__control/admin")[2])["urn_on_row"] is True
    site.reset()
    assert site.urn_on_row is False and site.row_key is None


def test_scheduled_list_empty_marker(site, client):
    site.scheduled[ADMIN_ID] = []
    _, _, body = client.get(SCHEDULED)
    assert "No scheduled posts" in body and list_ids(body) == []
    site.admin_layout = "b"
    _, _, body = client.get(SCHEDULED)
    assert "No scheduled posts" in body and list_ids(body, "componentkey") == []


def test_times_follow_the_fixture_zone(site, client):
    at = datetime(2027, 1, 4, 4, 30, tzinfo=timezone.utc)
    site.scheduled[ADMIN_ID] = []
    site.add_scheduled(ADMIN_ID, "Zone test", at)
    _, _, body = client.get(SCHEDULED)
    assert "Scheduled for Mon, Jan 4, 2027 at 10:00 AM" in body                      # Asia/Kolkata, +05:30
    site.tz = "America/New_York"
    _, _, body = client.get(SCHEDULED)
    assert "Scheduled for Sun, Jan 3, 2027 at 11:30 PM" in body
    assert site.scheduled_posts(ADMIN_ID)[0]["scheduled_at"] == "2027-01-04T04:30:00Z"
    with pytest.raises(ValueError):
        site.add_scheduled(ADMIN_ID, "naive", "2027-01-04T10:00:00")


# ------------------------------------------------------------------ schedule and delete calls

def test_schedule_then_delete_changes_the_state(site, client):
    before = len(site.scheduled_posts(ADMIN_ID))
    status, answer = client.write("POST", "/voyager/api/scheduled-posts", schedule_body("Line one\nLine two"))
    assert status == 201 and re.fullmatch(r"urn:li:share:7\d{18}", answer["urn"])
    _, _, at = local_slot(10)
    assert answer["scheduledAt"] == at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    posts = site.scheduled_posts(ADMIN_ID)
    mine = [p for p in posts if p["post_id"] == answer["urn"]]
    assert len(posts) == before + 1 and len(mine) == 1
    assert mine[0]["text"] == "Line one\nLine two" and mine[0]["author"] == adm.PERSON
    assert mine[0]["media"] == "none" and mine[0]["as_page"] is True and mine[0]["listed"] is True
    assert site.commits() == [{"kind": "schedule", "method": "POST", "page_id": ADMIN_ID, "post_id": answer["urn"],
                               "status": 201}]
    _, _, body = client.get(SCHEDULED)
    assert answer["urn"] in list_ids(body) and "Scheduled for " + adm.shown_time(at, ZoneInfo(ZONE)) in body
    # a link post and an image post
    status, link = client.write("POST", "/voyager/api/scheduled-posts",
                                schedule_body("Read this\n\nhttps://smalltech.example/x", days=11))
    status2, img = client.write("POST", "/voyager/api/scheduled-posts", schedule_body(
        "With a picture https://smalltech.example/y", days=12,
        image={"name": "test.png", "type": "image/png", "size": 100, "head": "89504e470d0a1a0a"}))
    assert (status, status2) == (201, 201)
    kinds = {p["post_id"]: (p["media"], p["link"]) for p in site.scheduled_posts(ADMIN_ID)}
    assert kinds[link["urn"]] == ("link", "https://smalltech.example/x") and kinds[img["urn"]] == ("image", None)
    # delete it
    path = "/voyager/api/scheduled-posts/" + quote(answer["urn"], safe="")
    status, gone = client.write("DELETE", path)
    assert status == 200 and gone == {"urn": answer["urn"], "deleted": True}
    assert answer["urn"] not in [p["post_id"] for p in site.scheduled_posts(ADMIN_ID)]
    _, _, body = client.get(SCHEDULED)
    assert answer["urn"] not in body
    status, _ = client.write("DELETE", path)                                         # already gone
    assert status == 404
    assert [(c["kind"], c["method"], c["status"]) for c in site.commits()] == [
        ("schedule", "POST", 201), ("schedule", "POST", 201), ("schedule", "POST", 201),
        ("delete", "DELETE", 200), ("delete", "DELETE", 404)]
    assert site.commits()[3]["page_id"] == ADMIN_ID and site.commits()[3]["post_id"] == answer["urn"]


@pytest.mark.parametrize("change, status, message", [
    ({"text": "   "}, 400, "needs text"),
    ({"text": "x" * 3001}, 400, "needs text"),
    ({"pageId": OTHER_ID}, 403, "can't post"),
    ({"pageId": VIEW_ID}, 403, "can't post"),
    ({"pageId": "99999999"}, 403, "can't post"),
    ({"date": "2027-01-04"}, 400, "valid time"),
    ({"time": "25:00 PM"}, 400, "valid time"),
])
def test_schedule_refusals_store_nothing(site, client, change, status, message):
    before = site.scheduled_posts(ADMIN_ID)
    got, answer = client.write("POST", "/voyager/api/scheduled-posts", {**schedule_body(), **change})
    assert got == status and message in answer["message"]
    assert site.scheduled_posts(ADMIN_ID) == before and site.commits()[-1]["status"] == status


def test_schedule_window_and_quarter_hours(site, client):
    soon_date, soon_time = soon_slot(30)
    got, answer = client.write("POST", "/voyager/api/scheduled-posts", schedule_body(date=soon_date, time=soon_time))
    assert got == 400 and answer["message"] == adm.ERR_SOON
    late_date, late_time, _ = local_slot(92)
    got, answer = client.write("POST", "/voyager/api/scheduled-posts", schedule_body(date=late_date, time=late_time))
    assert got == 400 and answer["message"] == adm.ERR_LATE
    date, _, _ = local_slot(10)
    got, answer = client.write("POST", "/voyager/api/scheduled-posts", schedule_body(date=date, time="10:07 AM"))
    assert got == 400 and answer["message"] == adm.ERR_TIME
    assert len(site.scheduled_posts(ADMIN_ID)) == 6 and len(site.commits()) == 3


def test_writes_need_the_session_and_the_csrf_header(site, client):
    got, answer = client.write("POST", "/voyager/api/scheduled-posts", schedule_body(), csrf=False)
    assert got == 403 and "CSRF" in answer["message"]
    out = Client(site, signed_in=False)
    status, _, _ = out.call("POST", "/voyager/api/scheduled-posts", json.dumps(schedule_body()).encode(),
                            {"content-type": "application/json"})
    assert status == 401
    urn = site.scheduled_posts(ADMIN_ID)[0]["post_id"]
    got, _ = client.write("DELETE", "/voyager/api/scheduled-posts/" + quote(urn, safe=""), csrf=False)
    assert got == 403
    assert len(site.scheduled_posts(ADMIN_ID)) == 6
    assert [c["status"] for c in site.commits()] == [403, 403]          # the signed-out call is not a commit


def test_delete_of_another_pages_post_is_refused(site, client):
    urn = site.scheduled_posts(OTHER_ID)[0]["post_id"]
    got, _ = client.write("DELETE", "/voyager/api/scheduled-posts/" + quote(urn, safe=""))
    assert got == 404 and len(site.scheduled_posts(OTHER_ID)) == 1


def test_publish_now_is_recorded(site, client):
    got, answer = client.write("POST", "/voyager/api/posts", {"pageId": ADMIN_ID, "text": "Now!", "author": "page"})
    assert got == 201 and answer["urn"].startswith("urn:li:share:7")
    assert site.published() == [{"page_id": ADMIN_ID, "text": "Now!", "media": "none"}]
    assert site.commits()[-1]["kind"] == "publish"


# ------------------------------------------------------------------ failure knobs

def test_fail_validation_and_clear(site):
    with pytest.raises(ValueError):
        site.fail("before_commit", "hidden")
    with pytest.raises(ValueError):
        site.fail("during", "hang")
    site.fail("after_commit", "hidden")
    site.fail("before_commit", "time_rejected")
    assert site.failing("hidden") and site.failing("time_rejected")
    site.fail()
    assert not site.failing("hidden") and not site.failing("time_rejected")


def test_fail_server_500_and_rate_limit(site, client):
    site.fail("after_commit", "server_500")
    got, answer = client.write("POST", "/voyager/api/scheduled-posts", schedule_body())
    assert got == 500 and answer["message"] == "Something went wrong"
    urn = site.scheduled_posts(ADMIN_ID)[0]["post_id"]
    path = "/voyager/api/scheduled-posts/" + quote(urn, safe="")
    assert client.write("DELETE", path)[0] == 500
    site.clear_fail()
    site.fail("after_commit", "rate_limit")
    assert client.write("POST", "/voyager/api/scheduled-posts", schedule_body())[0] == 429
    assert client.write("DELETE", path)[0] == 429
    assert len(site.scheduled_posts(ADMIN_ID)) == 6 and urn in list_ids(client.get(SCHEDULED)[2])
    assert [c["status"] for c in site.commits()] == [500, 500, 429, 429]


def test_fail_hidden(site, client):
    site.fail("after_commit", "hidden")
    got, answer = client.write("POST", "/voyager/api/scheduled-posts", schedule_body())
    assert got == 201
    stored = {p["post_id"]: p for p in site.scheduled_posts(ADMIN_ID)}
    assert stored[answer["urn"]]["listed"] is False
    assert answer["urn"] not in list_ids(client.get(SCHEDULED)[2])                 # verify cannot find it
    urn = site.scheduled_posts(ADMIN_ID)[0]["post_id"]
    got, _ = client.write("DELETE", "/voyager/api/scheduled-posts/" + quote(urn, safe=""))
    assert got == 200 and urn not in [p["post_id"] for p in site.scheduled_posts(ADMIN_ID)]
    assert urn in list_ids(client.get(SCHEDULED)[2])                               # still listed: verify fails


def test_fail_hang(site, client):
    site.fail("after_commit", "hang")
    site.hang_s = 1.5
    result = {}

    def call():
        result["answer"] = client.write("POST", "/voyager/api/scheduled-posts", schedule_body())
    t = threading.Thread(target=call)
    started = time.monotonic()
    t.start()
    deadline = time.monotonic() + 5
    while len(site.scheduled_posts(ADMIN_ID)) < 7 and time.monotonic() < deadline:
        time.sleep(0.05)
    new = [p for p in site.scheduled_posts(ADMIN_ID) if p["text"] == "Hello from the test"]
    assert len(new) == 1 and "answer" not in result                                 # stored, not answered
    assert site.commits()[-1]["status"] is None
    assert new[0]["post_id"] not in list_ids(client.get(SCHEDULED)[2])             # not listed while it hangs
    t.join(10)
    assert result["answer"][0] == 201 and time.monotonic() - started >= 1.4
    assert new[0]["post_id"] in list_ids(client.get(SCHEDULED)[2])


def test_fail_hang_is_released_by_stop():
    s = FakeLinkedIn().start()
    c = Client(s)
    s.fail("after_commit", "hang")                                                   # hang_s stays 60
    t = threading.Thread(target=lambda: c.write("POST", "/voyager/api/scheduled-posts", schedule_body()), daemon=True)
    t.start()
    deadline = time.monotonic() + 5
    while not s.commits() and time.monotonic() < deadline:
        time.sleep(0.05)
    started = time.monotonic()
    s.stop()
    t.join(5)
    assert time.monotonic() - started < 5


def test_before_commit_knobs_reach_the_page(site, client):
    site.fail("before_commit", "identity_personal")
    site.fail("before_commit", "no_schedule_button")
    site.fail("before_commit", "time_rejected")
    _, _, body = client.get(DASHBOARD)
    cfg = cfg_of(body)
    assert cfg["identityPersonal"] and cfg["noScheduleButton"] and cfg["timeRejected"]
    tpl = template_of(body, "fx-composer")
    assert f'<span class="d9zh3">{adm.PERSON}</span>' in tpl and "SmallTech Test" not in tpl
    got, answer = client.write("POST", "/voyager/api/scheduled-posts", schedule_body())   # the server agrees
    assert got == 400 and answer["message"] == adm.ERR_SOON


def test_fail_over_http(site, client):
    status, answer = client.write("POST", "/__control/fail", {"stage": "after_commit", "kind": "hidden"})
    assert status == 200 and answer["fail"] == ["hidden"]
    assert client.write("POST", "/__control/fail", {"stage": "after_commit", "kind": "nope"})[0] == 400
    assert client.write("POST", "/__control/fail", {"off": True})[1]["fail"] == []


# ------------------------------------------------------------------ safety pages on the admin pages

def test_captcha_on_composer(site, client):
    site.safety("captcha_on_composer")
    _, _, body = client.get(DASHBOARD)
    assert cfg_of(body)["captchaOnComposer"] is True and 'iframe title="captcha"' not in body
    site.reset()
    assert cfg_of(client.get(DASHBOARD)[2])["captchaOnComposer"] is False


def test_phase3_safety_pages_hit_the_admin_pages(site, client):
    site.safety("captcha")
    _, _, body = client.get(SCHEDULED)
    assert 'iframe title="captcha"' in body
    site.reset()
    site.safety("checkpoint")
    status, headers, _ = client.get(DASHBOARD)
    assert status == 302 and "/checkpoint/challenge/" in headers["Location"]
    status, headers, _ = client.call("POST", "/voyager/api/scheduled-posts", json.dumps(schedule_body()).encode(),
                                     {"csrf-token": client.jsession})
    assert status == 302 and "/checkpoint/" in headers["Location"]
    site.reset()
    site.safety("rate_limit")
    assert client.write("POST", "/voyager/api/scheduled-posts", schedule_body())[0] == 429
    assert len(site.scheduled_posts(ADMIN_ID)) == 6


# ------------------------------------------------------------------ assets

@pytest.mark.parametrize("path, ctype, check", [
    ("/__assets/test.png", "image/png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n") and 50 < len(b) < 5000),
    ("/__assets/not-image.txt", "text/plain; charset=utf-8", lambda b: b == b"this is not an image\n"),
    ("/__assets/fake.png", "image/png", lambda b: b.startswith(b"<!DOCTYPE html>")),
    ("/__assets/big.png", "image/png", lambda b: b.startswith(b"\x89PNG") and len(b) == 6 * 1024 * 1024),
])
def test_assets_need_no_session(site, path, ctype, check):
    c = Client(site, signed_in=False)
    status, headers, raw = c.call("GET", path, cookie=False)
    assert status == 200 and headers["Content-Type"] == ctype and check(raw)
    assert int(headers["Content-Length"]) == len(raw)
    status, headers, raw = c.call("HEAD", path, cookie=False)
    assert status == 200 and raw == b"" and int(headers["Content-Length"]) > 0


def test_test_png_is_a_real_png():
    import struct
    import zlib
    b = adm.TEST_PNG
    assert b[12:16] == b"IHDR" and struct.unpack(">II", b[16:24]) == (16, 16)
    idat_len = struct.unpack(">I", b[33:37])[0]
    assert len(zlib.decompress(b[41:41 + idat_len])) == 16 * (1 + 16 * 3)


def test_unknown_asset_is_404(site):
    assert Client(site, signed_in=False).call("GET", "/__assets/nope.png", cookie=False)[0] == 404


# ------------------------------------------------------------------ the feed's pages

def test_feed_rail_and_me_menu(site, client):
    _, _, body = client.get("/feed/")
    aside = body[body.index("<aside"):body.index("</aside>")]
    links = re.findall(r'<a class="h2kd8 _r7pa" href="([^"]+)">.*?<span class="d9zh3">([^<]+)</span></a>', aside)
    base = site.base_url
    assert links == [(f"{base}/company/{ADMIN_ID}/admin/dashboard/", "SmallTech Test"),
                     (f"{base}/company/{VIEW_ID}/admin/dashboard/", "ViewOnly")]   # no role: not listed
    assert f'{base}/company/microsoft/' in aside                                    # a followed page, no /admin
    assert "Start a post" in main_of(body)                                          # the Phase 2 feed is kept
    site.admin_rail = False
    _, _, body = client.get("/feed/")
    aside = body[body.index("<aside"):body.index("</aside>")]
    assert "/admin" not in aside
    script = body[body.index("var MENU = "):]
    assert f"/company/{ADMIN_ID}/admin/dashboard/" in script and 'role=\\"menu\\"' in script


# ------------------------------------------------------------------ controls and reset

def test_control_pages_and_reads(site, client):
    spec = {"pages": {"90001": {"slug": "smalltech-test", "name": "SmallTech Test", "role": "super_admin"},
                      "90009": {"slug": "newco", "name": "NewCo", "role": "content_admin"}},
            "scheduled": {"90009": [{"text": "NewCo post", "scheduled_at": "2027-02-01T05:30:00Z", "media": "video"}]},
            "admin_layout": "b", "admin_rail": False, "tz": "America/New_York", "hang_s": 2}
    assert client.write("POST", "/__control/pages", spec)[0] == 200
    assert (site.admin_layout, site.admin_rail, site.tz, site.hang_s) == ("b", False, "America/New_York", 2)
    assert set(site.pages) == {"90001", "90009"}
    assert client.get("/company/newco/admin/")[1]["Location"] == "/company/90009/admin/dashboard/"
    status, _, raw = client.get("/__control/scheduled?page_id=90009")
    rows = json.loads(raw)
    assert status == 200 and [(r["text"], r["media"], r["scheduled_at"]) for r in rows] == [
        ("NewCo post", "video", "2027-02-01T05:30:00Z")]
    for bad in ({"admin_layout": "c"}, {"tz": "Mars/Base"}, {"pages": {"x": {"name": "X", "role": None}}},
                {"pages": {"1": {"name": "X", "role": "owner"}}}, {"hang_s": "slow"}, {"admin_rail": "yes"}):
        assert client.write("POST", "/__control/pages", bad)[0] == 400, bad
    client.write("POST", "/voyager/api/scheduled-posts", schedule_body(page="90009"))
    assert json.loads(client.get("/__control/commits")[2])[0]["page_id"] == "90009"
    state = json.loads(client.get("/__control/admin")[2])
    assert state["admin_layout"] == "b" and len(state["commits"]) == 1 and "90009" in state["scheduled"]


def test_compose_records(site, client):
    for ev in ({"event": "discard", "page_id": ADMIN_ID, "text": "draft text"},
               {"event": "discard_empty", "page_id": ADMIN_ID, "text": ""},
               {"event": "cancel_delete", "page_id": ADMIN_ID, "text": ""},
               {"event": "draft", "page_id": ADMIN_ID, "text": "keep me"}):
        assert client.call("POST", "/__control/record/compose", json.dumps(ev).encode())[0] == 204
    assert [d["via"] for d in site.discards()] == ["discard", "empty", "cancel_delete"]
    assert site.drafts() == [{"page_id": ADMIN_ID, "text": "keep me"}]
    assert json.loads(client.get("/__control/discards")[2])[0]["text"] == "draft text"


def test_reset_restores_the_defaults(site, client):
    seeded = [p["text"] for p in site.scheduled_posts(ADMIN_ID)]
    client.write("POST", "/voyager/api/scheduled-posts", schedule_body())
    site.pages[ADMIN_ID]["role"] = "analyst"
    site.scheduled[ADMIN_ID] = []
    site.admin_layout, site.admin_rail, site.tz, site.hang_s = "b", False, "UTC", 1
    site.fail("after_commit", "hang")
    site.safety("captcha_on_composer")
    client.call("POST", "/__control/record/compose", json.dumps({"event": "draft", "page_id": ADMIN_ID}).encode())
    assert client.call("POST", "/__control/reset", b"")[0] == 200
    assert site.pages == adm.DEFAULT_PAGES and site.pages is not adm.DEFAULT_PAGES
    assert (site.admin_layout, site.admin_rail, site.hang_s) == ("a", True, adm.HANG_S)
    assert site.tz == adm.machine_zone_name()
    assert [p["text"] for p in site.scheduled_posts(ADMIN_ID)] == seeded
    assert site.commits() == [] and site.drafts() == [] and site.discards() == [] and not site.failing("hang")
    assert not site._live("captcha_on_composer")
    assert site.li_at == client.li_at and client.get(DASHBOARD)[0] == 200            # the session is kept


def test_shown_time_and_parse_local():
    z = ZoneInfo("Asia/Kolkata")
    at = datetime(2026, 12, 28, 4, 30, tzinfo=timezone.utc)
    assert adm.shown_time(at, z) == "Mon, Dec 28, 2026 at 10:00 AM"
    assert adm.shown_time(at, z, "short") == "Dec 28 at 10:00 AM"
    assert adm.parse_local("12/28/2026", "10:00 AM", z) == at
    assert adm.parse_local("12/28/2026", "12:15 AM", z).hour == 0
    assert adm.parse_local("12/28/2026", "12:15 PM", z).hour == 12
    for d, t in (("2026-12-28", "10:00 AM"), ("02/30/2027", "10:00 AM"), ("12/28/2026", "13:00 PM"),
                 ("12/28/2026", "10:00")):
        assert adm.parse_local(d, t, z) is None


# ------------------------------------------------------------------ browser: the page scripts

def _browser_ctx(site, playwright):
    li_at, _ = site.new_session()
    browser = playwright.chromium.launch(headless=True)
    ctx = browser.new_context(timezone_id=site.tz, locale="en-US")
    ctx.add_cookies([{"name": "li_at", "value": li_at, "url": site.base_url}])
    ctx.route(re.compile(r"^(?!http://127\.0\.0\.1).*"), lambda route: route.abort())   # nothing but the fixture
    return browser, ctx


@pytest.fixture
def page(site):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as pw:
        browser, ctx = _browser_ctx(site, pw)
        pg = ctx.new_page()
        pg.set_default_timeout(8000)
        yield pg
        ctx.close()
        browser.close()


def _type(pg, locator, text: str) -> None:
    locator.click()
    pg.keyboard.press("ControlOrMeta+A")
    pg.keyboard.press("Delete")
    pg.keyboard.type(text, delay=5)


def _set_time(pg, dialog, date: str, time_: str, layout: str = "a") -> None:
    date_in = dialog.get_by_label("Date", exact=True)
    time_in = dialog.get_by_label("Time", exact=True)
    _type(pg, date_in, date)
    _type(pg, time_in, time_)
    pg.keyboard.press("Enter")


def _open_composer(pg, site, layout: str = "a"):
    pg.goto(f"{site.base_url}/company/smalltech-test/admin/")
    assert re.search(rf"/company/{ADMIN_ID}/admin/dashboard/$", pg.url)
    if layout == "a":
        pg.get_by_role("button", name="Start a post").click()
    else:
        pg.get_by_role("button", name="Create", exact=True).click()
        pg.get_by_role("menuitem", name="Start a post").click()
    dialog = pg.locator("[role='dialog']")
    dialog.locator("[contenteditable='true'][role='textbox']").wait_for()
    return dialog


@pytest.mark.browser
def test_browser_schedule_with_mention_link_and_image(site, page, tmp_path):
    pg = page
    dialog = _open_composer(pg, site)
    assert "SmallTech Test" in dialog.inner_text()
    box = dialog.get_by_role("textbox", name="Text editor for creating content")
    box.click()
    pg.keyboard.type("Thanks @mention", delay=5)
    lb = pg.locator("[role='listbox']")
    lb.wait_for()
    pg.keyboard.press("Escape")                                                     # dismissed: nothing picked
    assert lb.count() == 0 and pg.locator("[role='alertdialog']").count() == 0
    pg.keyboard.press("Enter")
    pg.keyboard.type("Second line", delay=5)
    pg.keyboard.press("Enter")
    pg.keyboard.press("Enter")
    pg.keyboard.type("https://smalltech.example/launch", delay=5)
    assert " ".join(box.inner_text().split()) == "Thanks @mention Second line https://smalltech.example/launch"
    dialog.locator("article a[href='https://smalltech.example/launch']").wait_for()   # the link preview
    # attach an image
    png = tmp_path / "test.png"
    png.write_bytes(adm.TEST_PNG)
    dialog.get_by_role("button", name="Add media").click()
    dialog.locator("input[type='file']").set_input_files(str(png))
    dialog.locator("[data-testid='media-preview'] img").wait_for()
    dialog.get_by_role("button", name="Next").click()
    dialog.locator("[data-testid='share-media'] img[alt='Attached image']").wait_for()
    assert dialog.locator("article").count() == 0                                   # an image wins over the link
    # the scheduler
    date, time_, at = local_slot(10, 10, 0)
    dialog.get_by_role("button", name="Schedule post").click()
    _set_time(pg, dialog, date, time_)
    assert dialog.locator("[role='alert']:visible").count() == 0
    assert dialog.get_by_role("button", name="Post", exact=True).count() == 0     # the composer view is hidden
    dialog.get_by_role("button", name="Next").click()
    line = dialog.get_by_text("Scheduled for")
    line.wait_for()
    assert line.inner_text() == "Scheduled for " + adm.shown_time(at, ZoneInfo(ZONE))
    assert site.commits() == []
    dialog.get_by_role("button", name="Schedule", exact=True).click()
    pg.get_by_role("status").filter(has_text="scheduled").wait_for()
    assert pg.locator("[role='dialog']").count() == 0
    [c] = site.commits()
    assert c["kind"] == "schedule" and c["status"] == 201
    post = next(p for p in site.scheduled_posts(ADMIN_ID) if p["post_id"] == c["post_id"])
    assert post["text"] == "Thanks @mention\nSecond line\n\nhttps://smalltech.example/launch"
    assert post["media"] == "image" and post["image"]["type"] == "image/png" and post["image"]["head"] == "89504e470d0a1a0a"
    assert post["scheduled_at"] == at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") and post["as_page"]
    # the scheduled list shows it, the text whole
    pg.goto(site.base_url + SCHEDULED)
    row = pg.locator(f"[data-urn='{c['post_id']}']")
    assert row.locator("[data-testid='scheduled-post-text']").inner_text() == post["text"]
    assert row.locator("img[alt*='image' i]").count() == 1
    site.wait_quiet()
    kinds = [k["kind"] for k in site.clicks()]
    assert "open_composer" in kinds and kinds.count("commit_schedule") == 1 and "mention_picked" not in kinds
    assert site.discards() == [] and site.drafts() == []


@pytest.mark.browser
def test_browser_mention_picked_on_enter(site, page):
    pg = page
    dialog = _open_composer(pg, site)
    dialog.locator("[role='textbox']").click()
    pg.keyboard.type("Hi @ment", delay=5)
    pg.locator("[role='listbox']").wait_for()
    pg.keyboard.press("Enter")
    assert pg.locator("[role='listbox']").count() == 0
    assert dialog.locator("[role='textbox']").inner_text().strip() == "Hi @" + adm.MENTION
    site.wait_quiet()
    assert [k["kind"] for k in site.clicks()].count("mention_picked") == 1


@pytest.mark.browser
def test_browser_scheduler_errors_and_time_rejected(site, page):
    pg = page
    dialog = _open_composer(pg, site)
    dialog.locator("[role='textbox']").click()
    pg.keyboard.type("Timing test", delay=5)
    dialog.get_by_role("button", name="Schedule post").click()
    alerts = dialog.locator("[role='alert']:visible")
    assert alerts.count() == 0                                                      # the defaults are valid
    _set_time(pg, dialog, *soon_slot(30))
    assert adm.ERR_SOON in alerts.all_inner_texts()
    assert dialog.get_by_role("button", name="Next").is_disabled()
    date, time_, _ = local_slot(95)
    _set_time(pg, dialog, date, time_)
    assert alerts.all_inner_texts() == [adm.ERR_LATE]
    date, _, _ = local_slot(10)
    _set_time(pg, dialog, date, "10:07 AM")
    assert alerts.all_inner_texts() == [adm.ERR_TIME]
    _set_time(pg, dialog, *local_slot(10)[:2])
    assert alerts.count() == 0 and dialog.get_by_role("button", name="Next").is_enabled()
    site.fail("before_commit", "time_rejected")
    dialog = _open_composer(pg, site)
    dialog.locator("[role='textbox']").click()
    pg.keyboard.type("Timing test", delay=5)
    dialog.get_by_role("button", name="Schedule post").click()
    _set_time(pg, dialog, *local_slot(10)[:2])
    assert adm.ERR_SOON in dialog.locator("[role='alert']:visible").all_inner_texts()
    dialog.get_by_role("button", name="Next").click(force=True)
    assert dialog.get_by_text("Scheduled for").count() == 0 and site.commits() == []


@pytest.mark.browser
def test_browser_discard_and_draft(site, page):
    pg = page
    dialog = _open_composer(pg, site)
    dialog.locator("[role='textbox']").click()
    pg.keyboard.type("Never posted", delay=5)
    pg.keyboard.press("Escape")
    confirm = pg.get_by_role("alertdialog")
    confirm.get_by_text("Discard post?").wait_for()
    confirm.get_by_role("button", name="Discard", exact=True).click()
    assert pg.locator("[role='dialog']").count() == 0 and pg.locator("[role='alertdialog']").count() == 0
    dialog = _open_composer(pg, site)
    dialog.locator("[role='textbox']").click()
    pg.keyboard.type("Keep this", delay=5)
    dialog.get_by_role("button", name="Dismiss").click()
    pg.get_by_role("alertdialog").get_by_role("button", name="Save as draft").click()
    _open_composer(pg, site)
    pg.get_by_role("button", name="Dismiss").click()                               # empty: closes at once
    assert pg.locator("[role='alertdialog']").count() == 0
    site.wait_quiet()
    assert [(d["via"], d["text"]) for d in site.discards()] == [("discard", "Never posted"), ("empty", "")]
    assert site.drafts() == [{"page_id": ADMIN_ID, "text": "Keep this"}] and site.commits() == []
    assert [k["kind"] for k in site.clicks()].count("discard") == 1


@pytest.mark.browser
def test_browser_layout_b_create_menu_and_label_fields(site, page):
    site.admin_layout = "b"
    pg = page
    dialog = _open_composer(pg, site, layout="b")
    assert dialog.locator("[aria-label*='Text editor' i]").count() == 0
    dialog.locator("[contenteditable='true'][role='textbox']").click()
    pg.keyboard.type("Layout b post", delay=5)
    dialog.get_by_role("button", name="Schedule post").click()
    date, time_, at = local_slot(20, 15, 45)
    _set_time(pg, dialog, date, time_, layout="b")
    dialog.get_by_role("button", name="Next").click()
    dialog.get_by_text("Scheduled for").wait_for()
    dialog.get_by_role("button", name="Schedule", exact=True).click()
    pg.get_by_role("status").filter(has_text="scheduled").wait_for()
    [c] = site.commits()
    pg.goto(site.base_url + SCHEDULED)
    row = pg.locator(f"[componentkey='{c['post_id']}']")
    assert row.locator("[dir='ltr']").inner_text() == "Layout b post"
    assert "Scheduled for " + adm.shown_time(at, ZoneInfo(ZONE)) in row.inner_text()


@pytest.mark.browser
def test_browser_composer_knobs(site, page):
    pg = page
    site.fail("before_commit", "identity_personal")
    site.safety("captcha_on_composer")
    dialog = _open_composer(pg, site)
    assert "SmallTech Test" not in dialog.inner_text() and adm.PERSON in dialog.inner_text()
    assert dialog.locator("iframe[src*='captcha']").count() == 1
    site.reset()
    site.tz = ZONE
    site.fail("before_commit", "no_schedule_button")
    dialog = _open_composer(pg, site)
    dialog.locator("[role='textbox']").click()
    pg.keyboard.type("No button", delay=5)
    dialog.get_by_role("button", name="Schedule post").click()
    _set_time(pg, dialog, *local_slot(10)[:2])
    dialog.get_by_role("button", name="Next").click()
    dialog.get_by_text("Scheduled for").wait_for()
    assert dialog.get_by_role("button", name="Schedule", exact=True).count() == 0
    assert dialog.get_by_role("button", name="Post", exact=True).count() == 0


@pytest.mark.browser
def test_browser_server_500_after_commit(site, page):
    pg = page
    site.fail("after_commit", "server_500")
    dialog = _open_composer(pg, site)
    dialog.locator("[role='textbox']").click()
    pg.keyboard.type("Will fail", delay=5)
    dialog.get_by_role("button", name="Schedule post").click()
    _set_time(pg, dialog, *local_slot(10)[:2])
    dialog.get_by_role("button", name="Next").click()
    dialog.get_by_role("button", name="Schedule", exact=True).click()
    dialog.get_by_text("Something went wrong").wait_for()
    assert [c["status"] for c in site.commits()] == [500] and len(site.scheduled_posts(ADMIN_ID)) == 6


@pytest.mark.browser
def test_browser_see_more_and_delete(site, page):
    pg = page
    pg.goto(site.base_url + SCHEDULED)
    posts = site.scheduled_posts(ADMIN_ID)
    rows = pg.locator("[aria-label*='Scheduled posts' i] [role='listitem']")
    assert rows.count() == 6
    long_row = pg.locator(f"[data-urn='{posts[-1]['post_id']}']")
    assert long_row.inner_text().count("\u2026see more") == 1
    pg.get_by_role("button", name="see more").click()
    assert long_row.locator("[data-testid='scheduled-post-text']").inner_text() == posts[-1]["text"]
    target = posts[0]["post_id"]
    menu_btn = pg.locator(f"[data-urn='{target}'] button[aria-label*='more' i]")
    assert menu_btn.count() == 1
    menu_btn.click()
    pg.get_by_role("menuitem", name="Delete").click()
    confirm = pg.locator("[role='alertdialog'], [role='dialog']").filter(has_text="Delete")
    confirm.wait_for()
    confirm.get_by_role("button", name="Cancel").click()                           # a dry run's discard
    assert pg.locator("[role='alertdialog']").count() == 0 and site.commits() == []
    menu_btn.click()
    pg.get_by_role("menuitem", name="Delete").click()
    confirm.get_by_role("button", name="Delete", exact=True).click()
    pg.get_by_role("status").filter(has_text="deleted").wait_for()
    assert pg.locator(f"[data-urn='{target}']").count() == 0
    assert target not in [p["post_id"] for p in site.scheduled_posts(ADMIN_ID)]
    assert [(c["kind"], c["post_id"], c["status"]) for c in site.commits()] == [("delete", target, 200)]
    site.wait_quiet()
    kinds = [k["kind"] for k in site.clicks()]
    assert kinds.count("commit_delete") == 1 and kinds.count("discard") == 1 and "see_more" in kinds
    assert [d["via"] for d in site.discards()] == ["cancel_delete"]
    pg.reload()
    assert pg.locator(f"[data-urn='{target}']").count() == 0 and rows.count() == 5


@pytest.mark.browser
def test_browser_me_menu_lists_the_pages(site, page):
    site.admin_rail = False
    pg = page
    pg.goto(site.base_url + "/feed/")
    assert pg.locator("aside a[href*='/company/'][href*='/admin']").count() == 0
    pg.get_by_role("button", name="Me").click()
    menu = pg.locator("[role='menu']")
    links = menu.locator("a[href*='/company/'][href*='/admin']")
    assert links.all_inner_texts() == ["SmallTech Test", "ViewOnly"]
    site.admin_rail = True
    pg.goto(site.base_url + "/feed/")
    assert pg.locator("aside a[href*='/company/'][href*='/admin']").all_inner_texts() == ["SmallTech Test", "ViewOnly"]
