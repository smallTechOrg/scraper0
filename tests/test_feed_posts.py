"""The `feed_posts` collector's pure half (spec/local-runner.md P3.3, roadmap Phase 3 slice K): step validation,
the card parser on raw dicts, URL helpers, and the scan proving the module names no site.

`SEL` is sales0's selector table (sales0/scraper/selectors.py, today's LinkedIn), copied once, as the shipped plans
carry it. The browser half is tests/test_feed_posts_browser.py."""
import copy
import re
from datetime import date
from pathlib import Path

import pytest

from scraper0.core.collectors import feed_posts as fp
from scraper0.core.plans import PlanError

BASE = "https://www.linkedin.com"
SEARCH = f"{BASE}/search/results/content/?keywords=ai%20trainer"
TODAY = date(2026, 12, 23)

SEL = {
    "sdui_post": '[data-view-name="feed-full-update"]',
    "sdui_listitem": '[role="listitem"][componentkey]',
    "sdui_listitem_key_re": r"^expanded(.+?)FeedType_[A-Za-z_]+$",
    "key_attr": "componentkey",
    "sdui_actor": '[data-view-name="feed-actor"]',
    "sdui_text": ['[data-view-name="feed-commentary"]', '[data-testid="expandable-text-box"]'],
    "sdui_expand": '[data-testid="expandable-text-button"]',
    "sdui_text_exclude": ['[data-view-name="feed-update-image"]', '[data-view-name="feed-article"]',
                          '[data-view-name="feed-document-container"]'],
    "sdui_control_menu": '[data-view-name="feed-control-menu"]',
    "sdui_scroll_container": '[data-testid="lazy-column"]',
    "listitem_card": '[role="listitem"]',
    "listitem_post_markers": ['[data-testid="expandable-text-box"]', '[data-view-name="feed-commentary"]',
                              'button[aria-label^="Open control menu for post by"]'],
    "listitem_text": ['[data-testid="expandable-text-box"]', '[data-view-name="feed-commentary"]'],
    "listitem_menu": 'button[aria-label^="Open control menu for post by"]',
    "listitem_menu_label_re": r"^Open control menu for post by\s+(.+?)\s*$",
    "listitem_key_prefix_re": r"^(?:update-card-focus|expanded)",
    "urn_attributes": ["data-urn", "data-id"],
    "urn_prefixes": ["urn:li:activity:", "urn:li:ugcPost:", "urn:li:share:"],
    "post_links": ['a[href*="/feed/update/urn:li:activity:"]', 'a[href*="/feed/update/urn:li:ugcPost:"]',
                   'a[href*="/feed/update/urn:li:share:"]', 'a[href*="/posts/"]'],
    "card_containers": 'li, article, [role="article"], [data-view-name*="update" i], '
                       '[data-view-name*="search-entity" i]',
    "feed_update_href_re": r"/feed/update/(urn:li:(?:activity|ugcPost|share):\d+)",
    "posts_slug_href_re": r"/posts/[^/?#]*-(activity|ugcPost|share)-(\d+)",
    "any_urn_re": r"urn:li:(?:activity|ugcPost|share):\d+",
    "urn_re": r"^urn:li:(?:activity|ugcPost|share):\d+$",
    "author_anchor": 'a[href*="/in/"], a[href*="/company/"]',
    "author_name_in_anchor": ['[aria-hidden="true"]', "span[dir]"],
    "author_aria_label_strip": ["View ", "’s profile", "'s profile", "’ profile", "' profile", ", graphic"],
    "legacy_author_name": '.update-components-actor__title span[aria-hidden="true"]',
    "legacy_author_profile_link": "a.update-components-actor__meta-link",
    "legacy_author_headline": '.update-components-actor__description span[aria-hidden="true"]',
    "legacy_relative_time": '.update-components-actor__sub-description span[aria-hidden="true"]',
    "headline_skip_re": r"^(?:[•·]\s*)?(?:1st|2nd|3rd\+?|\d+(?:st|nd|rd|th)\+?|\+?\s*follow|following|premium"
                        r"|verified)$|degree connection$",
    "text_selectors": ['[data-test-id*="commentary" i]', '[dir="ltr"]', "span[dir]", ".update-components-text"],
    "relative_time_short_re": r"^\s*(\d+)\s*(mins|min|mo|m|hrs|hr|h|s|d|wk|w|yrs|yr|y)\b",
    "relative_time_long_re": r"(\d+)\s+(second|minute|hour|day|week|month|year)s?\s+ago",
    "see_more_aria": ['[data-testid="expandable-text-button"]', 'button[aria-label*="see more" i]',
                      'button[aria-label*="show more" i]', '[role="button"][aria-label*="see more" i]'],
    "see_more_text_candidates": 'button, [role="button"]',
    "see_more_text_re": r"^(?:(?:…|\.\.\.)\s*(?:(?:see|show)\s*)?|(?:see|show)\s*)more$",
    "see_more_exclude_re": r"actions|options|menu|comment|reaction",
    "legacy_see_more": "button.feed-shared-inline-show-more-text__see-more-less-toggle",
    "legacy_no_results": ".search-reusable-search-no-results",
    "no_results_text_tags": "h1, h2, h3, p",
    "no_results_prefix": "no results found",
    "no_results_exact": "no results",
    "control_menu_trigger_label_re": r"control menu|more actions",
    "copy_link_text": "copy link to post",
    "doc_menu": '[role="menu"]',
    "reshare_marker": "[Reshared post]",
    "short_link_hosts": ["lnkd.in", "www.lnkd.in"],
    "source_ref_key_max_len": 197,
    "permalink_template": "{base}/feed/update/{urn}/",
    "post_path_markers": ["/feed/update/", "/posts/"],
    "profile_path_prefixes": ["/in/", "/company/"],
    "search_path_prefixes": ["/search/"],
}


