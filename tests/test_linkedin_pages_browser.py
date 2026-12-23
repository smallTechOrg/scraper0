"""The Phase 5 LinkedIn company-page plans in a real browser (spec/local-runner.md P5.1, P5.11, P5.14; roadmap
Phase 5 slice L): headless Chromium, the runner's `LocalBrowser` on a temporary profile with `pace_scale` 0.01, `tz`
set to the fixture's zone, `allow` denying every address and the synthetic tests/fake_linkedin.py as the only
`allow_hosts` entry (the image download included), so no public address is reachable. Never LinkedIn.

Covers: `list_admin_pages` (the rail, then the Me menu); `list_scheduled_posts` by slug and by id (each media kind,
the row without an author, the long text whole, `scheduled_at` with the offset), on an empty page and in the second
layout; `not_page_admin` for a page with no role and for an analyst (nothing clicked); `schedule_post` with a mention
and a newline, with a link, with an image (and refused for a text file, a fake PNG and a 6 MB PNG); every failure
before the commit (identity, the scheduler's refusal, no Schedule button, a captcha in the composer) with nothing
committed; every failure after it with `committed`; a post linking another LinkedIn post (the row's own id
read, never the link's; with the id only nested, no id and nothing deleted); a dry run of each write; `delete_scheduled_post` and its
idempotent repeat; no fixture token in anything the runner returns; and the journey through the app."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pytest
from fake_linkedin import FakeLinkedIn
from fake_linkedin_admin import LONG_TEXT, PERSON

from scraper0 import site_plans
from scraper0.agent import store
from scraper0.agent import cli as agent_cli
from scraper0.agent.browser import LocalBrowser, RenderError
from scraper0.core import action_plans as ap

pytestmark = pytest.mark.browser

SITE = "linkedin-com"
FOUR = ("list_admin_pages", "list_scheduled_posts", "schedule_post", "delete_scheduled_post")
PACE_SCALE = 0.01
TZ = "America/New_York"            # not the machine's zone in CI or here: the conversion is really exercised
SMALLTECH = {"page_id": "90001", "slug": "smalltech-test", "name": "SmallTech Test"}
COMMIT_CLICKS = ("commit_schedule", "commit_delete", "commit_publish")


def load(name: str) -> dict:
    return site_plans.load(SITE, name)


def norm(text: str | None) -> str:
    return " ".join((text or "").split())


def leaks(li: FakeLinkedIn, blob) -> list[str]:
    text = blob if isinstance(blob, str) else json.dumps(blob, default=str)
    return [v for v in li.token_values() if v in text]


def ahead(days: int = 10, hour: int | None = None) -> str:
    """A quarter-hour instant `days` ahead, as UTC `Z`."""
    t = (datetime.now(timezone.utc) + timedelta(days=days)).replace(second=0, microsecond=0)
    if hour is not None:
        t = t.replace(hour=hour, minute=0)
    t = t.replace(minute=t.minute - t.minute % 15)
    return t.strftime("%Y-%m-%dT%H:%M:00Z")


def instant(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


# ------------------------------------------------------------------ fixtures (one browser for the module)

@pytest.fixture(scope="module")
def module_env(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv(store.HOME_ENV, str(tmp_path_factory.mktemp("agent-home-env")))
    mp.delenv(agent_cli.SERVER_ENV, raising=False)
    yield
    mp.undo()


@pytest.fixture(scope="module")
def site(module_env):
    li = FakeLinkedIn(autologin=True).start()
    yield li
    li.stop()


@pytest.fixture(scope="module")
def browser(site, tmp_path_factory):
    b = LocalBrowser(tmp_path_factory.mktemp("profile"), browser="chromium", headless=True,
                     allow_hosts=(site.host,), allow=lambda _url: False, pace_scale=PACE_SCALE, tz=TZ)
    assert b.sign_in(ap.sign_in_descriptor(load("list_admin_pages"), site.base_url), timeout_s=30, poll_s=0.2)
    yield b
    b.close()


@pytest.fixture
def li(site):
    site.reset()
    site.tz = TZ
    yield site
    site.reset()


class Commits:
    """The commit handshake as a test plays it: counts the calls; `refuse` raises (nothing may be clicked)."""

    def __init__(self, refuse: bool = False):
        self.calls, self.refuse = 0, refuse

    def __call__(self) -> None:
        self.calls += 1
        if self.refuse:
            raise ap.LocalStop("commit_unconfirmed", "the server did not confirm the commit step; nothing was clicked")


def run(browser: LocalBrowser, li: FakeLinkedIn, name: str, write: dict | None = None, timeout_s: float = 300,
        **raw):
    plan = load(name)
    data, _ = ap.check_inputs(plan, raw, None)
    if plan["mode"] == "write" and write is None:
        write = {"dry_run": False, "on_commit": Commits()}
    return browser.run_plan(plan, data, li.base_url, timeout_s=timeout_s, write=write)


def fails(browser: LocalBrowser, li: FakeLinkedIn, name: str, write: dict | None = None, **raw) -> RenderError:
    with pytest.raises(RenderError) as e:
        run(browser, li, name, write=write, **raw)
    return e.value


def kinds(li: FakeLinkedIn) -> list[str]:
    li.wait_quiet()
    return [c["kind"] for c in li.clicks()]


def schedule(browser, li, text: str, when: str | None = None, commits: Commits | None = None, **extra):
    commits = commits or Commits()
    out = run(browser, li, "schedule_post", write={"dry_run": False, "on_commit": commits}, page="smalltech-test",
              text=text, scheduled_at=when or ahead(), **extra)
    return out, commits


# ------------------------------------------------------------------ list_admin_pages

def test_list_admin_pages_from_the_rail_then_the_me_menu(li, browser):
    want = [{"page_id": pid, "slug": None, "name": p["name"],
             "admin_url": f"{li.base_url}/company/{pid}/admin/dashboard/"}
            for pid, p in li.pages.items() if p["role"]]
    out = run(browser, li, "list_admin_pages").output
    assert out["pages"] == want and out["count"] == 2 and out["page_loads"] == 1
    assert [p["name"] for p in out["pages"]] == ["SmallTech Test", "ViewOnly"]

    li.admin_rail = False
    out = run(browser, li, "list_admin_pages").output
    assert out["pages"] == want and out["count"] == 2 and out["page_loads"] == 1
    assert not set(kinds(li)) & set(COMMIT_CLICKS)
    assert leaks(li, out) == []


def test_list_admin_pages_with_no_page_is_an_empty_list(li, browser):
    li.pages = {"90002": {"slug": "othercorp", "name": "OtherCorp", "role": None}}
    out = run(browser, li, "list_admin_pages").output
    assert out["pages"] == [] and out["count"] == 0 and out["page_loads"] == 1


# ------------------------------------------------------------------ list_scheduled_posts

def check_listed(out: dict, li: FakeLinkedIn) -> None:
    stored = [p for p in li.scheduled_posts("90001") if p["listed"]]
    posts = out["posts"]
    assert out["page"] == SMALLTECH
    assert out["count"] == len(posts) == len(stored) == 6
    assert out["runner_utc_offset"] == "-05:00"
    assert [p["post_id"] for p in posts] == [p["post_id"] for p in stored]
    for got, want in zip(posts, stored):
        assert norm(got["text"]) == norm(want["text"]), got["post_id"]
        assert "see more" not in got["text"]
        assert got["author"] == want["author"]
        assert got["media"] == want["media"]
        assert got["scheduled_at"].endswith("-05:00")
        assert instant(got["scheduled_at"]) == instant(want["scheduled_at"])
        assert got["scheduled_text"].startswith("Scheduled for ")
        # the edit link whole, its per-post query kept (`url: true` dropped it: every row had the same edit_url)
        assert got["edit_url"] == \
            f"{li.base_url}/company/90001/admin/page-posts/scheduled/edit/?postUrn={quote(got['post_id'], safe='')}"
    assert len({p["edit_url"] for p in posts}) == len(posts)
    assert {p["media"] for p in posts} == {"image", "video", "link", "document", "none"}
    assert [p["author"] for p in posts].count(None) == 1
    assert norm(next(p["text"] for p in posts if p["text"].startswith("Three things"))) == norm(LONG_TEXT)


def test_list_scheduled_posts_by_slug_and_by_id(li, browser):
    by_slug = run(browser, li, "list_scheduled_posts", page="smalltech-test")
    check_listed(by_slug.output, li)
    assert by_slug.output["page_loads"] == 2 and by_slug.usage["page_loads"] == 2
    assert kinds(li) == ["see_more"]                        # only the long post's toggle was clicked
    by_id = run(browser, li, "list_scheduled_posts", page="https://www.linkedin.com/company/90001/admin/dashboard/")
    assert by_id.output == by_slug.output
    assert run(browser, li, "list_scheduled_posts", page="90001").output == by_slug.output
    assert leaks(li, by_slug.output) == []


def test_list_scheduled_posts_max_posts(li, browser):
    out = run(browser, li, "list_scheduled_posts", page="smalltech-test", max_posts=2).output
    assert out["count"] == 2 and [p["post_id"] for p in out["posts"]] == \
        [p["post_id"] for p in li.scheduled_posts("90001")[:2]]


def test_list_scheduled_posts_of_an_empty_page(li, browser):
    li.scheduled["90001"] = []
    out = run(browser, li, "list_scheduled_posts", page="smalltech-test").output
    assert out["posts"] == [] and out["count"] == 0 and out["page"] == SMALLTECH


def test_the_second_layout_gives_the_same_outputs(li, browser):
    first = run(browser, li, "list_scheduled_posts", page="smalltech-test").output
    li.admin_layout = "b"
    second = run(browser, li, "list_scheduled_posts", page="smalltech-test").output
    assert second == first
    check_listed(second, li)
    pages_b = run(browser, li, "list_admin_pages").output
    li.admin_layout = "a"
    assert pages_b == run(browser, li, "list_admin_pages").output


@pytest.mark.parametrize("layout", ["a", "b"])
def test_ids_are_each_posts_own_not_the_pages(li, browser, layout):
    """Each row's author block carries the page's URN ahead of the post's: the id is still each post's own."""
    li.admin_layout = layout
    out = run(browser, li, "list_scheduled_posts", page="smalltech-test").output
    ids = [p["post_id"] for p in out["posts"]]
    assert ids == [p["post_id"] for p in li.scheduled_posts("90001")]
    assert len(set(ids)) == len(ids) == 6
    assert all(i.startswith("urn:li:share:") for i in ids) and "urn:li:organization:90001" not in ids


@pytest.mark.parametrize("page", ["othercorp", "90002", "viewonly", "no-such-page"])
def test_not_page_admin_before_anything_is_clicked(li, browser, page):
    e = fails(browser, li, "list_scheduled_posts", page=page)
    assert e.code == "not_page_admin" and e.step == "admin_check"
    assert "administer" in e.message
    e = fails(browser, li, "schedule_post", page=page, text="never typed", scheduled_at=ahead())
    assert e.code == "not_page_admin" and e.committed is False
    assert isinstance(e.capture, dict)                      # a write's failure keeps its evidence
    assert leaks(li, [e.message, e.capture, e.partial]) == []
    assert kinds(li) == [] and li.commits() == []


# ------------------------------------------------------------------ schedule_post

def test_schedule_post_with_a_mention_and_a_newline(li, browser):
    text = "Hello @Asha\nsecond line with #hiring and @Ravi"
    when = ahead(10)
    out, commits = schedule(browser, li, text, when)
    assert commits.calls == 1
    run_out = out.output
    stored = li.scheduled_posts("90001")
    [mine] = [p for p in stored if p["post_id"] == run_out["post_id"]]
    assert norm(mine["text"]) == norm(text) and mine["as_page"] is True and mine["media"] == "none"
    assert mine["scheduled_at"] == when
    assert run_out["page"] == SMALLTECH and run_out["verified"] is True
    assert instant(run_out["scheduled_at"]) == instant(when) and run_out["scheduled_at"].endswith("-05:00")
    assert norm(run_out["text_excerpt"]) == norm(text)
    assert run_out["edit_url"].endswith(f"/edit/?postUrn={quote(run_out['post_id'], safe='')}")
    assert run_out["page_loads"] == 2 and out.usage["page_loads"] == 2
    clicked = kinds(li)
    assert "mention_picked" not in clicked
    assert clicked.count("open_composer") == 1 and clicked.count("commit_schedule") == 1
    assert [c["kind"] for c in li.commits()] == ["schedule"] and li.commits()[0]["status"] == 201
    assert li.published() == [] and li.drafts() == []
    assert leaks(li, run_out) == []


def test_schedule_post_with_a_link(li, browser):
    link = "https://smalltech.example/blog/launch"
    out, _ = schedule(browser, li, "Read about the launch", link=link)
    [mine] = [p for p in li.scheduled_posts("90001") if p["post_id"] == out.output["post_id"]]
    assert mine["media"] == "link" and mine["link"] == link
    assert norm(mine["text"]) == norm(f"Read about the launch\n\n{link}")


def test_schedule_post_with_an_image(li, browser):
    out, _ = schedule(browser, li, "A picture of the team", image_url=f"{li.base_url}/__assets/test.png")
    [mine] = [p for p in li.scheduled_posts("90001") if p["post_id"] == out.output["post_id"]]
    assert mine["media"] == "image" and mine["image"]["type"] == "image/png"
    assert mine["image"]["head"].startswith("89504e47")      # the PNG's own bytes reached the page


@pytest.mark.parametrize("asset", ["not-image.txt", "fake.png", "big.png"])
def test_schedule_post_refuses_what_is_not_a_usable_image(li, browser, asset):
    commits = Commits()
    e = fails(browser, li, "schedule_post", write={"dry_run": False, "on_commit": commits}, page="smalltech-test",
              text="never sent", scheduled_at=ahead(), image_url=f"{li.base_url}/__assets/{asset}")
    assert e.code == "plan_failed" and e.step == "attach" and e.committed is False
    assert "image" in e.message
    assert commits.calls == 0 and li.commits() == []


@pytest.mark.parametrize("knob, code, step", [
    (("before_commit", "identity_personal"), "identity_mismatch", "identity"),
    (("before_commit", "time_rejected"), "plan_failed", "schedule_ok"),
    (("before_commit", "no_schedule_button"), "plan_failed", "commit"),
    ("captcha_on_composer", "site_captcha", None),
])
def test_a_failure_before_the_commit_commits_nothing(li, browser, knob, code, step):
    if isinstance(knob, tuple):
        li.fail(*knob)
    else:
        li.safety(knob)
    commits = Commits()
    e = fails(browser, li, "schedule_post", write={"dry_run": False, "on_commit": commits}, page="smalltech-test",
              text="nothing is sent", scheduled_at=ahead())
    assert e.code == code, (e.code, e.message)
    if step:
        assert e.step == step
    assert e.committed is False and commits.calls == 0
    assert li.commits() == [] and "commit_schedule" not in kinds(li)
    assert isinstance(e.capture, dict) and leaks(li, e.capture) == []


def test_a_restored_draft_naming_the_page_does_not_pass_the_identity_check(li, browser):
    """The editor holds a restored draft that names the page while the composer posts as the member: the identity is
    read from the author element, not the whole dialog, so it is still identity_mismatch."""
    li.fail("before_commit", "identity_personal")
    li.fail("before_commit", "restored_draft")
    commits = Commits()
    e = fails(browser, li, "schedule_post", write={"dry_run": False, "on_commit": commits}, page="smalltech-test",
              text="nothing is sent", scheduled_at=ahead())
    assert e.code == "identity_mismatch" and e.step == "identity", (e.code, e.step, e.message)
    assert e.committed is False and commits.calls == 0 and li.commits() == []


def test_a_restored_draft_as_the_page_still_schedules(li, browser):
    li.fail("before_commit", "restored_draft")
    out, commits = schedule(browser, li, "Typed over the draft")
    [mine] = [p for p in li.scheduled_posts("90001") if p["post_id"] == out.output["post_id"]]
    assert norm(mine["text"]) == "Typed over the draft" and mine["as_page"] is True and commits.calls == 1


def test_a_refused_handshake_clicks_nothing(li, browser):
    commits = Commits(refuse=True)
    e = fails(browser, li, "schedule_post", write={"dry_run": False, "on_commit": commits}, page="smalltech-test",
              text="never clicked", scheduled_at=ahead())
    assert e.code == "commit_unconfirmed" and e.committed is False and commits.calls == 1
    assert li.commits() == [] and "commit_schedule" not in kinds(li)


@pytest.mark.parametrize("kind, code", [("server_500", "verify_failed"), ("hang", "verify_failed"),
                                        ("hidden", "verify_failed"), ("rate_limit", "site_rate_limited")])
def test_a_failure_after_the_commit_is_committed(li, browser, kind, code):
    li.hang_s = 25
    li.fail("after_commit", kind)
    commits = Commits()
    e = fails(browser, li, "schedule_post", write={"dry_run": False, "on_commit": commits}, page="smalltech-test",
              text=f"after the click: {kind}", scheduled_at=ahead())
    assert e.committed is True and commits.calls == 1
    assert e.code == code, (e.code, e.message)
    assert [c["kind"] for c in li.commits()] == ["schedule"]
    assert isinstance(e.capture, dict) and leaks(li, [e.message, e.capture]) == []


def test_a_dry_run_of_schedule_post_stops_before_the_commit(li, browser):
    commits = Commits()
    text = "scraper0 test post, please ignore"
    out = run(browser, li, "schedule_post", write={"dry_run": True, "on_commit": commits}, page="smalltech-test",
              text=text, scheduled_at=ahead())
    dry = out.output
    assert dry["dry_run"] is True and dry["stopped_at"] == "commit" and commits.calls == 0
    assert "SmallTech Test" in dry["shown"]["identity"]
    assert norm(dry["shown"]["text"]) == norm(text)
    assert dry["shown"]["scheduled"].startswith("Scheduled for ")
    assert dry["discarded"] is True
    assert dry["output_so_far"]["page"] == SMALLTECH
    clicked = kinds(li)
    assert not set(clicked) & set(COMMIT_CLICKS)
    assert li.commits() == [] and len(li.discards()) == 1 and li.drafts() == []
    assert isinstance(out.capture, dict) and leaks(li, [dry, out.capture]) == []


# ------------------------------------------------------------------ delete_scheduled_post

def test_delete_then_delete_again_is_already_absent(li, browser):
    target = li.scheduled_posts("90001")[2]["post_id"]
    commits = Commits()
    out = run(browser, li, "delete_scheduled_post", write={"dry_run": False, "on_commit": commits},
              page="smalltech-test", post_id=target).output
    assert out == {"page": SMALLTECH, "post_id": target, "deleted": True, "already_absent": False, "page_loads": 3}
    assert commits.calls == 1
    assert target not in [p["post_id"] for p in li.scheduled_posts("90001")]
    assert len(li.scheduled_posts("90001")) == 5
    assert [(c["kind"], c["post_id"]) for c in li.commits()] == [("delete", target)]
    assert kinds(li).count("commit_delete") == 1

    li._clicks.clear()
    again = Commits()
    out = run(browser, li, "delete_scheduled_post", write={"dry_run": False, "on_commit": again},
              page="90001", post_id=target).output
    assert out == {"page": SMALLTECH, "post_id": target, "deleted": False, "already_absent": True, "page_loads": 2}
    assert again.calls == 0 and kinds(li) == [] and len(li.commits()) == 1


def test_delete_in_the_second_layout(li, browser):
    li.admin_layout = "b"
    target = li.scheduled_posts("90001")[0]["post_id"]
    out = run(browser, li, "delete_scheduled_post", page="smalltech-test", post_id=target).output
    assert out["deleted"] is True and target not in [p["post_id"] for p in li.scheduled_posts("90001")]


@pytest.mark.parametrize("layout", ["a", "b"])
def test_schedule_then_delete_removes_that_post_and_no_other(li, browser, layout):
    li.admin_layout = layout
    before = [p["post_id"] for p in li.scheduled_posts("90001")]
    out, _ = schedule(browser, li, f"Short-lived post {layout}")
    new_id = out.output["post_id"]
    assert new_id not in before and new_id.startswith("urn:li:share:")
    li._clicks.clear()
    got = run(browser, li, "delete_scheduled_post", page="smalltech-test", post_id=new_id).output
    assert got["deleted"] is True and got["already_absent"] is False
    assert [p["post_id"] for p in li.scheduled_posts("90001")] == before
    assert [(c["kind"], c["post_id"]) for c in li.commits()] == [("schedule", new_id), ("delete", new_id)]
    assert kinds(li).count("row_menu") == 1


def test_two_rows_with_the_id_refuse_the_delete_before_any_click(li, browser):
    rows = li.scheduled["90001"]
    rows.append(dict(rows[1]))                              # the same post id shown twice
    target = rows[1]["urn"]
    commits = Commits()
    e = fails(browser, li, "delete_scheduled_post", write={"dry_run": False, "on_commit": commits},
              page="smalltech-test", post_id=target)
    assert e.code == "plan_failed" and e.step == "one_row" and e.committed is False, (e.code, e.step)
    assert "more than one" in e.message
    assert commits.calls == 0 and li.commits() == [] and kinds(li) == []


@pytest.mark.parametrize("layout", ["a", "b"])
def test_rows_that_show_no_post_urn_fail_the_list(li, browser, layout):
    """B1: rows that show a layout key in place of their post URN give no id: the list is plan_failed "the scheduled
    post shows no id", never rows without an id (or with the layout key as one)."""
    li.admin_layout = layout
    li.row_key = "expandable-text-box"
    e = fails(browser, li, "list_scheduled_posts", page="smalltech-test")
    assert e.code == "plan_failed" and e.step == "no_id", (e.code, e.step, e.message)
    assert "the scheduled post shows no id" in e.message and "expandable-text-box" not in e.message


