"""Listings the learner used to give up on, each against an offline fake site:
- detail links whose path names the entity in a form the fixed hint didn't know ("/programmes/x", "/Events_details/7");
- detail links with no entity word at all, recognised because the listing repeats their shape;
- a listing that describes every item in its own structured data (JSON-LD ItemList), with no useful detail pages."""
import json

from scraper0.core import plans
from scraper0.core.crawler import _repeated_patterns
from scraper0.core.entities import EVENT_SPEC
from scraper0.events.engine import EVENT_LINK_HINT
from scraper0.services import site_runs


def event_ld(name, date, venue, url=None, image=None):
    d = {"@context": "https://schema.org", "@type": "Event", "name": name, "startDate": date,
         "location": {"@type": "Place", "name": venue, "address": venue}}
    if url:
        d["url"] = url
    if image:
        d["image"] = image
    return d


def page(body="", ld=None, title="Site"):
    script = f'<script type="application/ld+json">{json.dumps(ld)}</script>' if ld is not None else ""
    return f"<html><head><title>{title}</title>{script}</head><body><nav><a href='/'>Home</a>" \
           f"<a href='/about/team'>Team</a><a href='/contact'>Contact</a></nav>{body}" \
           "<p>Our centre hosts talks, films, exhibitions and performances that are open to everyone.</p></body></html>"


class Site:
    """GET-only fake site; request() comes from conftest's request_via_get."""
    from conftest import no_cookie as cookie, request_via_get as request  # noqa: E402

    render = None

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url):
        self.calls.append(url)
        p = self.pages.get(url)
        return (p, "text/html") if p is not None else None


# ------------------------------------------------------------------ detail links

def test_detail_hint_comes_from_the_entitys_own_words():
    for path in ("/programmes/exhibition-seeds-hope", "/Events_details/1502", "/index.php/event-page/?event_id=11",
                 "/meetups/run-club", "/events/abc"):
        assert EVENT_LINK_HINT.search(path), path
    for path in ("/about", "/programmes", "/history", "/contact"):
        assert not EVENT_LINK_HINT.search(path), path


def test_a_shape_the_listing_repeats_is_its_items_but_site_pages_are_not():
    links = [f"https://c.x/shows/s{i}" for i in range(5)] + ["https://c.x/about/team", "https://c.x/contact",
                                                            "https://c.x/press/2024", "https://c.x/press/2025"]
    assert _repeated_patterns(links) == {"/shows/*"}


SHOWS = {f"s{i}": (f"Open Mic Night {i}", f"2099-03-{10 + i:02d}T19:00:00+05:30", f"Hall {i}, Delhi") for i in range(5)}


def shows_site():
    listing = page("".join(f'<div class="card"><a href="/shows/{s}">{v[0]}</a></div>' for s, v in SHOWS.items()))
    pages = {"https://c.x/whats-new": listing}
    for s, (name, date, venue) in SHOWS.items():
        pages[f"https://c.x/shows/{s}"] = page(f"<h1>{name}</h1>", ld=event_ld(name, date, venue))
    pages["https://c.x/about/team"] = page("<h1>Our team</h1>")
    return Site(pages)


def test_detail_links_without_an_entity_word_are_followed_when_the_listing_repeats_their_shape():
    from scraper0.events.engine import Engine, Options
    site = shows_site()
    events = Engine(site, llm=None).run(["https://c.x/whats-new"], Options(
        portal="WEB", include_past=True, include_online=True, learn=True, use_llm_extraction=False))["events"]
    assert sorted(e["name"] for e in events) == sorted(v[0] for v in SHOWS.values())
    assert "https://c.x/about/team" not in site.calls           # a one-off site page is not an item


# ------------------------------------------------------------------ listing that describes its items

class NoAI:
    calls = 0
    last_usage = None

    def text_fn(self, purpose):
        def refuse(prompt):
            raise AssertionError("no AI may be used")
        return refuse


class Rep:
    def __call__(self, *a, **k):
        pass

    def cancelled(self):
        return False


