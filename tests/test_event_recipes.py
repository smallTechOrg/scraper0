"""The event sites (teameverest-ngo, mybharat-gov-in, ivolunteer-in) run on shipped learned recipes: no code connector.

A recipe is what scraper0 itself learned and an admin checked on staging, kept as data in site_plans/. Startup locks
it (fresh database) or converts a leftover code `fetch_events` in place, so stored items keep their ids.
"""
from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from scraper0 import site_plans
from scraper0.db.models import ActionVersion, Item, Site, SiteAction, now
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
            s.add(Item(id=item_id(site_id, name, "k"), site_id=site_id, action=name, entity_key="event", item_key="k",
                       data={}, content_hash="h", first_seen_at=now(), last_seen_at=now(), updated_at=now(), seen_seq=1))
        s.commit()
    command.upgrade(cfg, "head")
    with eng.begin() as c:
        rows = {(r.site_id, r.name) for r in c.execute(text("SELECT site_id, name FROM site_actions"))}
        assert rows == {("mybharat-gov-in", "fetch_events"), ("other-org", "fetch_events_learned"),
                        ("ivolunteer-in", "fetch_events_learned")}                 # a non-learned one is not touched
        assert c.execute(text("SELECT count(*) FROM items WHERE site_id = 'ivolunteer-in'")).scalar() == 1
        assert {r.action for r in c.execute(text("SELECT action FROM items WHERE site_id = 'mybharat-gov-in'"))} == \
            {"fetch_events"}
        assert c.execute(text("SELECT count(*) FROM items WHERE site_id = 'other-org'")).scalar() == 1   # not an event site
        assert c.execute(text("SELECT count(*) FROM action_versions")).scalar() == 3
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


def _stale_system_lock(site_id: str) -> None:
    """The shipped recipe as an older release left it: same action, locked by the system, a different plan."""
    with session_scope() as s:
        a = s.scalars(select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == "fetch_events")).one()
        v = s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id,
                                                  ActionVersion.version == a.locked_version)).one()
        snap = json.loads(json.dumps(v.implementation_snapshot))
        snap["plans"][0]["plan"]["mapping"]["address"] = "event_address"          # what an earlier release shipped
        v.implementation_snapshot = snap


def test_a_fix_to_a_shipped_recipe_reaches_an_action_the_system_still_owns(app):  # noqa: F811
    _stale_system_lock("mybharat-gov-in")
    assert rx.seed_shipped_recipes() == 1
    with session_scope() as s:
        a = s.scalars(select(SiteAction).where(SiteAction.site_id == "mybharat-gov-in",
                                               SiteAction.name == "fetch_events")).one()
        vs = {v.version: v for v in s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id))}
        assert a.locked_version == 2 and a.status == "locked" and vs[1].status == "retired" and vs[2].status == "locked"
        assert vs[2].implementation_snapshot["plans"][0]["plan"]["mapping"]["address"]["join"]
        assert vs[2].locked_by == "system"
    assert rx.seed_shipped_recipes() == 0                                           # and then it is up to date


def test_an_action_a_person_has_locked_is_never_brought_back_to_the_shipped_recipe(app):  # noqa: F811
    _stale_system_lock("mybharat-gov-in")
    with session_scope() as s:
        a = s.scalars(select(SiteAction).where(SiteAction.site_id == "mybharat-gov-in",
                                               SiteAction.name == "fetch_events")).one()
        s.scalars(select(ActionVersion).where(ActionVersion.action_id == a.id)).one().locked_by = "admin@smalltech.in"
    assert rx.seed_shipped_recipes() == 0
    with session_scope() as s:
        a = s.scalars(select(SiteAction).where(SiteAction.site_id == "mybharat-gov-in",
                                               SiteAction.name == "fetch_events")).one()
        assert a.locked_version == 1                                                # untouched: still the admin's version