def test_two_single_row_lists_without_post_urns_never_delete(li, browser):
    """B1: two different single-row lists whose row shows the same layout key: neither gives an id, and a delete of
    the row's real id or of the layout key stops before any click (never already_absent, never the other post)."""
    li.row_key = "expandable-text-box"
    for text in ("The first lone post", "The second lone post"):
        li.scheduled["90001"] = []
        urn = li.add_scheduled("90001", text, ahead())
        e = fails(browser, li, "list_scheduled_posts", page="smalltech-test")
        assert e.code == "plan_failed" and e.step == "no_id"
        for asked in (urn, "expandable-text-box"):
            li._clicks.clear()
            commits = Commits()
            e = fails(browser, li, "delete_scheduled_post", write={"dry_run": False, "on_commit": commits},
                      page="smalltech-test", post_id=asked)
            assert e.code == "plan_failed" and e.step == "no_id" and e.committed is False, (e.code, e.step)
            assert "the scheduled post shows no id: nothing was clicked" in e.message
            assert commits.calls == 0 and kinds(li) == [] and li.commits() == []
        assert [p["post_id"] for p in li.scheduled_posts("90001")] == [urn]


def test_one_row_without_a_post_urn_stops_the_delete_of_another(li, browser):
    """The id-less row might be the post asked for: the delete stops before any click even though the asked id's
    own row is listed."""
    rows = li.scheduled["90001"]
    rows[3]["row_key"] = "auto-component-abc123"
    target = rows[0]["urn"]
    commits = Commits()
    e = fails(browser, li, "delete_scheduled_post", write={"dry_run": False, "on_commit": commits},
              page="smalltech-test", post_id=target)
    assert e.code == "plan_failed" and e.step == "no_id" and e.committed is False
    assert commits.calls == 0 and kinds(li) == [] and li.commits() == [] and len(li.scheduled_posts("90001")) == 6


