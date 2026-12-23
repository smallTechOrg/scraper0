"""The event sites (teameverest-ngo, mybharat-gov-in, ivolunteer-in) run on shipped learned recipes: no code connector.

A recipe is what scraper0 itself learned and an admin checked on staging, kept as data in site_plans/. Startup locks
it (fresh database) or converts a leftover code `fetch_events` in place, so stored items keep their ids.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from scraper0 import site_plans
from scraper0.db.models import ActionVersion, AIVerdict, Item, ItemChange, Site, SiteAction, Source, now
from scraper0.db.session import session_scope
from scraper0.services import recipe_export as rx
from scraper0.services.sites import item_id
from test_v2 import app, settings  # noqa: F401 - fixtures

SITES = rx.SHIPPED_EVENT_SITES


@pytest.mark.parametrize("site_id", SITES)
def test_shipped_recipe_is_valid_and_carries_no_secret(site_id):
    raw = json.dumps(site_plans.load(site_id, "fetch_events"))
    doc = rx.validate_document(json.loads(raw))
    assert doc["site"]["site_id"] == site_id and doc["action"]["name"] == "fetch_events"
    assert doc["implementation"]["implementation"] == "learned" and doc["implementation"]["plans"]
    assert "AIza" not in raw and "key-address-suggestion" not in raw           # no third-party key in the repo


def test_a_fresh_database_gets_the_three_sites_locked_and_learned(app):  # noqa: F811
    with session_scope() as s:
        for site_id in SITES:
            a = s.scalars(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == "fetch_events")).one()
            assert (a.implementation, a.status, a.locked_version, a.connector) == ("learned", "locked", 1, None)
            v = s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id)).one()
            assert v.status == "locked" and v.locked_by == "system" and v.implementation_snapshot["plans"]
    assert rx.seed_shipped_recipes() == 0                                       # idempotent


def _make_code_action(site_id: str, failures: int = 49) -> str:
    """The database as production has it today: fetch_events is a (broken) code connector with one stored item."""
    link = f"https://example.org/{site_id}/event-1"
    with session_scope() as s:
        a = s.scalars(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == "fetch_events")).one()
        for v in s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id)):
            s.delete(v)
        s.flush()
        a.implementation, a.connector, a.connector_action = "code", "OLDCONNECTOR", "FETCH_EVENTS"
        a.status, a.locked_version, a.consecutive_failures, a.last_item_count = "broken", 1, failures, 1
        a.last_error, a.last_failure_at = "0 valid items (the last run had 1)", now()
        s.add(ActionVersion(action_id=a.id, version=1, status="locked", locked_at=now(), locked_by="system",
                            implementation_snapshot={"implementation": "code", "connector": "OLDCONNECTOR",
                                                     "action": "FETCH_EVENTS"}))
        s.add(Item(id=item_id(site_id, "fetch_events", link), site_id=site_id, action="fetch_events",
                   entity_key="event", item_key=link, data={"name": "Old", "link": link}, content_hash="h",
                   first_seen_at=now(), last_seen_at=now(), updated_at=now(), seen_seq=1))
        s.add(ItemChange(item_id=item_id(site_id, "fetch_events", link), change="created"))
        s.add(AIVerdict(tenant_id="t1", item_id=item_id(site_id, "fetch_events", link), content_hash="h", options_hash="o"))
        s.add(Source(tenant_id="t1", name=f"{site_id}/fetch_events", site_id=site_id, action="fetch_events"))
    return item_id(site_id, "fetch_events", link)


def test_a_leftover_code_connector_is_converted_in_place(app):  # noqa: F811
    ids = {site_id: _make_code_action(site_id) for site_id in SITES}
    assert rx.seed_shipped_recipes() == 3
    with session_scope() as s:
        for site_id in SITES:
            a = s.scalars(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == "fetch_events")).one()
            assert (a.implementation, a.status, a.locked_version, a.connector, a.connector_action) == \
                ("learned", "locked", 2, None, None)
            assert a.consecutive_failures == 0 and a.last_item_count is None      # the next read refreshes
            assert a.last_error is None and a.last_failure_at is None            # the old connector's error is gone
            vs = {v.version: v for v in s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id))}
            assert vs[1].status == "retired" and vs[2].status == "locked" and vs[2].implementation_snapshot["plans"]
            assert s.get(Item, ids[site_id]) is not None                        # same id: #local sees no new item
            assert s.scalars(select(ItemChange).where(ItemChange.item_id == ids[site_id])).all()     # and nothing around it is lost
            assert s.scalars(select(AIVerdict).where(AIVerdict.item_id == ids[site_id])).all()
            assert s.scalars(select(Source).where(Source.site_id == site_id, Source.action == "fetch_events")).all()
    assert rx.seed_shipped_recipes() == 0


def test_a_learned_action_is_never_touched_again(app):  # noqa: F811
    """An admin who repaired or re-locked the action owns it: startup does not put the shipped recipe back."""
    with session_scope() as s:
        a = s.scalars(select(SiteAction).where(SiteAction.site_id == "mybharat-gov-in",
                                               SiteAction.name == "fetch_events")).one()
        s.add(ActionVersion(action_id=a.id, version=2, status="draft", implementation_snapshot={}))
    assert rx.seed_shipped_recipes() == 0
    with session_scope() as s:
        vs = s.scalars(select(ActionVersion).join(SiteAction, SiteAction.id == ActionVersion.action_id)
                       .where(SiteAction.site_id == "mybharat-gov-in")).all()
        assert sorted(v.version for v in vs) == [1, 2]


def test_migration_0006_removes_the_experimental_learned_actions(tmp_path):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    from scraper0.config import REPO_ROOT
    from scraper0.db.models import Base
    eng = create_engine(f"sqlite:///{tmp_path}/m.db")
    Base.metadata.create_all(eng)
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.attributes["connection_engine"] = eng
    command.stamp(cfg, "0005")
    from sqlalchemy.orm import Session
    with Session(eng) as s:
        s.add(Site(site_id="mybharat-gov-in", base_url="https://mybharat.gov.in", name="mybharat.gov.in"))
        s.add(Site(site_id="other-org", base_url="https://other.org", name="other.org"))
        s.add(Site(site_id="ivolunteer-in", base_url="https://www.ivolunteer.in", name="ivolunteer.in"))
        s.flush()
        for site_id, name, impl in (("mybharat-gov-in", "fetch_events", "code"),
                                    ("mybharat-gov-in", "fetch_events_learned", "learned"),
                                    ("other-org", "fetch_events_learned", "learned"),
                                    ("ivolunteer-in", "fetch_events_learned", "code")):
            a = SiteAction(site_id=site_id, name=name, kind="read", mode="list", entity="event", implementation=impl,
                           seed_urls=[], status="locked", locked_version=1)
            s.add(a)
            s.flush()
            s.add(ActionVersion(action_id=a.id, version=1, status="locked", implementation_snapshot={}))
            iid = item_id(site_id, name, "k")
            s.add(Item(id=iid, site_id=site_id, action=name, entity_key="event", item_key="k",
                       data={}, content_hash="h", first_seen_at=now(), last_seen_at=now(), updated_at=now(), seen_seq=1))
            s.add(ItemChange(item_id=iid, change="created"))
            s.add(AIVerdict(tenant_id="t1", item_id=iid, content_hash="h", options_hash="o", selected=True))
            s.add(Source(tenant_id="t1", name=f"{site_id}/{name}", site_id=site_id, action=name))
        s.commit()
    command.upgrade(cfg, "0008")   # these test main's data migrations; later ones (0009+) create tables create_all already made
    with eng.begin() as c:
        rows = {(r.site_id, r.name) for r in c.execute(text("SELECT site_id, name FROM site_actions"))}
        assert rows == {("mybharat-gov-in", "fetch_events"), ("other-org", "fetch_events_learned"),
                        ("ivolunteer-in", "fetch_events_learned")}                 # a non-learned one is not touched
        assert c.execute(text("SELECT count(*) FROM items WHERE site_id = 'ivolunteer-in'")).scalar() == 1
        assert {r.action for r in c.execute(text("SELECT action FROM items WHERE site_id = 'mybharat-gov-in'"))} == \
            {"fetch_events"}
        assert c.execute(text("SELECT count(*) FROM items WHERE site_id = 'other-org'")).scalar() == 1   # not an event site
        assert c.execute(text("SELECT count(*) FROM action_versions")).scalar() == 3
        # what hung off the deleted experimental action goes with it; what hung off everything else stays
        for table, col in (("item_changes", "item_id"), ("ai_verdicts", "item_id")):
            kept = {r[0] for r in c.execute(text(f"SELECT {col} FROM {table}"))}
            assert kept == {item_id("mybharat-gov-in", "fetch_events", "k"), item_id("other-org", "fetch_events_learned", "k"),
                            item_id("ivolunteer-in", "fetch_events_learned", "k")}, table
        assert {(r.site_id, r.action) for r in c.execute(text("SELECT site_id, action FROM sources"))} == {
            ("mybharat-gov-in", "fetch_events"), ("other-org", "fetch_events_learned"), ("ivolunteer-in", "fetch_events_learned")}
    command.stamp(cfg, "0005")                                                  # run it again over the result: nothing more to do
    command.upgrade(cfg, "0008")   # these test main's data migrations; later ones (0009+) create tables create_all already made
    with eng.begin() as c:
        assert c.execute(text("SELECT count(*) FROM site_actions")).scalar() == 3
        assert c.execute(text("SELECT count(*) FROM sources")).scalar() == 3
    command.downgrade(cfg, "0005")


def test_a_second_instance_racing_the_conversion_does_not_crash_startup(app, monkeypatch):  # noqa: F811
    from sqlalchemy.exc import IntegrityError
    _make_code_action("mybharat-gov-in")

    def lost_the_race(*a, **k):
        raise IntegrityError("INSERT", {}, Exception("uq_action_version"))
    monkeypatch.setattr(rx, "import_document", lost_the_race)
    assert rx.seed_shipped_recipes() == 0                                       # nothing raised; the other instance won


def test_a_page_that_failed_makes_a_refresh_fail_and_keeps_the_stored_items(app, monkeypatch):  # noqa: F811
    from scraper0.core import plans
    from scraper0.services import site_runs
    snapshot = {"plans": [{"seed": "https://x.org/", "plan": {}}]}

    for cap in ("page_failed", "short_of_total"):
        def run(plan, fetcher, spec, seed, cap=cap, **k):
            st = plans.RunStats()
            st.truncated.append({"step": "list", "cap": cap, "items": 10, "total": 30})
            return [{"name": "A", "start_time": "2099-01-01T00:00:00.000Z", "link": "https://x.org/a"}], st
        monkeypatch.setattr(plans, "run_plan", run)
        with pytest.raises(site_runs.ScrapeFailed, match=r"incomplete, read 10 of 30"):
            site_runs.run_plans(snapshot, "X", lambda *a, **k: None, ai=None)


def _empty_site(site_id: str):
    """What each site answers when it has no events: teameverest.ngo a page with no event links, the other two their
    search API with no results."""
    from scraper0.core.fetch import HTTPResult
    bodies = {"teameverest-ngo": ("text/html", "<html><body><h1>Events</h1><p>No events this month.</p>"
                                              "<a href='/about'>About</a></body></html>"),
              "mybharat-gov-in": ("application/json", json.dumps({"records": [], "total": 0})),
              "ivolunteer-in": ("application/json", json.dumps({"listingOpportunities": [], "total": 0}))}
    ctype, text = bodies[site_id]

    class Site:
        def request(self, method, url, headers=None, data=None):
            return HTTPResult(200, text, ctype, {})

        def cookie(self, name):
            return None
    return Site()


@pytest.mark.parametrize("site_id", SITES)
def test_a_site_with_no_events_is_an_empty_success_not_a_failure(site_id):
    """A recipe with expect.min_items on its list step fails when the list is empty. These must not: Team Everest
    sat at 49 failures and `broken` for a site that simply had nothing coming up."""
    from scraper0.core import plans
    from scraper0.core.entities import EVENT_SPEC
    doc = site_plans.load(site_id, "fetch_events")
    [entry] = doc["implementation"]["plans"]
    assert all("expect" not in step for step in entry["plan"]["steps"])
    items, st = plans.run_plan(entry["plan"], _empty_site(site_id), EVENT_SPEC, entry["seed"],
                               structured=lambda html, url: [], progress=lambda *a, **k: None, ai=None)
    assert items == [] and st.truncated == []


# ------------------------------------------------------------------ the shipped field mappings, on records like the sites send

def _mapping(site_id: str) -> dict:
    [entry] = site_plans.load(site_id, "fetch_events")["implementation"]["plans"]
    return entry["plan"]["mapping"]


def test_join_mapping_keeps_the_parts_that_have_a_value():
    from scraper0.core.entities import EVENT_SPEC
    from scraper0.core.json_extract import apply_mapping
    m = {"address": {"join": [{"first_of": ["a", "a1"]}, "district", "pin"], "sep": ", "}}
    base = "https://x.org/"
    assert apply_mapping(EVENT_SPEC, {"a": "Hall 3", "district": "Pune", "pin": 411001}, m, base)["address"] == "Hall 3, Pune, 411001"
    assert apply_mapping(EVENT_SPEC, {"a": "", "a1": " Back lane ", "pin": 5}, m, base)["address"] == "Back lane, 5"
    assert apply_mapping(EVENT_SPEC, {"a": None, "district": "", "pin": 272207}, m, base)["address"] == "272207"
    assert apply_mapping(EVENT_SPEC, {"a": "Hall 3", "pin": 0}, m, base)["address"] == "Hall 3"      # 0 counts as empty
    assert "address" not in apply_mapping(EVENT_SPEC, {"a": None, "district": "", "pin": None}, m, base)


def test_mybharat_address_is_built_like_the_old_connector_did():
    """address (or address_1), district, state, pincode: the parts that exist, joined with ", ". Events that only have
    a pincode used to come out with no address at all (the recipe read event_address alone)."""
    from scraper0.core.entities import EVENT_SPEC
    from scraper0.core.json_extract import apply_mapping
    m, base = _mapping("mybharat-gov-in"), "https://mybharat.gov.in/"
    def addr(**rec):
        return apply_mapping(EVENT_SPEC, {"event_name": "X", **rec}, m, base).get("address")
    assert addr(event_address="Hashmi Girls PG College, Amroha", nyf_event_pincode=244221) == "Hashmi Girls PG College, Amroha, 244221"
    assert addr(event_address=None, event_address_1="", district="", state="", nyf_event_pincode=272207) == "272207"
    assert addr(event_address="", event_address_1="Ward 4", district="Bhopal", state="MP", nyf_event_pincode=462001) == "Ward 4, Bhopal, MP, 462001"
    assert addr(event_address="Only a street") == "Only a street"
    assert addr(event_address=None, nyf_event_pincode=None) is None
    assert addr(event_address="Online", nyf_event_pincode=0) == "Online"                 # online events carry a pincode of 0
    assert addr(event_address=None, nyf_event_pincode=0) is None


# ------------------------------------------------------------------ the shipped recipes end to end, on payloads shaped like the live APIs

def _serving(content_type: str, text: str):
    from scraper0.core.fetch import HTTPResult

    class Site:
        def request(self, method, url, headers=None, data=None):
            return HTTPResult(200, text, content_type, {})

        def cookie(self, name):
            return None
    return Site()


def _run_recipe(site_id: str, content_type: str, text: str) -> list[dict]:
    from scraper0.core import plans
    from scraper0.core.entities import EVENT_SPEC
    [entry] = site_plans.load(site_id, "fetch_events")["implementation"]["plans"]
    items, st = plans.run_plan(entry["plan"], _serving(content_type, text), EVENT_SPEC, entry["seed"],
                               structured=lambda html, url: [], progress=lambda *a, **k: None, ai=None)
    assert st.truncated == []
    return items


def test_mybharat_recipe_reads_a_search_response_like_the_site_sends_it():
    def rec(**kw):
        return {"_source": {"event_name": "Yuva Samvad", "event_from_date": "2026-12-18", "event_start_time": "10:00:00",
                            "event_to_date": "2026-12-18", "event_end_time": "13:00:00", "org_name": "Mera Yuva Bharat",
                            "event_link": "https://mybharat.gov.in/pages/event_detail?event_name=Yuva-Samvad&key=1",
                            "image_path": "abc.jpg", "description": "A day for youth.", "event_address": "Govt School, Kanpur",
                            "nyf_event_pincode": "208011", "district": "", "state": "", **kw}}
    body = {"statusCode": 200, "total": 3, "message": "ok", "records": [
        rec(),
        rec(event_name="Pincode only", event_address=None, event_link="https://mybharat.gov.in/pages/event_detail?event_name=P&key=2"),
        rec(event_name="Online", event_address="Online", nyf_event_pincode=0, event_link="https://mybharat.gov.in/pages/event_detail?event_name=O&key=3")]}
    first, pin_only, online = _run_recipe("mybharat-gov-in", "application/json", json.dumps(body))
    assert first["name"] == "Yuva Samvad" and first["link"].endswith("&key=1")
    assert first["start_time"] == "2026-12-18T04:30:00.000Z" and first["end_time"] == "2026-12-18T07:30:00.000Z"   # IST → UTC
    assert first["address"] == "Govt School, Kanpur, 208011" and first["organisation"] == "Mera Yuva Bharat"
    assert first["image"] == "https://cdn-prod.mybharats.in/events/abc.jpg" and first["description"] == "A day for youth."
    assert pin_only["address"] == "208011" and online["address"] == "Online"


def test_ivolunteer_recipe_reads_a_listing_like_the_site_sends_it():
    def opp(**kw):
        return {"Title": "Beach clean", "StartDateTimeValue": "2026-12-30T08:30:00Z", "Location": "Mumbai, MH 400006",
                "OrganizationName": "Fazlani Trust", "ImageURL": "https://cdn0.handsonconnect.org/x.jpg", "Description": "Bring gloves.",
                "LatitudeLongitude": "19.0760,72.8777", "LocationType": "Address", "OccurrenceUrl": "/opportunity/a0C1", **kw}
    body = {"listingOpportunities": json.dumps([opp(), opp(Title="Remote mentoring", Location="Virtual (Virtual)", LocationType="Virtual",
                                                         ImageURL="", OccurrenceUrl="/opportunity/a0C2")]),
            "totalOccurrences": 2, "occurrencesMore": 0}
    real, virtual = _run_recipe("ivolunteer-in", "application/json", json.dumps(body))
    assert real["name"] == "Beach clean" and real["link"] == "https://www.ivolunteer.in/opportunity/a0C1"
    assert real["start_time"] == "2026-12-30T08:30:00.000Z" and real["address"] == "Mumbai, MH 400006"
    assert real["organisation"] == "Fazlani Trust" and real["image"].endswith("/x.jpg") and not real.get("is_online")
    for it in (real, virtual):                       # the combined "lat,lon" string must not become two wrong numbers
        assert it.get("latitude") is None and it.get("longitude") is None
    assert virtual["is_online"] is True              # LocationType "Virtual" is online
    logo = "https://cdn0.handsonconnect.org/00006c/images/Logos%2BIcons-%20iVolunteer/iVolunteer%20Logo.png"
    assert real["image"] == "https://cdn0.handsonconnect.org/x.jpg"       # an image of its own is kept ...
    assert virtual["image"] == logo                                        # ... none gets the site's logo, as the connector gave it


def test_a_boolean_field_reads_virtual_and_online_as_true():
    from scraper0.core.entities import EVENT_SPEC
    for v, want in (("Virtual", True), ("online", True), (True, True), ("Address", False), ("", False), (False, False), ("false", False)):
        assert EVENT_SPEC.coerce("is_online", v, "https://x.org/") is want, v


def test_the_shipped_recipes_are_seeded_inside_the_instance_lock(app, monkeypatch):  # noqa: F811
    """Instances that start together must seed one after the other (a real lock on PostgreSQL), or each locks a version."""
    from scraper0 import bootstrap
    events = []

    class Recording:
        def __init__(self, key): self.key = key
        def __enter__(self): events.append(("enter", self.key))
        def __exit__(self, *a): events.append(("exit", self.key))
    monkeypatch.setattr(bootstrap, "one_instance_at_a_time", lambda key: Recording(key))
    monkeypatch.setattr(rx, "seed_shipped_recipes", lambda: events.append(("seeding", None)) or 0)
    bootstrap.seed()
    assert events == [("enter", bootstrap.SHIPPED_RECIPES_LOCK), ("seeding", None), ("exit", bootstrap.SHIPPED_RECIPES_LOCK)]
    assert bootstrap.SHIPPED_RECIPES_LOCK != 735001                              # not migrate()'s lock


# ------------------------------------------------------------------ migration 0007: the logo default reaches an action that already converted

LOGO = "https://cdn0.handsonconnect.org/00006c/images/Logos%2BIcons-%20iVolunteer/iVolunteer%20Logo.png"      # iVolunteer's current logo (the one the connector used was deleted from its CDN)
DEAD_LOGO = "https://cdn0.handsonconnect.org/00006c/images/__thumbs/Square%20logo_green.png/Square%20logo_green__300x300.png"


def _migrate_0007(tmp_path, setup):
    """Build the schema at 0006, run `setup(session)`, upgrade to head, return (engine, rows of action_versions)."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from scraper0.config import REPO_ROOT
    from scraper0.db.models import Base
    tmp_path.mkdir(parents=True, exist_ok=True)
    eng = create_engine(f"sqlite:///{tmp_path}/m.db")
    Base.metadata.create_all(eng)
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.attributes["connection_engine"] = eng
    command.stamp(cfg, "0006")
    with Session(eng) as s:
        s.add(Site(site_id="ivolunteer-in", base_url="https://www.ivolunteer.in", name="ivolunteer.in"))
        s.add(Site(site_id="other-org", base_url="https://other.org", name="other.org"))
        s.flush()
        setup(s)
        s.commit()
    command.upgrade(cfg, "0008")   # these test main's data migrations; later ones (0009+) create tables create_all already made
    return cfg, eng