def step(**over) -> dict:
    s = {"id": "posts", "type": "collect", "collector": "feed_posts", "into": "feed",
         "limits": {"max_posts": "{input.max_posts}", "max_scrolls": 20, "no_growth_scrolls": 2,
                    "growth_wait_ms": 2500, "content_wait_ms": 15000, "max_expands": "{input.max_expands}",
                    "max_permalinks": "{input.max_permalinks}", "permalink_misses": 3},
         "selectors": copy.deepcopy(SEL)}
    s.update(over)
    return s


def raw(key="K1", **over) -> dict:
    """An sdui-strategy raw card as EXTRACT_JS returns it."""
    r = {"strategy": "sdui", "urn": None, "component_key": key, "post_href": None, "author_name": "Asha Rao",
         "author_profile_url": "/in/asha-rao/?miniProfile=x", "author_headline": "Founder at Acme",
         "posted_relative": "2d • Edited •", "text": "Hiring an AI trainer.\n\nDM me", "has_control_menu": True,
         "truncated": False, "card_index": 0, "menu_label": "Open control menu for post by Asha Rao",
         "via": {"strategy": "sdui", "text": "x"}}
    r.update(over)
    return r


def parse(raws, cap=20, base=BASE, search_url=SEARCH):
    return fp.parse_cards(raws, base, TODAY, cap, search_url, SEL)


# ------------------------------------------------------------------ the module names no site

def test_module_contains_no_site_literal():
    text = Path(fp.__file__).read_text(encoding="utf-8").lower()
    for literal in ("linkedin", "data-view-name", "componentkey", "feed-", "/feed/update", "/posts/", "/in/",
                    "lnkd", "urn:li", "copy link"):
        assert literal not in text, literal


def test_selector_keys_are_the_spec_list():
    assert fp.SELECTOR_KEYS == frozenset(SEL)
    assert len(fp.SELECTOR_KEYS) == 54
    assert fp.LIMITS == {"max_posts": (1, 100, 20), "max_scrolls": (0, 30, 20), "no_growth_scrolls": (1, 5, 2),
                         "growth_wait_ms": (500, 10000, 2500), "content_wait_ms": (1000, 30000, 15000),
                         "max_expands": (0, 60, 40), "max_permalinks": (0, 20, 15), "permalink_misses": (1, 5, 3)}