def test_a_scheduled_post_that_shows_no_id_is_verify_failed(li, browser):
    """The new post is committed but its row shows no post URN: verify_failed "the scheduled post shows no id"
    (committed), never an id guessed or "not in the scheduled list"."""
    li.row_key = "expandable-text-box"
    commits = Commits()
    with pytest.raises(RenderError) as e:
        schedule(browser, li, "A post whose row shows no id", commits=commits)
    err = e.value
    assert err.code == "verify_failed" and err.committed is True, (err.code, err.step, err.message)
    assert "the scheduled post shows no id" in err.message and "mine_no_id" in str(err.step)
    assert commits.calls == 1 and [c["kind"] for c in li.commits()] == ["schedule"]


FOREIGN = "https://www.linkedin.com/feed/update/urn:li:activity:7777777/"     # another, published post's link


@pytest.mark.parametrize("layout", ["a", "b"])
def test_a_post_linking_a_linkedin_post_reads_the_rows_own_id(li, browser, layout):
    """The row's own opening tag carries the post URN (`urn_on_row`); the post links to another LinkedIn post, so its
    link card shows that post's /feed/update/ URN too: schedule_post answers the stored id (never the link's), the
    list shows it, and two posts linking the same URL are each deleted by their own id."""
    li.admin_layout, li.urn_on_row = layout, True
    first, _ = schedule(browser, li, "Our launch, as covered", link=FOREIGN)
    second, _ = schedule(browser, li, "The same coverage again", when=ahead(11), link=FOREIGN)
    stored = [p["post_id"] for p in li.scheduled_posts("90001") if p["link"] == FOREIGN]
    assert [first.output["post_id"], second.output["post_id"]] == stored and len(set(stored)) == 2
    assert "urn:li:activity:7777777" not in stored
    listed = [p["post_id"] for p in run(browser, li, "list_scheduled_posts", page="smalltech-test").output["posts"]]
    assert set(stored) <= set(listed) and "urn:li:activity:7777777" not in listed and len(listed) == 8
    for pid in stored:
        out = run(browser, li, "delete_scheduled_post", page="smalltech-test", post_id=pid).output
        assert out["deleted"] is True and out["already_absent"] is False, out
    left = [p["post_id"] for p in li.scheduled_posts("90001")]
    assert len(left) == 6 and not set(stored) & set(left)