def _learned_action(s, site_id="ivolunteer-in", locked_by="system", implementation="learned", status="locked", plan_extra=None):
    a = SiteAction(site_id=site_id, name="fetch_events", kind="read", mode="list", entity="event", implementation=implementation,
                   seed_urls=[], status=status, locked_version=2, consecutive_failures=7, last_error="boom",
                   last_item_count=20, last_scraped_at=now())
    s.add(a)
    s.flush()
    plan = {"plan_version": 1, "steps": [], "mapping": {"name": "Title"}, **(plan_extra or {})}
    s.add(ActionVersion(action_id=a.id, version=1, status="retired", implementation_snapshot={"implementation": "code"}))
    s.add(ActionVersion(action_id=a.id, version=2, status="locked", locked_by=locked_by,
                        implementation_snapshot={"implementation": "learned", "plans": [{"seed": "https://x/", "plan": plan}]}))
    return a


def _versions(eng, site_id="ivolunteer-in"):
    from sqlalchemy import text
    with eng.begin() as c:
        rows = c.execute(text("SELECT v.version, v.status, v.locked_by, v.implementation_snapshot FROM action_versions v "
                              "JOIN site_actions a ON a.id = v.action_id WHERE a.site_id = :s ORDER BY v.version"), {"s": site_id}).all()
        act = c.execute(text("SELECT locked_version, status, consecutive_failures, last_error, last_item_count, last_scraped_at "
                             "FROM site_actions WHERE site_id = :s"), {"s": site_id}).first()
    return [(r.version, r.status, r.locked_by, json.loads(r.implementation_snapshot) if isinstance(r.implementation_snapshot, str)
             else r.implementation_snapshot) for r in rows], act