# ------------------------------------------------------------------ validate

def test_validate_accepts_the_shipped_shape():
    fp.validate(step())
    fp.validate(step(limits={}))      # every limit defaults


def test_validate_missing_selector_key():
    s = step()
    del s["selectors"]["copy_link_text"]
    with pytest.raises(PlanError, match="missing copy_link_text"):
        fp.validate(s)


def test_validate_extra_selector_key():
    s = step()
    s["selectors"]["save_button"] = "button"
    with pytest.raises(PlanError, match="unknown selectors key save_button"):
        fp.validate(s)


@pytest.mark.parametrize("bad", ["(unclosed", "(?P<x>a)", "(?i)abc"])
def test_validate_bad_regex(bad):
    s = step()
    s["selectors"]["urn_re"] = bad
    with pytest.raises(PlanError, match="selectors.urn_re"):
        fp.validate(s)


@pytest.mark.parametrize("value", ["twenty", 2.5, True, None, [], "{}"])
def test_validate_limit_neither_int_nor_template(value):
    s = step()
    s["limits"]["max_posts"] = value
    with pytest.raises(PlanError, match="limits.max_posts"):
        fp.validate(s)


@pytest.mark.parametrize("key,value,msg", [
    ("sdui_text", [], "non-empty list"), ("sdui_text", "x", "non-empty list"), ("sdui_post", "", "non-empty string"),
    ("source_ref_key_max_len", "197", "integer"), ("source_ref_key_max_len", 0, "integer"),
    ("permalink_template", "{base}/x/", "{base} and {urn}")])
def test_validate_wrong_types(key, value, msg):
    s = step()
    s["selectors"][key] = value
    with pytest.raises(PlanError, match=re.escape(msg)):
        fp.validate(s)


def test_validate_unknown_limit_and_no_selectors():
    with pytest.raises(PlanError, match="unknown limit max_pages"):
        fp.validate(step(limits={"max_pages": 3}))
    with pytest.raises(PlanError, match="selectors object"):
        fp.validate(step(selectors=None))


def test_clamp_limits_into_bounds():
    got = fp.clamp_limits({"max_posts": 500, "max_scrolls": -3, "growth_wait_ms": "100", "max_permalinks": "x",
                           "permalink_misses": True})
    assert got["max_posts"] == 100 and got["max_scrolls"] == 0 and got["growth_wait_ms"] == 500
    assert got["max_permalinks"] == 15 and got["permalink_misses"] == 3
    assert got["content_wait_ms"] == 15000 and fp.clamp_limits(None)["max_posts"] == 20


# ------------------------------------------------------------------ URL helpers

def test_canonical_post_url():
    urn = "urn:li:activity:7412345678901234567"
    assert fp.canonical_post_url(f"{BASE}/feed/update/{urn}/?utm_source=share", BASE, SEL) == \
        (urn, f"{BASE}/feed/update/{urn}/")
    slug = f"{BASE}/posts/asha-rao_hiring-activity-7412345678901234567-AbCd?utm_medium=x"
    assert fp.canonical_post_url(slug, BASE, SEL) == (urn, f"{BASE}/feed/update/{urn}/")
    assert fp.canonical_post_url(f"{BASE}/posts/asha-rao_hiring-xyz?rcm=1", BASE, SEL) == \
        (None, f"{BASE}/posts/asha-rao_hiring-xyz")
    assert fp.canonical_post_url("https://evil.example/feed/update/" + urn + "/", BASE, SEL) == (None, None)
    assert fp.canonical_post_url("https://lnkd.in/p/abc123", BASE, SEL) == (None, None)
    assert fp.canonical_post_url(f"/feed/update/{urn}/", BASE, SEL) == (urn, f"{BASE}/feed/update/{urn}/")
    assert fp.canonical_post_url("", BASE, SEL) == (None, None)
    assert fp.canonical_post_url(f"{BASE}/in/asha/", BASE, SEL) == (None, None)
    # any subdomain of the base's registrable host is the same site
    assert fp.canonical_post_url(f"https://in.linkedin.com/feed/update/{urn}/", BASE, SEL)[0] == urn