@pytest.mark.parametrize("layout", ["a", "b"])
def test_a_post_linking_a_linkedin_post_with_only_a_nested_urn_shows_no_id(li, browser, layout):
    """The post URN only on a nested holder and the link card's /feed/update/ URN in the same row: two post URNs, so
    the row shows no id. schedule_post is verify_failed at mine_no_id (committed), never the link's id; the list is
    plan_failed; a delete of the real id or of the link's stops before any click, never already_absent."""
    li.admin_layout = layout
    commits = Commits()
    with pytest.raises(RenderError) as e:
        schedule(browser, li, "Our launch, as covered", link=FOREIGN, commits=commits)
    err = e.value
    assert err.code == "verify_failed" and err.committed is True, (err.code, err.step, err.message)
    assert "the scheduled post shows no id" in err.message and "mine_no_id" in str(err.step)
    assert commits.calls == 1 and [c["kind"] for c in li.commits()] == ["schedule"]
    [mine] = [p["post_id"] for p in li.scheduled_posts("90001") if p["link"] == FOREIGN]
    e = fails(browser, li, "list_scheduled_posts", page="smalltech-test")
    assert e.code == "plan_failed" and e.step == "no_id", (e.code, e.step, e.message)
    for asked in (mine, "urn:li:activity:7777777"):
        li._clicks.clear()
        commits = Commits()
        e = fails(browser, li, "delete_scheduled_post", write={"dry_run": False, "on_commit": commits},
                  page="smalltech-test", post_id=asked)
        assert e.code == "plan_failed" and e.step == "no_id" and e.committed is False, (e.code, e.step)
        assert commits.calls == 0 and kinds(li) == [] and len(li.commits()) == 1
    assert mine in [p["post_id"] for p in li.scheduled_posts("90001")]