def test_migration_0007_adds_the_default_image_as_the_next_locked_version(tmp_path):
    cfg, eng = _migrate_0007(tmp_path, lambda s: _learned_action(s))
    versions, act = _versions(eng)
    assert [(v, st) for v, st, _, _ in versions] == [(1, "retired"), (2, "retired"), (3, "locked")]
    new = versions[2][3]["plans"][0]["plan"]
    assert new["defaults"] == {"image": LOGO} and new["mapping"] == {"name": "Title"}      # the rest is a copy
    assert versions[2][2] == "system"
    assert (act.locked_version, act.status, act.consecutive_failures, act.last_error) == (3, "locked", 0, None)
    assert act.last_item_count is None and act.last_scraped_at is None                       # the next read refreshes
    from alembic import command
    command.stamp(cfg, "0006")                                                              # run it again: nothing more to add
    command.upgrade(cfg, "0008")   # these test main's data migrations; later ones (0009+) create tables create_all already made
    assert [(v, st) for v, st, _, _ in _versions(eng)[0]] == [(1, "retired"), (2, "retired"), (3, "locked")]


def test_migration_0007_also_removes_the_bad_coordinates_mapping_staging_holds(tmp_path):
    def setup(s):
        a = _learned_action(s, plan_extra={"mapping": {"name": "Title", "latitude": "LatitudeLongitude", "longitude": "LatitudeLongitude"}})
        b = _learned_action(s, site_id="other-org", plan_extra={"mapping": {"latitude": "lat", "longitude": "lon"}})
        assert a.id != b.id
    _, eng = _migrate_0007(tmp_path, setup)
    versions, _ = _versions(eng)
    assert versions[-1][3]["plans"][0]["plan"]["mapping"] == {"name": "Title"}                 # the exact bad mapping went
    assert versions[-1][3]["plans"][0]["plan"]["defaults"] == {"image": LOGO}
    other, _ = _versions(eng, "other-org")
    assert [(v, st) for v, st, _, _ in other] == [(1, "retired"), (2, "locked")]               # another site: untouched
    assert other[1][3]["plans"][0]["plan"]["mapping"] == {"latitude": "lat", "longitude": "lon"}
    cfg, eng2 = _migrate_0007(tmp_path / "has_default", lambda s: _learned_action(s, plan_extra={
        "defaults": {"image": LOGO}, "mapping": {"latitude": "LatitudeLongitude", "longitude": "LatitudeLongitude"}}))
    v2, _ = _versions(eng2)
    assert [(v, st) for v, st, _, _ in v2] == [(1, "retired"), (2, "retired"), (3, "locked")]   # a default is not enough: the mapping goes too
    assert "latitude" not in v2[2][3]["plans"][0]["plan"]["mapping"]