ITEMS = [("Poetry Open Mic", "2099-05-01T18:30:00+05:30", "Cafe One, Mumbai"),
         ("Board Games Meetup", "2099-05-02T16:00:00+05:30", "Library Hall, Mumbai"),
         ("Heritage Walk: Fort", "2099-05-03T07:00:00+05:30", "Flora Fountain, Mumbai")]


def item_list_site():
    ld = {"@context": "https://schema.org", "@type": "ItemList", "itemListElement": [
        {"@type": "ListItem", "position": n + 1,
         "item": event_ld(name, date, venue, url=f"https://m.x/{code}", image=f"https://img.m.x/{code}.jpg")}
        for n, ((name, date, venue), code) in enumerate(zip(ITEMS, ("k3j2a1", "q9w8e7", "z5x4c3")))]}
    # the item pages are app shells: nothing to read without a browser
    pages = {"https://m.x/mumbai": page("<div id='root'></div>", ld=ld)}
    for code in ("k3j2a1", "q9w8e7", "z5x4c3"):
        pages[f"https://m.x/{code}"] = "<html><body><div id='app'></div><script src='/app.js'></script></body></html>"
    return Site(pages)


def test_a_listing_that_describes_its_items_in_structured_data_becomes_a_list_only_plan(monkeypatch):
    site = item_list_site()
    monkeypatch.setattr(site_runs, "_fetcher", lambda: site)
    snap = site_runs.learn_plans(["https://m.x/mumbai"], "WEB", Rep(), NoAI())
    [entry] = snap["plans"]
    steps = entry["plan"]["steps"]
    assert [s["id"] for s in steps] == ["list"] and steps[0]["items"] == {"structured": {}}

    site.calls.clear()
    items, st = plans.run_plan(entry["plan"], site, EVENT_SPEC, entry["seed"], structured=site_runs._structured("WEB"))
    assert sorted(i["name"] for i in items) == sorted(n for n, _, _ in ITEMS)
    assert all(i["link"].startswith("https://m.x/") and i["image"] and i["address"] for i in items)
    assert st.ai_calls == 0 and site.calls == ["https://m.x/mumbai"]       # one request, no detail pages


def test_structured_items_need_a_structured_reader():
    plan = plans.from_list_structured("https://m.x/mumbai")
    site = item_list_site()
    try:
        plans.run_plan(plan, site, EVENT_SPEC, "https://m.x/mumbai", structured=None)
    except plans.PlanError as e:
        assert "structured" in str(e)
    else:
        raise AssertionError("expected PlanError")


# ------------------------------------------------------------------ listing that shares its items' URL shape

PROGRAMMES = {"seeds-hope": ("Exhibition: Seeds of Hope", "2099-06-01T11:00:00+05:30", "Art Gallery, IIC"),
              "us-midterms": ("Talk: US Midterms", "2099-06-02T18:30:00+05:30", "Seminar Hall, IIC"),
              "film-club": ("Film Club: Pather Panchali", "2099-06-03T18:00:00+05:30", "Auditorium, IIC")}


def programmes_site():
    listing = page("".join(f'<a href="/programmes/{s}">{v[0]}</a>' for s, v in PROGRAMMES.items())
                   + '<a href="/programmes/current">Current</a><a href="/programmes/webcasts">Webcasts</a>')
    pages = {"https://i.x/programmes/current": listing,
             "https://i.x/programmes/webcasts": page("<h1>Webcasts</h1><p>Recordings of past talks.</p>")}
    for s, (name, date, venue) in PROGRAMMES.items():
        pages[f"https://i.x/programmes/{s}"] = page(f"<h1>{name}</h1>", ld=event_ld(name, date, venue))
    return Site(pages)