def test_the_plans_selectors_in_chromium():
    """S1, S2, S4 in a real browser, on hand-written markup: the identity check (the page's exact name as or in the
    author element, else in the dialog but the editor and any button / menu), the top-level rows, and the delete's
    row / menu selectors (own id, nested id, never a link, an id that is a prefix of another)."""
    from playwright.sync_api import sync_playwright
    sp, dp = load("schedule_post"), load("delete_scheduled_post")
    ident = next(s for s in sp["steps"] if s["id"] == "identity")
    alts = [a["css"].replace("{vars.page_info.name}", "Acme Co") for a in ident["visible"]]
    one = next(s for s in dp["steps"] if s["id"] == "one_row")["hidden"]["css"]
    menu = [t["css"] for t in next(s for s in dp["steps"] if s["id"] == "menu")["target"]]
    each = next(s for s in dp["steps"] if s["id"] == "posts")["each"]
    ed = '<div contenteditable="true">x</div>'
    dialogs = {
        "author names the page": ('<div data-testid="share-identity"><span>Posting as </span><span>Acme Co</span>'
                                  '</div><div contenteditable="true">hi</div>', True),
        "author is the name": ('<span data-testid="author">Acme Co</span><div contenteditable="true">x</div>', True),
        "author is a switcher button with the name": (
            f'<div data-testid="share-identity"><button><span>Acme Co</span> \u25be</button></div>{ed}', True),
        "author names the page in a headline": (
            f'<div data-testid="share-identity"><span>Founder at Acme Co</span></div>{ed}', False),
        "author names the page in another case": (
            f'<div data-testid="share-identity"><span>acme co</span></div>{ed}', False),
        "author is the member, draft names the page": (
            '<div data-testid="share-identity"><span>Asha</span></div>'
            '<div contenteditable="true">Draft: news from Acme Co</div>', False),
        "no author element, header names the page": (f'<header><h2> Acme Co </h2></header>{ed}', True),
        "no author element, a headline names it": (f'<p>Founder at Acme Co</p>{ed}', False),
        "no author element, a button names it": (f'<header><button>Acme Co</button></header>{ed}', False),
        "no author element, a 'Post as' switcher": (
            f'<div><button>Post as <span>Acme Co</span></button></div>{ed}', False),
        "no author element, a menu item names it": (
            f'<div role="menu"><div role="menuitem"><span>Acme Co</span></div></div>{ed}', False),
        "no author element, a listbox option names it": (
            f'<div role="listbox"><div role="option">Acme Co</div></div>{ed}', False),
        "no author element, only the draft names it": (
            '<header><button>Asha</button></header><div contenteditable="true"><p>Acme Co</p></div>', False),
        "author element wraps the editor": (
            '<div aria-label="author box"><span>Asha</span><div contenteditable="true">Acme Co</div></div>', False),
        "author element hidden, header names the page": (
            '<div data-testid="share-identity" hidden>Asha</div><h2>Acme Co</h2>'
            '<div contenteditable="true">x</div>', False),
    }
    rows = (
        '<li role="listitem" id="r1" data-urn="urn:li:share:2"><button aria-label="More actions">…</button>'
        '<ul><li role="listitem">poll a</li><li role="listitem">poll b</li></ul></li>'
        '<li role="listitem" id="r2" data-urn="urn:li:share:3"><a href="/feed/update/urn:li:share:2/">link card</a>'
        '<button aria-label="More actions">…</button></li>'
        '<li role="listitem" id="r3"><div data-urn="urn:li:share:20"><button aria-label="More actions">…</button>'
        '</div></li>'
        '<li role="listitem" id="r4"><div componentkey="urn:li:share:4"><a href="https://x.test/feed/update/'
        'urn:li:share:40#c">o</a><button aria-label="Open control menu for post by Acme Co">…</button></div></li>'
        '<li role="listitem" id="r5" data-urn="urn:li:share:5"><div data-urn="urn:li:share:2">embedded</div>'
        '<button aria-label="More actions">…</button></li>')
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        try:
            page = b.new_page()
            for what, (inner, want) in dialogs.items():
                page.set_content(f'<div role="dialog">{inner}</div>')
                got = False
                for css in alts:
                    loc = page.locator(css)
                    got = got or any(loc.nth(i).is_visible() for i in range(min(loc.count(), 5)))
                assert got is want, what
            page.set_content(f'<section aria-label="Scheduled posts"><ul role="list">{rows}</ul></section>')
            assert page.locator(each[0]).count() == 5
            row = one.removesuffix(" >> nth=1")

            def ids(post_id, css=row):
                loc = page.locator(css.replace("{input.post_id}", post_id))
                return [loc.nth(i).evaluate("e => (e.closest('li[id]') || e).id") for i in range(loc.count())]
            assert ids("urn:li:share:2") == ["r1", "r5"]       # a nested attribute is a 2nd match: one_row stops it
            assert page.locator(one.replace("{input.post_id}", "urn:li:share:2")).count() == 1
            assert ids("urn:li:share:3") == ["r2"] and ids("urn:li:share:5") == ["r5"]
            assert ids("urn:li:share:20") == ["r3"] and ids("urn:li:share:4") == ["r4"]
            assert ids("urn:li:share:40") == []                 # a link never makes a row the id's
            assert ids("urn:li:share:") == [] and ids("urn:li:share:21") == []
            assert ids("urn:li:share:3", menu[0]) == [] and ids("urn:li:share:3", menu[2]) == ["r2"]
            assert ids("urn:li:share:20", menu[3]) == ["r3"] and ids("urn:li:share:4", menu[1]) == ["r4"]
            assert ids("urn:li:share:40", menu[1]) == [] and ids("urn:li:share:40", menu[3]) == []
        finally:
            b.close()