def test_migration_0007_leaves_alone_what_it_should(tmp_path):
    def setup(s):
        _learned_action(s, locked_by="admin@smalltech.in")                      # a person locked this version: theirs
        _learned_action(s, site_id="other-org")                                 # another site
    _, eng = _migrate_0007(tmp_path, setup)
    assert [(v, st) for v, st, _, _ in _versions(eng)[0]] == [(1, "retired"), (2, "locked")]
    other, _ = _versions(eng, "other-org")
    assert [(v, st) for v, st, _, _ in other] == [(1, "retired"), (2, "locked")]
    assert "defaults" not in other[1][3]["plans"][0]["plan"]
    _, eng2 = _migrate_0007(tmp_path / "again", lambda s: _learned_action(s, plan_extra={"defaults": {"image": "https://x/own.png"}}))
    assert [(v, st) for v, st, _, _ in _versions(eng2)[0]] == [(1, "retired"), (2, "locked")]   # already has a default
    _, eng3 = _migrate_0007(tmp_path / "code", lambda s: _learned_action(s, implementation="code"))
    assert [(v, st) for v, st, _, _ in _versions(eng3)[0]] == [(1, "retired"), (2, "locked")]   # not converted yet: seeding does it
    _, eng4 = _migrate_0007(tmp_path / "none", lambda s: None)                                  # no such action: no error
    assert _versions(eng4)[1] is None