def test_same_site_for_an_ip_base_is_the_exact_origin():
    base = "http://127.0.0.1:8123"
    assert fp.same_site("http://127.0.0.1:8123/x", base)
    assert not fp.same_site("http://127.0.0.1:9999/x", base)
    assert fp.canonical_post_url("http://127.0.0.1:8123/feed/update/urn:li:share:5/", base, SEL) == \
        ("urn:li:share:5", "http://127.0.0.1:8123/feed/update/urn:li:share:5/")


def test_link_kind_and_a_base_with_a_path_prefix():
    assert fp.link_kind_of(f"{BASE}/in/asha/", BASE, SEL) == "profile"
    assert fp.link_kind_of(f"{BASE}/company/acme/", BASE, SEL) == "profile"
    assert fp.link_kind_of(SEARCH, BASE, SEL) == "search"
    assert fp.link_kind_of(f"{BASE}/feed/update/urn:li:activity:1/", BASE, SEL) == "post"
    assert fp.link_kind_of("https://lnkd.in/p/abc", BASE, SEL) == "post"
    assert fp.link_kind_of(f"{BASE}/jobs/", BASE, SEL) == "other"
    assert fp.link_kind_of("https://example.com/in/x/", BASE, SEL) == "other"
    assert fp.link_kind_of("", BASE, SEL) is None
    pref = "http://127.0.0.1:5555/__fixtures/site"
    assert fp.link_kind_of(f"{pref}/in/asha/", pref, SEL) == "profile"
    assert fp.canonical_post_url(f"{pref}/posts/x-y", pref, SEL) == (None, f"{pref}/posts/x-y")


def test_urn_from_href():
    assert fp.urn_from_href("/feed/update/urn%3Ali%3AugcPost%3A42/", SEL) == "urn:li:ugcPost:42"
    assert fp.urn_from_href("/posts/a-b-share-77-x", SEL) == "urn:li:share:77"
    assert fp.urn_from_href("/in/x/", SEL) is None and fp.urn_from_href(None, SEL) is None


# ------------------------------------------------------------------ parse_cards

def test_parse_sdui_card_full_post():
    out = parse([raw()])
    assert out["strategy"] == "sdui" and out["cards_found"] == 1 and out["parse_errors"] == 0
    p = out["posts"][0]
    assert p["source_ref"] == "ck:K1"
    assert p["author_profile_url"] == f"{BASE}/in/asha-rao/"
    assert p["url"] == p["author_profile_url"] and p["link_kind"] == "profile"
    assert p["author_name"] == "Asha Rao" and p["author_headline"] == "Founder at Acme"
    assert p["posted_relative"] == "2d" and p["posted_date"] == "2026-12-21"
    assert p["text"] == "Hiring an AI trainer.\n\nDM me"
    assert p["search_url"] == SEARCH and p["truncated"] is False
    assert p["raw_card"]["component_key"] == "K1" and p["raw_card"]["strategy"] == "sdui"
    assert out["field_misses"] == {}


def test_parse_urn_and_listitem_strategies():
    urn = "urn:li:activity:900"
    out = parse([raw(strategy="urn", urn=urn, component_key=None, has_control_menu=False)])
    assert out["strategy"] == "urn"
    assert out["posts"][0]["source_ref"] == urn
    assert out["posts"][0]["url"] == f"{BASE}/feed/update/{urn}/" and out["posts"][0]["link_kind"] == "post"
    # the URN from a slug post link
    out = parse([raw(strategy="urn", component_key=None, post_href="/posts/a_b-activity-901-zz")])
    assert out["posts"][0]["source_ref"] == "urn:li:activity:901"
    li = parse([raw("LK9", strategy="listitem", author_headline=None, author_profile_url="/company/acme/")])
    assert li["strategy"] == "listitem" and li["posts"][0]["source_ref"] == "ck:LK9"
    # a company author never counts as a missing headline
    assert "author_headline" not in li["field_misses"]