def test_a_delete_still_listed_after_the_click_is_verify_failed(li, browser):
    li.fail("after_commit", "hidden")
    target = li.scheduled_posts("90001")[1]["post_id"]
    e = fails(browser, li, "delete_scheduled_post", page="smalltech-test", post_id=target)
    assert e.code == "verify_failed" and e.committed is True


def test_a_dry_run_of_delete_stops_before_the_commit(li, browser):
    target = li.scheduled_posts("90001")[0]["post_id"]
    commits = Commits()
    out = run(browser, li, "delete_scheduled_post", write={"dry_run": True, "on_commit": commits},
              page="smalltech-test", post_id=target)
    dry = out.output
    assert dry["dry_run"] is True and dry["stopped_at"] == "commit" and commits.calls == 0
    assert "Delete" in dry["shown"]["confirm"]
    assert li.commits() == [] and [d["via"] for d in li.discards()] == ["cancel_delete"]
    assert target in [p["post_id"] for p in li.scheduled_posts("90001")]
    assert "commit_delete" not in kinds(li)


def test_a_dry_run_of_deleting_an_absent_post_ends_normally(li, browser):
    out = run(browser, li, "delete_scheduled_post", write={"dry_run": True, "on_commit": Commits()},
              page="smalltech-test", post_id="urn:li:share:1")
    # the commit step skipped by its `when`: the plan's own output, wrapped as a dry run that stopped nowhere
    dry = out.output
    assert dry["dry_run"] is True and dry["stopped_at"] is None
    assert dry["output_so_far"]["already_absent"] is True and dry["output_so_far"]["deleted"] is False
    assert kinds(li) == [] and li.commits() == []