def test_a_listing_whose_items_share_its_own_url_shape_still_gets_a_detail_plan(monkeypatch):
    site = programmes_site()
    monkeypatch.setattr(site_runs, "_fetcher", lambda: site)
    snap = site_runs.learn_plans(["https://i.x/programmes/current"], "WEB", Rep(), NoAI())
    [entry] = snap["plans"]
    assert [s["id"] for s in entry["plan"]["steps"]] == ["list", "detail"]
    items, st = plans.run_plan(entry["plan"], site, EVENT_SPEC, entry["seed"], structured=site_runs._structured("WEB"))
    assert sorted(i["name"] for i in items) == sorted(v[0] for v in PROGRAMMES.values())
    assert st.ai_calls == 0


def test_list_only_plan_reads_an_items_own_page_only_for_fields_the_listing_lacks(monkeypatch):
    ld = {"@context": "https://schema.org", "@type": "ItemList", "itemListElement": [
        {"@type": "ListItem", "position": n + 1, "item": event_ld(f"Talk {n}", f"2099-07-0{n + 1}T18:00:00+05:30",
                                                                    f"Hall {n}", url=f"https://h.x/event/{n}",
                                                                    image="https://h.x/i/a.jpg" if n == 0 else None)}
        for n in range(4)]}
    pages = {"https://h.x/": page("<div>Upcoming</div>", ld=ld)}
    for n in range(4):
        pages[f"https://h.x/event/{n}"] = (f'<html><head><meta property="og:image" content="https://h.x/i/{n}.jpg">'
                                           f"</head><body><h1>Talk {n}</h1></body></html>")
    site = Site(pages)
    monkeypatch.setattr(site_runs, "_fetcher", lambda: site)
    snap = site_runs.learn_plans(["https://h.x/"], "WEB", Rep(), NoAI())
    plan = snap["plans"][0]["plan"]
    assert [s["id"] for s in plan["steps"]] == ["list", "fill"] and plan["steps"][1]["missing"] == ["image"]
    site.calls.clear()
    items, st = plans.run_plan(plan, site, EVENT_SPEC, "https://h.x/", structured=site_runs._structured("WEB"))
    assert {i["name"]: i["image"] for i in items} == {"Talk 0": "https://h.x/i/a.jpg", "Talk 1": "https://h.x/i/1.jpg",
                                                      "Talk 2": "https://h.x/i/2.jpg", "Talk 3": "https://h.x/i/3.jpg"}
    assert "https://h.x/event/0" not in site.calls and st.ai_calls == 0     # it already had a picture


def test_pages_repeating_the_listings_structured_data_do_not_hide_that_the_listing_is_enough(monkeypatch):
    """Site pages ("/index.php/cafe/", "/index.php/about/" …) each embed the same upcoming-events JSON-LD: the
    learn reads every event several times, but the listing alone still describes them all."""
    ld = {"@context": "https://schema.org", "@graph": [
        event_ld(f"Play {n}", f"2099-08-0{n + 1}T19:00:00+05:30", "Lamp Hall", url=f"https://l.x/index.php/event-page/?event_id={n}",
                 image=f"https://l.x/i/{n}.jpg") for n in range(5)]}
    nav = "".join(f'<a href="/index.php/{p}/">{p}</a>' for p in ("cafe", "about", "venue", "contact", "faq"))
    pages = {"https://l.x/": page(nav, ld=ld)}
    for p_ in ("cafe", "about", "venue", "contact", "faq"):
        pages[f"https://l.x/index.php/{p_}/"] = page(nav, ld=ld)
    for n in range(5):
        pages[f"https://l.x/index.php/event-page/?event_id={n}"] = page(f"<h1>Play {n}</h1>", ld=ld)
    site = Site(pages)
    monkeypatch.setattr(site_runs, "_fetcher", lambda: site)
    plan = site_runs.learn_plans(["https://l.x/"], "WEB", Rep(), NoAI())["plans"][0]["plan"]
    assert [s["id"] for s in plan["steps"]] == ["list"]
    items, _ = plans.run_plan(plan, site, EVENT_SPEC, "https://l.x/", structured=site_runs._structured("WEB"))
    assert sorted(i["link"] for i in items) == sorted(f"https://l.x/index.php/event-page/?event_id={n}" for n in range(5))