def test_parse_dedupe_cap_and_errors():
    raws = [raw("A"), raw("A"), raw("B"), raw(None, component_key=None), raw("C"), raw("D")]
    out = parse(raws, cap=3)
    assert [p["source_ref"] for p in out["posts"]] == ["ck:A", "ck:B", "ck:C"]
    assert out["parse_errors"] == 1 and out["cards_found"] == 6


def test_parse_text_missing_counted_once_per_container():
    raws = [raw("T", text="  "), raw("T", text=None), raw("U", text="…more"), raw("V")]
    out = parse(raws)
    assert [p["source_ref"] for p in out["posts"]] == ["ck:V"]
    assert out["field_misses"]["text"] == 2 and out["parse_errors"] == 0


def test_parse_truncated_and_field_misses():
    raws = [raw("A", truncated=True, text="Long post…\nsee more"),
            raw("B", author_name=None, posted_relative=None, author_headline=None)]
    out = parse(raws)
    assert out["posts"][0]["text"] == "Long post…" and out["posts"][0]["truncated"] is True
    assert out["field_misses"] == {"truncated": 1, "author_name": 1, "posted_relative": 1, "author_headline": 1}


def test_card_post_urn_rules():
    one = {"text": "x", "card": {"links": ["/feed/update/urn:li:activity:55/", "/in/a/"], "outer_html": ""}}
    assert fp.card_post_urn(one, BASE, SEL) == "urn:li:activity:55"
    two = {"text": "x", "card": {"links": ["/feed/update/urn:li:activity:55/"],
                                 "outer_html": '<div data-x="urn:li:activity:56"></div>'}}
    assert fp.card_post_urn(two, BASE, SEL) is None
    # an activity id wins over a share id
    mixed = {"text": "x", "card": {"outer_html": "urn:li:activity:7 urn:li:share:8"}}
    assert fp.card_post_urn(mixed, BASE, SEL) == "urn:li:activity:7"
    reshare = {"text": "mine\n\n[Reshared post] theirs", "card": {"outer_html": "urn:li:activity:7"}}
    assert fp.card_post_urn(reshare, BASE, SEL) is None
    offsite = {"text": "x", "card": {"links": ["https://evil.example/feed/update/urn:li:activity:9/"]}}
    assert fp.card_post_urn(offsite, BASE, SEL) is None
    assert fp.card_post_urn({"text": "x"}, BASE, SEL) is None


def test_url_order():
    urn = "urn:li:activity:1"
    # 1. the post permalink (own URN)
    assert parse([raw(urn=urn)])["posts"][0]["url"] == f"{BASE}/feed/update/{urn}/"
    # 2. a copied same-site post link (identity becomes its URN)
    p = parse([raw(copied_url=f"{BASE}/feed/update/urn:li:activity:2/?x=1")])["posts"][0]
    assert p["url"] == f"{BASE}/feed/update/urn:li:activity:2/" and p["source_ref"] == "urn:li:activity:2"
    p = parse([raw(copied_url=f"{BASE}/posts/slug-no-id?x=1")])["posts"][0]
    assert p["url"] == f"{BASE}/posts/slug-no-id" and p["source_ref"] == "ck:K1"
    # the card's single named URN improves the link but not the identity
    p = parse([raw(card={"links": ["/feed/update/urn:li:activity:3/"]})])["posts"][0]
    assert p["url"] == f"{BASE}/feed/update/urn:li:activity:3/" and p["source_ref"] == "ck:K1"
    # 3. the author's profile, 4. the search page
    assert parse([raw()])["posts"][0]["url"] == f"{BASE}/in/asha-rao/"
    p = parse([raw(author_profile_url=None)])["posts"][0]
    assert p["url"] == SEARCH and p["link_kind"] == "search"
    # nothing at all → a parse error
    assert parse([raw(author_profile_url=None)], search_url="")["parse_errors"] == 1