def test_delete_of_a_page_not_administered(li, browser):
    target = li.scheduled_posts("90002")[0]["post_id"]
    e = fails(browser, li, "delete_scheduled_post", page="othercorp", post_id=target)
    assert e.code == "not_page_admin" and e.committed is False and li.commits() == []


def test_the_author_line_is_the_member_who_scheduled(li, browser):
    out, _ = schedule(browser, li, "Who scheduled this")
    listed = run(browser, li, "list_scheduled_posts", page="smalltech-test").output
    [row] = [p for p in listed["posts"] if p["post_id"] == out.output["post_id"]]
    assert row["author"] == PERSON


# ------------------------------------------------------------------ what the runner sends (the real agent loop)

def test_no_token_of_the_fixture_reaches_what_the_runner_sends(li, browser):
    """The real agent loop against a fake scraper0: a lookup, a dry run, a write, a delete, a failure after the
    click and a not-administered page. The handshake happens once per real write, before its click; `committed`
    and `capture` travel on the failures; no token value of the fixture is in any request the agent made, though
    the tokens were on every page, in the composer's hidden CSRF input and in every voyager call."""
    from runner_fake import BASE_URL, TOKEN, FakeRunnerServer, plan_job, write_job

    from scraper0.agent import loop
    from scraper0.agent.client import AgentClient
    server = FakeRunnerServer().paired()
    client = AgentClient(BASE_URL, TOKEN, http=server.http())
    base = li.base_url

    def job(job_id, name, raw, dry_run=False):
        plan = load(name)
        data, _ = ap.check_inputs(plan, raw, None)
        budget = {"page_loads": ap.nav_upper_bound(plan, data, {"base_url": base})}
        if plan["mode"] == "lookup":
            return plan_job(job_id, plan=plan, base_url=base, input=data, action=name,
                            options={"timeout_s": plan["run_timeout_s"]}, deadline_s=plan["run_timeout_s"] + 45,
                            budget=budget)
        return write_job(job_id, plan=plan, base_url=base, input=data, action=name, dry_run=dry_run,
                         options={"timeout_s": plan["run_timeout_s"]}, deadline_s=plan["run_timeout_s"] + 45,
                         budget=budget)

    target = li.scheduled_posts("90001")[0]["post_id"]
    jobs = [job("l1", "list_scheduled_posts", {"page": "smalltech-test"}),
            job("d1", "schedule_post", {"page": "smalltech-test", "text": "dry run text", "scheduled_at": ahead()},
                dry_run=True),
            job("w1", "schedule_post", {"page": "smalltech-test", "text": "wire text", "scheduled_at": ahead(12)}),
            job("x1", "delete_scheduled_post", {"page": "smalltech-test", "post_id": target}),
            job("n1", "schedule_post", {"page": "othercorp", "text": "never", "scheduled_at": ahead()})]
    for j in jobs:
        server.add_job(j, plan_level=3)
        assert loop.run_once(client, browser, heartbeat_s=0.2) == j["id"]
    li.fail("after_commit", "hidden")
    server.add_job(job("h1", "schedule_post", {"page": "smalltech-test", "text": "hidden one",
                                                "scheduled_at": ahead(14)}), plan_level=3)
    assert loop.run_once(client, browser, heartbeat_s=0.2) == "h1"

    status = {k: v["status"] for k, v in server.jobs.items()}
    assert status == {"l1": "succeeded", "d1": "succeeded", "w1": "succeeded", "x1": "succeeded", "n1": "failed",
                      "h1": "failed"}, {k: v["error"] for k, v in server.jobs.items()}
    assert server.handshakes == ["w1", "x1", "h1"] and server.commits == ["w1", "x1", "h1"]
    assert server.jobs["d1"]["result"]["output"]["dry_run"] is True and server.jobs["d1"]["capture"]
    assert server.jobs["w1"]["result"]["output"]["verified"] is True
    assert server.jobs["x1"]["result"]["output"]["deleted"] is True
    n1, h1 = server.jobs["n1"], server.jobs["h1"]
    assert n1["error"]["code"] == "not_page_admin" and n1["committed"] is False and n1["capture"]
    assert h1["error"]["code"] == "verify_failed" and h1["committed"] is True and h1["capture"]
    assert [c["kind"] for c in li.commits()] == ["schedule", "delete", "schedule"]

    assert li.jsessionid
    assert leaks(li, server.calls) == []
    assert leaks(li, b"".join(server.raw).decode("utf-8", "replace")) == []
    for j in server.jobs.values():
        text = json.dumps(j)
        assert "li_at" not in text and "JSESSIONID" not in text and "ajax:" not in text