def test_migration_0008_replaces_the_deleted_logo_url_staging_holds(tmp_path):
    """Staging ran the first 0007, which shipped the logo URL iVolunteer has since deleted."""
    _, eng = _migrate_0007(tmp_path, lambda s: _learned_action(s, plan_extra={"defaults": {"image": DEAD_LOGO}}))
    versions, act = _versions(eng)
    assert [(v, st) for v, st, _, _ in versions] == [(1, "retired"), (2, "retired"), (3, "locked")]
    assert versions[2][3]["plans"][0]["plan"]["defaults"] == {"image": LOGO}
    assert versions[2][3]["plans"][0]["plan"]["mapping"] == {"name": "Title"}                  # the rest is a copy
    assert act.locked_version == 3 and act.last_scraped_at is None
    # a person's lock, and a default that is not the dead URL, are left alone
    _, eng2 = _migrate_0007(tmp_path / "admin", lambda s: _learned_action(s, locked_by="admin@smalltech.in",
                                                                         plan_extra={"defaults": {"image": DEAD_LOGO}}))
    assert [(v, st) for v, st, _, _ in _versions(eng2)[0]] == [(1, "retired"), (2, "locked")]
    _, eng3 = _migrate_0007(tmp_path / "own", lambda s: _learned_action(s, plan_extra={"defaults": {"image": "https://x/own.png"}}))
    assert [(v, st) for v, st, _, _ in _versions(eng3)[0]] == [(1, "retired"), (2, "locked")]


def test_the_shipped_default_image_is_not_the_deleted_logo():
    plan = site_plans.load("ivolunteer-in", "fetch_events")["implementation"]["plans"][0]["plan"]
    assert plan["defaults"] == {"image": LOGO} and plan["defaults"]["image"] != DEAD_LOGO