@pytest.mark.parametrize("rel,iso", [
    ("2d •", "2026-12-21"), ("3h • Edited •", "2026-12-23"), ("Edited • 1w", "2026-12-16"), ("1mo", "2026-11-23"),
    ("1yr", "2025-12-23"), ("5 mins", "2026-12-23"), ("2 days ago", "2026-12-21"), ("Just now", "2026-12-23"),
    ("2026-12-01T10:00:00Z", "2026-12-01"), ("• 5d •", "2026-12-18"), ("yesterday-ish", None)])
def test_posted_relative_and_date(rel, iso):
    p = parse([raw(posted_relative=rel)])["posts"][0]
    assert p["posted_date"] == iso
    assert p["posted_relative"] == fp.normalize_relative(rel)


def test_normalize_relative():
    assert fp.normalize_relative("2d • Edited •") == "2d"
    assert fp.normalize_relative("Edited • 3h") == "3h"
    assert fp.normalize_relative("  •  ") is None and fp.normalize_relative(None) is None


def test_raw_card_caps():
    card = {"inner_text": "x" * 25_000, "reactions": "1,234", "comments": "1.2K", "reposts": "nope",
            "links": [f"/l/{i}" + "y" * 600 for i in range(40)], "hashtags": [f"#t{i}" for i in range(50)],
            "images": 3, "has_video": False, "outer_html": "<div>" + "z" * 19_000 + "</div>", "outer_html_len": 19_011}
    rc = parse([raw(card=card, via={f"k{i}": "v" for i in range(50)})])["posts"][0]["raw_card"]
    assert len(rc["inner_text"]) == 20_000
    assert rc["reactions"] == 1234 and rc["reactions_raw"] == "1,234" and rc["comments"] == 1200
    assert "reposts" not in rc
    assert len(rc["links"]) == 25 and all(len(link) <= 500 for link in rc["links"])
    assert len(rc["hashtags"]) == 30
    assert rc["images"] == 3 and rc["has_video"] is False and rc["outer_html"].startswith("<div>")
    assert len(rc["via"]) == 30
    big = dict(card, outer_html="<p>" + "z" * 20_001 + "</p>", outer_html_len=20_008)
    rc = parse([raw(card=big)])["posts"][0]["raw_card"]
    assert "outer_html" not in rc and rc["outer_html_len"] == 20_008


def test_raw_card_copied_short_link_drops_query():
    rc = parse([raw(short_url="https://lnkd.in/p/abc?trk=x#y")])["posts"][0]["raw_card"]
    assert rc["copied_url"] == "https://lnkd.in/p/abc"


def test_clean_text_keeps_lines_and_drops_toggles():
    assert fp.clean_text("Line one\r\n\r\n\r\n\r\nLine two\n…see more") == "Line one\n\nLine two"
    assert fp.clean_text("Text …more") == "Text"
    assert fp.clean_text("see less") == ""
    assert fp.clean_text("a\u00a0b") == "a b"


def test_parse_count():
    assert fp.parse_count("1,234") == 1234 and fp.parse_count("3M") == 3_000_000 and fp.parse_count("x") is None
    assert fp.parse_count(True) is None and fp.parse_count(7) == 7


def test_drift_detected():
    assert fp.drift_detected(0, 3, False) and fp.drift_detected(0, 0, False)
    assert not fp.drift_detected(0, 0, True) and not fp.drift_detected(1, 3, False)


def test_collector_interface_matches_spec():
    """The interface P3.3 writes: SELECTOR_KEYS, LIMITS, validate(step), collect(env), parse_cards(...)."""
    import inspect
    assert list(inspect.signature(fp.parse_cards).parameters) == \
        ["raws", "base_url", "today", "cap", "search_url", "sel"]
    assert list(inspect.signature(fp.collect).parameters) == ["env"]
    assert list(inspect.signature(fp.validate).parameters) == ["step"]