# ------------------------------------------------------------------ the whole journey through the app

@pytest.fixture
def app(monkeypatch):
    from scraper0.api import routes_public
    from scraper0.api.app import create_app
    from scraper0.bootstrap import seed
    from scraper0.services import runners
    monkeypatch.setattr(runners, "CLAIM_RECHECK_S", 0.02)
    routes_public._rl.clear()
    seed()
    return create_app(run_startup=False)


def test_journey_through_the_app(app, li, browser, monkeypatch):
    """The four plans created on a fixture-based site and locked; `schedule_post` with `timeout_s: 0` → 202 → the
    job `succeeded`; the same key → `replayed: true` and still one commit; the hidden knob with a new key → 409
    `outcome_unknown` (`reason: verify_failed`) with a capture whose screenshot is a JPEG. The real agent loop and
    LocalBrowser; no AI; no token stored."""
    from test_local_runner_e2e import ADMIN, H, Agent, onboard, pairing_code, stored, wait_job, wait_status
    from zer0_fake import sign_in as zer0_sign_in

    from scraper0.core import llm
    admin = zer0_sign_in(app, ADMIN, "admin")
    acme, key = onboard(app, admin, "acme")
    made = acme.post("/v2/sites", json={"base_url": li.base_url}, headers=H)
    assert made.status_code in (200, 201), made.text
    site_id = made.json()["data"]["site_id"]
    entity = {"list_admin_pages": "admin_page", "list_scheduled_posts": "scheduled_post",
              "schedule_post": "scheduled_post", "delete_scheduled_post": "scheduled_post"}
    for name in FOUR:
        r = acme.post(f"/v2/sites/{site_id}/actions",
                      json={"name": name, "entity": entity[name], "plan": load(name), "run_on": "local"}, headers=H)
        assert r.status_code == 201, r.text
        r = acme.post(f"/v2/sites/{site_id}/actions/{name}/versions/1/lock", headers=H)
        assert r.status_code == 200, r.text

    agent = Agent(app, pairing_code(acme), browser)
    ai_calls: list = []

    def no_ai(*a, **kw):
        ai_calls.append(a)
        raise AssertionError("an LLM call was made on the local run path")
    monkeypatch.setattr(llm, "complete", no_ai)
    agent.start(heartbeat_s=0.5)
    job_ids: list[str] = []
    try:
        wait_status(acme, agent.id, "online", within_s=10)

        def write(action, inp, idem, timeout_s=0):
            return key.post(f"/v2/sites/{site_id}/actions/{action}/write",
                            json={"input": inp, "run_as": agent.email, "timeout_s": timeout_s},
                            headers={"Idempotency-Key": idem})

        body = {"page": "smalltech-test", "text": "journey post, please ignore", "scheduled_at": ahead(10)}
        r = write("schedule_post", body, "journey-1")
        assert r.status_code == 202, r.text
        job_id = r.json()["data"]["job_id"]
        job_ids.append(job_id)
        pub = wait_job(key, job_id, ("succeeded", "failed"), within_s=240)
        assert pub["status"] == "succeeded", pub
        out = pub["result"]["data"]
        assert out["verified"] is True and out["page"] == SMALLTECH
        assert out["post_id"] in [p["post_id"] for p in li.scheduled_posts("90001")]
        assert len(li.commits()) == 1

        again = write("schedule_post", body, "journey-1", timeout_s=30)
        assert again.status_code == 200, again.text
        assert again.json()["data"]["replayed"] is True and again.json()["data"]["output"]["post_id"] == out["post_id"]
        assert len(li.commits()) == 1

        li.fail("after_commit", "hidden")
        hidden = dict(body, text="journey hidden post", scheduled_at=ahead(11))
        r = write("schedule_post", hidden, "journey-2", timeout_s=240)
        assert r.status_code == 409, r.text
        err = r.json()["error"]
        assert err["code"] == "outcome_unknown" and err["reason"] == "verify_failed"
        assert err["capture"] and err["capture"]["has_screenshot"] is True
        job_ids.append(err["job_id"])
        shot = key.get(f"/v1/jobs/{err['job_id']}/evidence/screenshot")
        assert shot.status_code == 200 and shot.headers["content-type"].startswith("image/jpeg")
        assert shot.content[:3] == b"\xff\xd8\xff"
        assert len(li.commits()) == 2
    finally:
        agent.stop()
    assert ai_calls == []
    for jid in job_ids:
        assert leaks(li, stored(jid)) == [], jid