def test_collect_env_has_the_fields_the_collector_uses():
    import dataclasses

    from scraper0.core import action_plans as ap
    names = [f.name for f in dataclasses.fields(ap.CollectEnv)]
    assert names == ["page", "base_url", "page_url", "today", "limits", "selectors", "pace", "jitter_ms", "randint",
                     "wheel", "wait_ms", "checkpoint", "latch", "count", "time_left", "note", "publish"]


@pytest.mark.parametrize("action", ["search_posts", "recent_activity"])
def test_shipped_plans_collect_steps_validate(action):
    from scraper0 import site_plans
    from scraper0.core import collectors
    plan = site_plans.load("linkedin-com", action)
    (st,) = [s for s in plan["steps"] if s.get("type") == "collect"]
    collectors.validate(st)
    assert st["selectors"] == SEL


# ------------------------------------------------------------------ the clipboard hook is always taken back out

class _HookPage:
    """Records which of the hook scripts ran; `fail` names the scripts that raise (as a moved page does)."""
    url = "https://example.test/search/"

    def __init__(self, fail=()):
        self.calls, self.fail = [], set(fail)

    def evaluate(self, script, *a):
        name = {fp.CLIPBOARD_HOOK_JS: "hook", fp.RESTORE_CLIPBOARD_JS: "restore"}.get(script, "other")
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError("Execution context was destroyed")
        return True


def _hook_run(page, attempt):
    from types import SimpleNamespace
    env = SimpleNamespace(page=page, selectors=SEL, limits={"max_permalinks": 4}, base_url=BASE, page_url=SEARCH,
                          today=TODAY, time_left=lambda: 900.0, latch=lambda: None, checkpoint=lambda: None,
                          publish=lambda r: None)
    run = fp._Run(env)
    run.attempt = attempt
    return run


def _targets():
    return [("ck:K0", {"component_key": "K0"}), ("ck:K1", {"component_key": "K1"})]


def test_hook_restored_after_a_stop_mid_capture():
    page = _HookPage()

    def stop(raw):
        raise PlanError("stopped")
    run = _hook_run(page, stop)
    with pytest.raises(PlanError):
        try:
            run.capture(_targets(), 4, {})
        finally:
            run.unhook()
    assert page.calls == ["hook", "restore"]


def test_hook_restored_after_misses_and_install_failure():
    page = _HookPage()
    run = _hook_run(page, lambda raw: ("miss", None))
    hits: dict = {}
    run.capture(_targets(), 4, hits)
    run.unhook()
    assert hits == {} and run.r["permalink_attempts"] == 2 and page.calls == ["hook", "restore"]
    page = _HookPage(fail={"hook"})              # the hook never went in: no attempt, the restore still runs
    run = _hook_run(page, lambda raw: pytest.fail("no attempt without a hook"))
    run.capture(_targets(), 4, {})
    run.unhook()
    assert page.calls == ["hook", "restore"]


def test_unhook_never_raises_on_a_moved_page():
    page = _HookPage(fail={"restore"})
    _hook_run(page, None).unhook()
    assert page.calls == ["restore"]


def test_permalinks_wraps_capture_in_unhook():
    import inspect
    src = inspect.getsource(fp._Run.permalinks)
    assert re.search(r"try:\s+self\.capture\(.*\)\s+finally:\s+self\.unhook\(\)", src)


def test_hook_covers_every_page_copy_path():
    js = fp.CLIPBOARD_HOOK_JS
    for needle in ('swap(navigator, "clipboard"', 'swap(proto, "writeText"', 'swap(proto, "write"',
                   'swap(Document.prototype, "execCommand"', 'addEventListener("copy", onCopy, true)',
                   "e.preventDefault()", "__scraper0_clipboard_restore"):
        assert needle in js, needle
