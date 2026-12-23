"""v2 sites & actions (spec/api-v2.md) end-to-end over HTTP: onboarding, learn/lock/contract, reads with freshness and
the shared store, per-tenant AI verdicts, lookups, idempotent writes. Offline: fake fetcher, fake connectors, fake AI."""
import json
import re
import threading
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from zer0_fake import sign_in

from scraper0.config import get_settings
from scraper0.core.dates import IST, to_iso
from scraper0.core.llm import LLMResult
from scraper0.core.render import RenderResult
from scraper0.db.models import Item, Job, WriteRecord
from scraper0.db.session import session_scope

H = {"X-Requested-With": "scraper0"}
ADMIN = "root@example.com"


# ------------------------------------------------------------------ fixtures / helpers

@pytest.fixture
def settings(monkeypatch):
    return get_settings()


@pytest.fixture
def app(settings):
    from scraper0.api import routes_public
    from scraper0.api.app import create_app
    from scraper0.bootstrap import seed
    routes_public._rl.clear()
    seed()
    return create_app(run_startup=False)


@pytest.fixture
def thread_mode(settings, monkeypatch):
    monkeypatch.setattr(settings, "job_mode", "thread")


def login(app) -> TestClient:
    return sign_in(app, ADMIN, "admin")


def onboard(app, admin, slug):
    ar = TestClient(app).post("/v1/access-requests", json={"name": "A", "email": f"a@{slug}.org", "organisation": slug})
    r = admin.post(f"/v1/admin/access-requests/{ar.json()['data']['id']}/approve", json={"slug": slug}, headers=H)
    assert r.json()["data"]["admin"]["email"] == f"a@{slug}.org"
    c = sign_in(app, f"a@{slug}.org", "editor")
    key = c.post("/v1/api-keys", json={"name": "k"}, headers=H).json()["data"]["key"]
    return c, TestClient(app, headers={"X-API-Key": key})


@pytest.fixture
def tenants(app):
    admin = login(app)
    acme, acme_key = onboard(app, admin, "acme")
    zed, zed_key = onboard(app, admin, "zed")
    return {"admin": admin, "acme": acme, "acme_key": acme_key, "zed": zed, "zed_key": zed_key}


def add_shared_ai(admin):
    r = admin.post("/v1/admin/ai/providers", headers=H, json={"name": "router0", "model": "claude-haiku-5-5",
                                                               "api_key": "r0_secret_value_1234"})
    assert r.status_code == 201, r.text


def day(n: int, hh: int = 7, mm: int = 0) -> str:
    d = datetime.now(IST).replace(hour=hh, minute=mm, second=0, microsecond=0) + timedelta(days=n)
    return to_iso(d)


def ymd(n: int) -> str:
    return (datetime.now(IST) + timedelta(days=n)).date().isoformat()


def ev(i, name, start, online=False, desc="Bring water."):
    return {"name": name, "image": f"https://cdn.x/{i}.jpg", "portal": "TEAMEVEREST", "start_time": start,
            "end_time": None, "address": "Online" if online else f"Park {i}, Bengaluru",
            "link": f"https://www.teameverest.ngo/events/{i}", "organisation": "Team Everest", "type": "OTHER",
            "description": desc, "is_online": online}


class FakeConnector:
    """Stands in for a connector action: returns `events`, raises, or blocks until released."""
    def __init__(self, events=None):
        self.events, self.calls, self.fail, self.gate = events or [], 0, None, None

    def __call__(self, data, ctx):
        from scraper0.connectors.base import ConnectorError
        self.calls += 1
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.fail:
            raise ConnectorError(self.fail)
        return {"events": [dict(e) for e in self.events]}


@pytest.fixture
def everest(app, monkeypatch):
    """teameverest-ngo/fetch_events backed by a fake connector. The shipped action is a learned recipe; these tests
    are about how scraper0 refreshes, stores and serves a list action, so the action is pointed at a connector that
    returns what the test says (or fails, or blocks)."""
    from scraper0.connectors import base
    from scraper0.db.models import ActionVersion
    f = FakeConnector([ev(1, "Lake Cleanup", day(1)), ev(2, "Tree Planting", day(3)), ev(3, "Waste Webinar", day(2), True),
                       ev(4, "Old Drive", day(-3)), ev(5, "Dawn Walk", day(0, 0, 30))])
    monkeypatch.setitem(base._REGISTRY, "TESTEVENTS", base.Connector(
        name="TESTEVENTS", source="EVENT_PORTAL", description="test double", actions={"FETCH_EVENTS": f}))
    snapshot = {"implementation": "code", "connector": "TESTEVENTS", "action": "FETCH_EVENTS"}
    with session_scope() as s:
        a = s.scalars(select_action("teameverest-ngo", "fetch_events")).one()
        a.implementation, a.connector, a.connector_action = "code", "TESTEVENTS", "FETCH_EVENTS"
        for v in s.query(ActionVersion).filter(ActionVersion.action_id == a.id):
            v.implementation_snapshot = snapshot
    return f


def read(c, site="teameverest-ngo", action="fetch_events", **body):
    return c.post(f"/v2/sites/{site}/actions/{action}/read", json=body)


def wait_jobs():
    for _ in range(200):
        with session_scope() as s:
            if not s.query(Job).filter(Job.status.in_(["queued", "running"])).count():
                return
        time.sleep(0.05)
    raise AssertionError("jobs still running")


# ------------------------------------------------------------------ sites

def test_site_id_derivation():
    from scraper0.services.sites import parse_base_url
    assert parse_base_url("https://www.teameverest.ngo/events?x=1") == ("teameverest-ngo", "https://www.teameverest.ngo",
                                                                        "teameverest.ngo")
    assert parse_base_url("https://karmana.in/anything")[0] == "karmana-in"
    assert parse_base_url("http://Sub.Example.co.uk:8080/")[0] == "sub-example-co-uk-8080"


def test_create_site_reuses_existing_and_seeded_actions(app, tenants):
    acme, zed = tenants["acme"], tenants["zed"]
    r = acme.post("/v2/sites", json={"base_url": "https://karmana.in/anything"}, headers=H)
    assert r.status_code == 201 and r.json()["existing"] is False
    site = r.json()["data"]
    assert site["site_id"] == "karmana-in" and site["base_url"] == "https://karmana.in" and site["actions"] == []
    assert site["created_by_tenant"] == "acme"
    r = zed.post("/v2/sites", json={"base_url": "http://www.karmana.in/"}, headers=H)       # another tenant: same site
    assert r.status_code == 200 and r.json()["existing"] is True and r.json()["data"]["site_id"] == "karmana-in"
    assert acme.post("/v2/sites", json={"base_url": "ftp://x"}, headers=H).json()["error"]["code"] == "invalid_input"
    assert tenants["acme_key"].post("/v2/sites", json={"base_url": "https://a.org"}).status_code == 403   # not an admin

    from scraper0.bootstrap import seed
    seed()                                                                                  # idempotent
    sites = {s["site_id"]: s for s in acme.get("/v2/sites").json()["data"]}
    assert {"teameverest-ngo", "mybharat-gov-in", "ivolunteer-in", "smartoneblr-com", "karmana-in"} <= set(sites)
    assert sites["smartoneblr-com"]["actions"] == [                                       # action plans, as drafts
        {"name": "report_issue", "kind": "write", "mode": "write", "status": "draft", "run_on": "cloud"},
        {"name": "track_issue", "kind": "read", "mode": "lookup", "status": "draft", "run_on": "cloud"}]
    assert [s["site_id"] for s in acme.get("/v2/sites?q=bharat").json()["data"]] == ["mybharat-gov-in"]
    a = acme.get("/v2/sites/teameverest-ngo/actions/fetch_events").json()["data"]
    assert a["implementation"] == "learned" and a["locked_version"] == 1 and a["status"] == "locked"      # no code connector
    [v] = acme.get("/v2/sites/teameverest-ngo/actions/fetch_events/versions").json()["data"]
    assert v["status"] == "locked" and v["locked_by"] == "system"
    assert v["implementation_snapshot"]["implementation"] == "learned" and v["implementation_snapshot"]["plans"]
    assert acme.get("/v2/sites/smartoneblr-com/actions/report_issue/contract").status_code == 404   # not locked
    assert acme.post("/v2/sites/smartoneblr-com/actions/report_issue/versions/1/lock", headers=H).status_code == 200
    c = acme.get("/v2/sites/smartoneblr-com/actions/report_issue/contract").json()["data"]
    assert c["kind"] == "write" and c["endpoint"].endswith("/v2/sites/smartoneblr-com/actions/report_issue/write")
    assert "Idempotency-Key" in c["curl"] and "$SCRAPER0_API_KEY" in c["curl"] and '"category"' in c["curl"]


def test_error_codes(app, tenants, portal_code):
    acme = tenants["acme_key"]
    assert read(acme, site="nope-org").json()["error"]["code"] == "site_not_onboarded"
    assert read(acme, action="nope").json()["error"]["code"] == "action_not_available"
    assert tenants["acme"].get("/v2/sites/nope-org").status_code == 404
    tenants["acme"].post("/v2/sites", json={"base_url": "https://acts.org"}, headers=H)
    r = tenants["acme"].post("/v2/sites/acts-org/actions", json={"name": "fetch_events", "kind": "read"}, headers=H)
    assert r.status_code == 201 and r.json()["data"]["status"] == "draft"
    assert tenants["acme"].post("/v2/sites/acts-org/actions", json={"name": "fetch_events"}, headers=H).json()[
        "error"]["code"] == "action_exists"
    assert tenants["acme"].post("/v2/sites/acts-org/actions", json={"name": "x", "seed_urls": ["https://other.org/"]},
                                headers=H).json()["error"]["code"] == "invalid_input"
    r = read(acme, site="acts-org")                                                         # no locked version yet
    assert r.status_code == 404 and r.json()["error"]["code"] == "action_not_available"
    assert tenants["acme"].get("/v2/sites/acts-org/actions/fetch_events/contract").json()["error"]["code"] == \
        "action_not_available"
    assert read(acme, options={"from": "26-11-2026"}).json()["error"]["code"] == "invalid_input"
    assert read(acme, timeout_s=999).json()["error"]["code"] == "invalid_input"
    assert read(acme, site=PORTAL_SITE, action="report").json()["error"]["code"] == "invalid_input"     # a write
    assert TestClient(app).get("/v2/sites").json()["error"]["code"] == "unauthenticated"


# ------------------------------------------------------------------ learned JSON-API site: learn → lock → contract → read

def activity(i, name, n, time_, addr, online=False, desc=None):
    return {"id": f"act-{i:04d}", "name": name, "description": desc or f"<p>Join {name}</p>", "date": ymd(n),
            "start_time": time_, "media_urls": [f"/files/{i}.webp"],
            "location": {"address": addr, "latitude": 12.9, "longitude": 77.6, "is_online": online}}


SHELL = '<html><head><title>Acts</title></head><body><div id="root"></div><script src="/m.js"></script></body></html>'


class ActsSite:
    """A React site: the HTML is a shell; the page calls /api/activities."""
    def __init__(self):
        self.acts = [activity(1, "Ulsoor Lake Cleanup", 2, "07:00", "Ulsoor Lake"),
                     activity(2, "Cubbon Tree Walk", 4, "16:45", "Cubbon Park"),
                     activity(3, "Waste Policy Webinar", 5, "18:00", "Online", online=True)]
        self.renders = 0

    def fetcher(self):
        site = self

        class F:
            from conftest import no_cookie as cookie, request_via_get as request  # noqa: E402
            render_hosts = set()

            def get(self, url):
                if url in ("https://acts.org", "https://acts.org/"):
                    return SHELL, "text/html"
                if url == "https://acts.org/api/activities":
                    return json.dumps(site.acts), "application/json"
                return None

            def render(self, url):
                site.renders += 1
                cards = "".join(f'<a href="/activities?activity_id={a["id"]}">{a["name"]}</a>' for a in site.acts)
                from conftest import json_calls
                jr = [("https://acts.org/api/activities", json.dumps(site.acts))]
                return RenderResult(html=f"<html><body>{cards}</body></html>", final_url=url, json_responses=jr,
                                    requests=json_calls(jr))
        return F()


@pytest.fixture
def acts(monkeypatch):
    site = ActsSite()
    monkeypatch.setattr("scraper0.jobs.execute._fetcher", site.fetcher)
    return site


def test_learn_lock_contract_and_read_from_snapshot(app, tenants, acts):
    acme, key = tenants["acme"], tenants["acme_key"]
    acme.post("/v2/sites", json={"base_url": "https://acts.org"}, headers=H)
    acme.post("/v2/sites/acts-org/actions", json={"name": "fetch_events", "kind": "read", "entity": "event"}, headers=H)
    r = acme.post("/v2/sites/acts-org/actions/fetch_events/learn", headers=H)
    assert r.status_code == 202 and r.json()["data"]["version"] == 1
    job = acme.get(f"/v1/jobs/{r.json()['data']['job_id']}").json()["data"]
    assert job["status"] == "succeeded" and job["result"]["preview"]["count"] == 3        # online kept while learning
    [v] = acme.get("/v2/sites/acts-org/actions/fetch_events/versions").json()["data"]
    assert v["status"] == "draft" and v["preview"]["count"] == 3 and len(v["preview"]["items"]) == 3
    assert v["preview"]["items"][0]["category"] is None and v["preview"]["items"][0]["name"] == "Ulsoor Lake Cleanup"
    snap = v["implementation_snapshot"]
    [entry] = snap["plans"]
    step = entry["plan"]["steps"][0]
    assert step["type"] == "request" and step["url"] == "https://acts.org/api/activities"
    assert acts.renders == 2           # the page, plus its /activities list page once (looking for detail links)

    c = acme.post("/v2/sites/acts-org/actions/fetch_events/versions/1/lock", headers=H).json()["data"]
    assert c["version"] == 1 and c["endpoint"] == "http://testserver/v2/sites/acts-org/actions/fetch_events/read"
    assert '"X-API-Key: $SCRAPER0_API_KEY"' in c["curl"] and '"freshness_hours": 48' in c["curl"]
    assert acme.get("/v2/sites/acts-org/actions/fetch_events").json()["data"]["status"] == "locked"

    # the locked version runs its frozen plan: no browser, no AI
    d = read(key, site="acts-org").json()["data"]
    assert d["complete"] is True and d["refresh_job_id"] and d["health"] == "ok" and d["version"] == 1
    assert [i["data"]["name"] for i in d["items"]] == ["Ulsoor Lake Cleanup", "Cubbon Tree Walk"]   # online dropped
    assert acts.renders == 2                                                                 # no browser on refresh
    it = d["items"][1]
    assert re.fullmatch(r"itm_[0-9a-f]{24}", it["id"])
    assert set(it["data"]) == {"name", "start_time", "end_time", "address", "link", "organisation", "image", "category",
                               "description", "latitude", "longitude", "is_online", "price", "source_url", "image_expires_at"}
    assert it["data"]["link"] == "https://acts.org/activities?activity_id=act-0002" and it["data"]["category"] is None

    # second version: lock retires the first
    acme.post("/v2/sites/acts-org/actions/fetch_events/learn", headers=H)
    acme.post("/v2/sites/acts-org/actions/fetch_events/versions/2/lock", headers=H)
    vs = {v["version"]: v["status"] for v in acme.get("/v2/sites/acts-org/actions/fetch_events/versions").json()["data"]}
    assert vs == {1: "retired", 2: "locked"}


# ------------------------------------------------------------------ reads on a code action: freshness, store, filtering

def test_read_freshness_stable_ids_and_updates(app, tenants, everest):
    key = tenants["acme_key"]
    d = read(key).json()["data"]
    assert everest.calls == 1 and d["complete"] and d["refresh_job_id"] and d["scraped_at"]
    names = [i["data"]["name"] for i in d["items"]]
    assert names == ["Dawn Walk", "Lake Cleanup", "Tree Planting"]          # earlier today kept; past + online dropped
    ids = {i["data"]["name"]: (i["id"], i["updated_at"]) for i in d["items"]}

    d2 = read(key).json()["data"]                                           # fresh: no scraping at all
    assert everest.calls == 1 and d2["refresh_job_id"] is None and d2["items"] == d["items"]
    d3 = read(tenants["zed_key"]).json()["data"]                            # other tenant: same shared items
    assert everest.calls == 1 and [i["id"] for i in d3["items"]] == [i["id"] for i in d["items"]]

    everest.events[1]["description"] = "Now with saplings."                 # Tree Planting changes
    everest.events[0]["image"] = "https://cdn.x/1-new.jpg"                  # image-only change is not an update
    time.sleep(0.01)
    d4 = read(key, freshness_hours=0).json()["data"]
    assert everest.calls == 2 and d4["refresh_job_id"]
    got = {i["data"]["name"]: (i["id"], i["updated_at"]) for i in d4["items"]}
    assert got["Lake Cleanup"] == ids["Lake Cleanup"] and got["Dawn Walk"] == ids["Dawn Walk"]
    assert got["Tree Planting"][0] == ids["Tree Planting"][0] and got["Tree Planting"][1] != ids["Tree Planting"][1]
    with session_scope() as s:                                              # old events are not stored at all
        assert {i.data["name"] for i in s.query(Item)} == {"Dawn Walk", "Lake Cleanup", "Tree Planting", "Waste Webinar"}

    d5 = read(key, options={"include_online": True, "from": ymd(2)}).json()["data"]
    assert [i["data"]["name"] for i in d5["items"]] == ["Waste Webinar", "Tree Planting"]
    assert d5["items"][0]["data"]["is_online"] is True

    everest.events = everest.events[:1]                                     # item gone from the site → not returned
    assert [i["data"]["name"] for i in read(key, freshness_hours=0).json()["data"]["items"]] == ["Lake Cleanup"]


def test_read_timeout_then_next_read_has_items_single_refresh(app, tenants, everest, thread_mode):
    everest.gate = threading.Event()
    key, zed = tenants["acme_key"], tenants["zed_key"]
    d = read(key, timeout_s=0.3).json()["data"]
    assert d["complete"] is False and d["items"] == [] and d["refresh_job_id"] and d["scraped_at"] is None
    d2 = read(zed, timeout_s=0.2).json()["data"]                            # another reader joins the same refresh
    assert d2["refresh_job_id"] == d["refresh_job_id"] and d2["complete"] is False
    everest.gate.set()
    wait_jobs()
    assert everest.calls == 1
    d3 = read(key).json()["data"]
    assert d3["complete"] is True and d3["refresh_job_id"] is None and len(d3["items"]) == 3


def test_broken_after_three_failures_keeps_serving(app, tenants, everest):
    acme, key = tenants["acme"], tenants["acme_key"]
    assert len(read(key).json()["data"]["items"]) == 3
    everest.fail = "portal is down"
    for n in range(3):
        d = read(key, freshness_hours=0).json()["data"]
        assert len(d["items"]) == 3 and d["complete"] is True
        assert d["health"] == ("broken" if n == 2 else "ok")
    a = acme.get("/v2/sites/teameverest-ngo/actions/fetch_events").json()["data"]
    assert a["status"] == "broken" and a["consecutive_failures"] == 3 and a["locked_version"] == 1
    calls = everest.calls
    d = read(key, freshness_hours=0).json()["data"]                         # broken: no hammering, stored items served
    assert everest.calls == calls and d["refresh_job_id"] is None and d["health"] == "broken" and len(d["items"]) == 3

    everest.fail = None                                                     # code fixed → repair → lock
    r = acme.post("/v2/sites/teameverest-ngo/actions/fetch_events/repair", headers=H).json()["data"]
    assert r["version"] == 2
    acme.post("/v2/sites/teameverest-ngo/actions/fetch_events/versions/2/lock", headers=H)
    a = acme.get("/v2/sites/teameverest-ngo/actions/fetch_events").json()["data"]
    assert a["status"] == "locked" and a["consecutive_failures"] == 0 and a["locked_version"] == 2
    assert read(key).json()["data"]["health"] == "ok"


def test_a_run_that_finds_no_events_is_not_a_failure(app, tenants, everest):
    """A site can have nothing coming up. A run that completes with no events is healthy; the items it no longer
    sees drop out of reads (a read returns what the last refresh saw)."""
    key, acme = tenants["acme_key"], tenants["acme"]
    assert len(read(key).json()["data"]["items"]) == 3
    everest.events = []
    for _ in range(4):                                                     # more than BROKEN_AFTER
        d = read(key, freshness_hours=0).json()["data"]
        assert d["items"] == [] and d["complete"] is True and d["health"] == "ok"
    a = acme.get("/v2/sites/teameverest-ngo/actions/fetch_events").json()["data"]
    assert a["consecutive_failures"] == 0 and a["status"] == "locked"

    everest.events = [ev(4, "Old Drive", day(-3))]                         # only events that already ended: same
    d = read(key, freshness_hours=0).json()["data"]
    assert d["items"] == [] and d["health"] == "ok"

    everest.events = [ev(1, "Lake Cleanup", day(1))]                       # and it recovers when events appear
    d = read(key, freshness_hours=0).json()["data"]
    assert [i["data"]["name"] for i in d["items"]] == ["Lake Cleanup"]


def test_items_read_but_all_unusable_is_a_failure_not_an_empty_site(app, tenants, everest):
    """Selectors that drift leave events without a start time. That must not look like a site with nothing coming up."""
    key, acme = tenants["acme_key"], tenants["acme"]
    assert len(read(key).json()["data"]["items"]) == 3
    everest.events = [{**ev(1, "Lake Cleanup", None), "start_time": None}, {**ev(2, "Tree Planting", None), "start_time": None}]
    d = read(key, freshness_hours=0).json()["data"]
    assert len(d["items"]) == 3                                            # stored items untouched
    assert acme.get("/v2/sites/teameverest-ngo/actions/fetch_events").json()["data"]["consecutive_failures"] == 1


def test_a_connector_error_still_counts_as_a_failure(app, tenants, everest):
    key, acme = tenants["acme_key"], tenants["acme"]
    read(key)
    everest.fail = "portal is down"
    d = read(key, freshness_hours=0).json()["data"]
    assert len(d["items"]) == 3                                            # stored items untouched
    assert acme.get("/v2/sites/teameverest-ngo/actions/fetch_events").json()["data"]["consecutive_failures"] == 1


# ------------------------------------------------------------------ AI filter + categories, cached per tenant

class FakeAI:
    def __init__(self):
        self.prompts, self.fail = [], False

    def __call__(self, cfg, prompt, image=None, mime=None, **kw):
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("provider exploded")
        cats = re.search(r"Categories \(pick exactly one, verbatim\): (.*)", prompt)
        out = []
        for m in re.finditer(r"^\[(\d+)\] ([^|]*)\|", prompt, re.M):
            name = m.group(2).strip()
            v = {"index": int(m.group(1)), "select": "Webinar" not in name and "Skip" not in name}
            if cats:
                v["category"] = "TREES" if "Tree" in name else "CLEANUP" if "Clean" in name else "whatever"
            out.append(v)
        return LLMResult(json.dumps(out), 100, 20, cfg.model)


@pytest.fixture
def fake_ai(monkeypatch):
    f = FakeAI()
    monkeypatch.setattr("scraper0.core.llm.complete", f)
    return f


def test_ai_filter_categories_and_verdict_cache(app, tenants, everest, fake_ai):
    add_shared_ai(tenants["admin"])
    words = ["Alpha", "Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf", "Hotel"]
    everest.events += [ev(10 + i, f"Skip {w} Meetup", day(4 + i)) for i, w in enumerate(words)]
    key, zed = tenants["acme_key"], tenants["zed_key"]
    opts = {"event_filter": "in-person civic", "categories": ["CLEANUP", "TREES", "OTHER"], "include_online": True}
    d = read(key, options=opts).json()["data"]
    assert len(fake_ai.prompts) == 2                                               # 12 items, 8 per call
    assert "CLEANUP, TREES, OTHER" in fake_ai.prompts[0] and "CLEANLINESS_DRIVE" not in fake_ai.prompts[0]
    assert "in-person civic" in fake_ai.prompts[0]
    got = {i["data"]["name"]: i["data"]["category"] for i in d["items"]}
    assert got == {"Dawn Walk": "OTHER", "Lake Cleanup": "CLEANUP", "Tree Planting": "TREES"} and "ai_error" not in d

    assert read(key, options=opts).json()["data"]["items"] == d["items"]
    assert len(fake_ai.prompts) == 2                                               # cached: 0 AI calls
    read(key, options={**opts, "categories": ["CLEANUP", "OTHER"]})
    assert len(fake_ai.prompts) == 4                                               # different options → new calls
    read(zed, options=opts)
    assert len(fake_ai.prompts) == 6                                               # verdicts are per tenant

    d = read(key, options={"event_filter": "in-person civic"}).json()["data"]     # no categories → null
    assert {i["data"]["category"] for i in d["items"]} == {None} and len(d["items"]) == 3
    with session_scope() as s:
        from scraper0.db.models import AIUsage
        assert s.query(AIUsage).filter(AIUsage.purpose == "filter").count() == len(fake_ai.prompts)


def test_ai_unavailable_keeps_everything(app, tenants, everest, fake_ai):
    key = tenants["acme_key"]
    opts = {"event_filter": "x", "categories": ["A", "B"]}
    d = read(key, options=opts).json()["data"]                                    # no provider configured at all
    assert "AI provider" in d["ai_error"] and len(d["items"]) == 3
    assert {i["data"]["category"] for i in d["items"]} == {None}
    add_shared_ai(tenants["admin"])
    fake_ai.fail = True
    d = read(key, options=opts).json()["data"]
    assert "provider exploded" in d["ai_error"] and len(d["items"]) == 3
    fake_ai.fail = False                                                          # failures were not cached
    d = read(key, options=opts).json()["data"]
    assert "ai_error" not in d and {i["data"]["category"] for i in d["items"]} == {"B"}   # no OTHER → last category


# ------------------------------------------------------------------ lookup reads

PORTAL_SITE = "portal-example-org"


@pytest.fixture
def portal_code(app, monkeypatch):
    """A site with a code lookup (track) and a code write (report), both locked: the generic code-connector path
    that track/report tests drive. (SmartOne BLR itself runs on action plans: tests/test_action_plans.py.)"""
    from scraper0.connectors import base
    from scraper0.db.models import ActionVersion, Site, SiteAction
    conn = base.Connector(name="FAKEPORTAL", source="GOV_ISSUE_PORTAL", description="a test portal")
    base.load_all()
    monkeypatch.setitem(base._REGISTRY, conn.name, conn)
    with session_scope() as s:
        s.add(Site(site_id=PORTAL_SITE, base_url="https://portal.example.org", name="portal.example.org"))
        for name, kind, mode, action in (("track", "read", "lookup", "TRACK"), ("report", "write", "write", "REPORT")):
            a = SiteAction(site_id=PORTAL_SITE, name=name, kind=kind, mode=mode, entity="issue", implementation="code",
                           connector=conn.name, connector_action=action, seed_urls=["https://portal.example.org"],
                           status="locked", locked_version=1, input_schema={"type": "object"},
                           output_schema={"type": "object"})
            s.add(a)
            s.flush()
            s.add(ActionVersion(action_id=a.id, version=1, status="locked", locked_by="system",
                                implementation_snapshot={"implementation": "code", "connector": conn.name,
                                                         "action": action}))
    return conn


@pytest.fixture
def track(portal_code):
    from scraper0.connectors.base import ConnectorError
    state = {"calls": 0, "gate": None}

    def fake(data, ctx):
        state["calls"] += 1
        if state["gate"] is not None:
            assert state["gate"].wait(10)
        if data.get("tracking_id") == "0":
            raise ConnectorError("Complaint details not found. Invalid ID?")
        return {"status": "OPEN", "meta_data": {"id": data["tracking_id"]}}
    portal_code.actions["TRACK"] = fake
    return state


def test_lookup_read(app, tenants, track, settings, monkeypatch):
    key = tenants["acme_key"]
    r = read(key, site=PORTAL_SITE, action="track", input={"tracking_id": "21025835"})
    assert r.status_code == 200, r.text
    assert r.json()["data"] == {"site_id": PORTAL_SITE, "action": "track", "version": 1,
                                "output": {"status": "OPEN", "meta_data": {"id": "21025835"}}}
    r = read(key, site=PORTAL_SITE, action="track", input={"tracking_id": "0"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "action_failed"
    assert read(key, site=PORTAL_SITE, action="track").json()["error"]["code"] == "invalid_input"

    monkeypatch.setattr(settings, "job_mode", "thread")
    track["gate"] = threading.Event()
    r = read(key, site=PORTAL_SITE, action="track", input={"tracking_id": "5"}, timeout_s=0.2)
    assert r.status_code == 202 and r.json()["data"]["job_id"]
    track["gate"].set()
    wait_jobs()
    job = key.get(f"/v1/jobs/{r.json()['data']['job_id']}").json()["data"]
    assert job["status"] == "succeeded" and job["result"]["data"]["status"] == "OPEN"


# ------------------------------------------------------------------ writes

class FakeReport:
    def __init__(self):
        self.calls, self.mode, self.gate = 0, "ok", None

    def __call__(self, data, ctx):
        from scraper0.connectors.base import ConnectorError
        self.calls += 1
        assert ctx.auth == {"username": "9999", "password": "hunter2"}
        if self.mode == "fail_before":
            raise ConnectorError("Re-login failed: bad captcha")
        ctx.progress("Submitting complaint", {})
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.mode == "fail_after":
            raise ConnectorError("Timeout while submitting complaint")
        return {"tracking_id": 21025835 + self.calls}


@pytest.fixture
def report(portal_code):
    f = FakeReport()
    portal_code.actions["REPORT"] = f
    return f


INPUT = {"category": "Garbage", "sub_category": "Garbage dump", "description": "pile", "latitude": 12.9, "longitude": 77.6}
AUTH = {"username": "9999", "password": "hunter2"}


def write(c, key=None, **body):
    body = {"input": INPUT, "auth": AUTH, **body}
    return c.post(f"/v2/sites/{PORTAL_SITE}/actions/report/write", json=body,
                  headers={"Idempotency-Key": key} if key else {})


def test_write_idempotency_replay_force_and_isolation(app, tenants, report):
    key, zed = tenants["acme_key"], tenants["zed_key"]
    r = write(key, "hl-issue-1")
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["status"] == "succeeded" and d["output"] == {"tracking_id": 21025836} and d["replayed"] is False
    assert d["idempotency_key"] == "hl-issue-1" and "hunter2" not in r.text
    r = write(key, "hl-issue-1")
    assert r.json()["data"]["replayed"] is True and r.json()["data"]["output"] == d["output"] and report.calls == 1
    assert write(key, "hl-issue-1", force=True).json()["data"]["replayed"] is False and report.calls == 2
    assert write(zed, "hl-issue-1").json()["data"]["replayed"] is False and report.calls == 3   # per tenant

    a = write(key).json()["data"]                                            # default key: hash of the input
    b = write(key).json()["data"]
    assert a["idempotency_key"] == b["idempotency_key"] and b["replayed"] is True and report.calls == 4
    c = write(key, input={**INPUT, "description": "another"}).json()["data"]
    assert c["idempotency_key"] != a["idempotency_key"] and report.calls == 5

    with session_scope() as s:
        raw = json.dumps([j.input for j in s.query(Job).all()]) + json.dumps([w.output for w in s.query(WriteRecord)])
    assert "hunter2" not in raw and "auth_enc" in raw
    job = key.get(f"/v1/jobs/{d['job_id']}").json()["data"]
    assert job["input"]["auth"] == "***"
    assert tenants["acme_key"].post("/v2/sites/teameverest-ngo/actions/fetch_events/write",
                                    json={"input": {}}).json()["error"]["code"] == "invalid_input"


def test_write_failed_reruns_but_outcome_unknown_is_sticky(app, tenants, report):
    key = tenants["acme_key"]
    report.mode = "fail_before"
    r = write(key, "k1")
    assert r.status_code == 422 and r.json()["error"]["code"] == "action_failed" and "captcha" in r.text
    report.mode = "ok"
    assert write(key, "k1").status_code == 200 and report.calls == 2          # definitive failure: same key re-runs

    report.mode = "fail_after"                                                # failed after the submit step began
    r = write(key, "k2")
    assert r.status_code == 409 and r.json()["error"]["code"] == "outcome_unknown" and r.json()["error"]["job_id"]
    report.mode = "ok"
    assert write(key, "k2").status_code == 409 and report.calls == 3          # never retried automatically
    assert write(key, "k2", force=True).status_code == 200 and report.calls == 4


def test_write_timeout_is_outcome_unknown_and_running_replays(app, tenants, report, thread_mode):
    key = tenants["acme_key"]
    report.gate = threading.Event()
    r = write(key, "slow", timeout_s=0.3)
    assert r.status_code == 409 and r.json()["error"]["code"] == "outcome_unknown"
    assert write(key, "slow").status_code == 409 and report.calls == 1
    report.gate.set()
    wait_jobs()                                                               # it did finish: the record learns that
    r = write(key, "slow")
    assert r.status_code == 200 and r.json()["data"]["replayed"] is True and report.calls == 1

    report.gate = threading.Event()
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("r", write(TestClient(app, headers=dict(key.headers)), "conc",
                                                                  timeout_s=10)))
    t.start()
    for _ in range(100):
        if report.calls == 2:
            break
        time.sleep(0.05)
    r = write(key, "conc")                                                    # same key while the first runs
    assert r.status_code == 202 and r.json()["data"]["status"] == "running" and r.json()["data"]["replayed"] is True
    report.gate.set()
    t.join(10)
    assert out["r"].status_code == 200 and out["r"].json()["data"]["replayed"] is False and report.calls == 2


def test_repair_relearns_from_the_live_site(app, tenants, acts):
    """Learn/repair must look at the site again, not replay the stored recipe."""
    acme = tenants["acme"]
    acme.post("/v2/sites", json={"base_url": "https://acts.org"}, headers=H)
    acme.post("/v2/sites/acts-org/actions", json={"name": "fetch_events", "kind": "read", "entity": "event"}, headers=H)
    acme.post("/v2/sites/acts-org/actions/fetch_events/learn", headers=H)
    first = acts.renders
    r = acme.post("/v2/sites/acts-org/actions/fetch_events/repair", headers=H)
    assert r.status_code == 202
    job = acme.get(f"/v1/jobs/{r.json()['data']['job_id']}").json()["data"]
    assert job["status"] == "succeeded" and job["result"]["preview"]["count"] == 3
    assert acts.renders > first                                       # rendered again: really re-learned


# ------------------------------------------------------------------ one item store, shared via sites

def connector_job(c, site="teameverest-ngo"):
    """Refresh now (dashboard button): runs the locked version — here TeamEverest's code connector."""
    r = c.post(f"/v2/sites/{site}/actions/fetch_events/refresh", headers=H)
    assert r.status_code == 202, r.text
    j = c.get(f"/v1/jobs/{r.json()['data']['job_id']}").json()["data"]
    assert j["status"] == "succeeded", j
    return j


def by_name(rows):
    return {i["data"]["name"]: i for i in rows}


def test_rerun_bumps_last_seen_not_updated(app, tenants, everest):
    acme, zed = tenants["acme"], tenants["zed"]
    j1 = connector_job(acme)
    assert j1["result"]["stored"] == {"created": 4, "updated": 0, "unchanged": 0}     # the past one is not stored
    first = by_name(acme.get("/v1/items").json()["data"])
    lake = first["Lake Cleanup"]
    assert lake["site_id"] == "teameverest-ngo" and lake["action"] == "fetch_events"
    time.sleep(0.02)
    j2 = connector_job(zed)                                                  # another tenant, same site: same rows
    assert j2["result"]["stored"] == {"created": 0, "updated": 0, "unchanged": 4}
    again = by_name(zed.get("/v1/items").json()["data"])["Lake Cleanup"]
    assert again["id"] == lake["id"] and again["updated_at"] == lake["updated_at"]
    assert again["last_seen_at"] > lake["last_seen_at"] and again["job_id"] == j2["id"]
    everest.events[0]["description"] = "Gloves provided."
    time.sleep(0.02)
    assert connector_job(acme)["result"]["stored"]["updated"] == 1
    assert by_name(acme.get("/v1/items").json()["data"])["Lake Cleanup"]["updated_at"] > lake["updated_at"]


def test_refreshes_and_reads_share_item_ids(app, tenants, everest, acts, monkeypatch):
    acme, key = tenants["acme"], tenants["acme_key"]
    v2 = {i["data"]["name"]: i["id"] for i in read(key).json()["data"]["items"]}
    connector_job(acme)
    v1 = {i["data"]["name"]: i["id"] for i in acme.get("/v1/items?site=teameverest-ngo").json()["data"]}
    assert v2 and all(v1[n] == i for n, i in v2.items())
    # a learned site: "Refresh now" updates the rows the v2 read returns
    acme.post("/v2/sites", json={"base_url": "https://acts.org"}, headers=H)
    acme.post("/v2/sites/acts-org/actions", json={"name": "fetch_events", "kind": "read", "entity": "event"}, headers=H)
    acme.post("/v2/sites/acts-org/actions/fetch_events/learn", headers=H)
    acme.post("/v2/sites/acts-org/actions/fetch_events/versions/1/lock", headers=H)
    first = read(key, site="acts-org").json()["data"]["items"]
    acts.acts[0]["description"] = "<p>Now with a picnic.</p>"
    r = connector_job(acme, site="acts-org")
    assert r["kind"] == "site_refresh" and r["result"]["stored"]["updated"] == 1, r["result"]["stored"]
    rows = acme.get("/v2/sites/acts-org/actions/fetch_events/items").json()
    assert rows["total"] == 3 and {i["id"] for i in rows["data"]} >= {i["id"] for i in first}
    after = by_name(read(key, site="acts-org", freshness_hours=48).json()["data"]["items"])
    assert "picnic" in after["Ulsoor Lake Cleanup"]["data"]["description"]


def test_items_and_change_feed_are_shared_across_tenants(app, tenants, everest):
    acme, zed = tenants["acme"], tenants["zed"]
    connector_job(zed)
    mine, theirs = acme.get("/v1/items").json(), zed.get("/v1/items").json()
    assert mine["total"] == theirs["total"] == 4
    feed_a = acme.get("/v1/items/changes").json()["data"]
    feed_z = zed.get("/v1/items/changes").json()["data"]
    assert len(feed_a) == len(feed_z) == 4 and {c["item"]["id"] for c in feed_z} == {c["item"]["id"] for c in feed_a}


def test_items_filters_and_sort(app, tenants, everest):
    acme = tenants["acme"]
    connector_job(acme)
    from scraper0.services.site_runs import store_items
    with session_scope() as s:                                               # a second site with one item
        from scraper0.db.models import Site, SiteAction
        s.add(Site(site_id="other-org", base_url="https://other.org", name="other.org"))
        s.add(SiteAction(site_id="other-org", name="fetch_events", kind="read", entity="event",
                         implementation="learned", mode="list", seed_urls=["https://other.org"], status="locked"))
    time.sleep(0.01)
    store_items("other-org", "fetch_events", 1, "j", [{"name": "Elsewhere Walk", "start_time": day(2),
                                                       "link": "https://other.org/e/1"}])
    assert acme.get("/v1/items?site=teameverest-ngo").json()["total"] == 4
    assert acme.get("/v1/items?site=other-org&action=fetch_events").json()["total"] == 1
    assert acme.get("/v1/items?action=nope").json()["total"] == 0
    assert acme.get("/v1/items?sort=first_seen").json()["data"][0]["data"]["name"] == "Elsewhere Walk"
    assert acme.get("/v1/items?sort=bogus").status_code == 422
    sites = {s["site_id"]: s["items"] for s in acme.get("/v1/items/sites").json()["data"]}
    assert sites == {"other-org": 1, "teameverest-ngo": 4}
    page = acme.get("/v2/sites/teameverest-ngo/actions/fetch_events/items?limit=2&sort=updated").json()
    assert page["total"] == 4 and len(page["data"]) == 2
    assert acme.get("/v2/sites/teameverest-ngo/actions/nope/items").status_code == 404


# ------------------------------------------------------------------ signed image links

def _s3(minutes: int) -> str:
    from datetime import timezone
    signed = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return (f"https://b.s3.amazonaws.com/x.jpg?X-Amz-Date={signed}&X-Amz-Expires={minutes * 60}"
            "&X-Amz-Signature=abc")


def _age_last_scrape(minutes: int):
    with session_scope() as s:
        a = s.scalars(select_action("teameverest-ngo", "fetch_events")).one()
        a.last_scraped_at = a.last_scraped_at - timedelta(minutes=minutes)


def select_action(site_id, name):
    from sqlalchemy import select

    from scraper0.db.models import SiteAction
    return select(SiteAction).where(SiteAction.site_id == site_id, SiteAction.name == name)


def test_expiring_image_links_trigger_a_rescrape(app, tenants, everest):
    """scraper0 stores image links only. Signed links that are about to expire make a read rescrape first, so
    the caller gets links it can still copy; links with no expiry (or a far one) don't."""
    key = tenants["acme_key"]
    for e in everest.events:
        e["image"] = _s3(5)                                            # expires in 5 minutes
    d = read(key).json()["data"]
    assert everest.calls == 1
    it = d["items"][0]["data"]
    assert it["image"].startswith("https://b.s3.amazonaws.com/") and it["image_expires_at"].endswith("Z")

    read(key)                                                          # scraped moments ago: no loop
    assert everest.calls == 1
    _age_last_scrape(20)                                               # still well inside freshness_hours=48
    for e in everest.events:
        e["image"] = _s3(120)
    d = read(key).json()["data"]
    assert everest.calls == 2 and d["complete"] is True                # rescraped for the expiring links
    _age_last_scrape(20)
    read(key)
    assert everest.calls == 2                                          # links now valid for 2 h: stored items


def test_unsigned_image_links_have_no_expiry(app, tenants, everest):
    d = read(tenants["acme_key"]).json()["data"]
    assert all(i["data"]["image_expires_at"] is None for i in d["items"])
    _age_last_scrape(60)
    read(tenants["acme_key"])
    assert everest.calls == 1


def test_items_stored_before_the_expiry_field_still_rescrape(app, tenants, everest):
    from sqlalchemy import select as sel
    for e in everest.events:
        e["image"] = _s3(5)
    read(tenants["acme_key"])
    with session_scope() as s:                                         # as migrated rows look: no field
        for it in s.scalars(sel(Item)):
            it.data = {k: v for k, v in it.data.items() if k != "image_expires_at"}
    _age_last_scrape(20)
    d = read(tenants["acme_key"]).json()["data"]
    assert everest.calls == 2 and d["items"][0]["data"]["image_expires_at"]


def test_locked_learned_version_refreshes_with_zero_ai_and_failures_keep_items(app, tenants, acts, monkeypatch):
    """Minimum AI: learning may use AI; a locked plan's refresh never does. A failing plan is a failed refresh:
    stored items stay, and it counts toward broken."""
    acme, key = tenants["acme"], tenants["acme_key"]
    acme.post("/v2/sites", json={"base_url": "https://acts.org"}, headers=H)
    acme.post("/v2/sites/acts-org/actions", json={"name": "fetch_events", "kind": "read", "entity": "event"}, headers=H)
    acme.post("/v2/sites/acts-org/actions/fetch_events/learn", headers=H)
    acme.post("/v2/sites/acts-org/actions/fetch_events/versions/1/lock", headers=H)

    def no_ai(self, *a, **k):
        raise AssertionError("a locked plan must not call the AI")
    monkeypatch.setattr("scraper0.services.ai.AIClient._call", no_ai)
    renders = acts.renders
    r = acme.post("/v2/sites/acts-org/actions/fetch_events/refresh", headers=H)
    job = acme.get(f"/v1/jobs/{r.json()['data']['job_id']}").json()["data"]
    assert job["status"] == "succeeded" and job["result"]["ai"]["calls"] == 0 and acts.renders == renders
    [run] = job["result"]["plan_runs"]
    assert run["ai_calls"] == 0 and run["entry"] == "direct" and run["outcomes"]["list"] == "ok"
    before = read(key, site="acts-org").json()["data"]["items"]

    acts.acts = []                                                           # the API now returns nothing
    r = acme.post("/v2/sites/acts-org/actions/fetch_events/refresh", headers=H)
    job = acme.get(f"/v1/jobs/{r.json()['data']['job_id']}").json()["data"]
    assert job["status"] == "failed" and "expect failed" in job["error"]
    a = acme.get("/v2/sites/acts-org/actions/fetch_events").json()["data"]
    assert a["consecutive_failures"] == 1
    assert [i["id"] for i in read(key, site="acts-org").json()["data"]["items"]] == [i["id"] for i in before]


def test_job_list_reports_items_per_job(app, tenants, everest):
    """The Jobs page shows how many items each run got, so sources that return nothing stand out."""
    from scraper0.jobs.runner import job_items
    read(tenants["acme_key"])
    jobs = tenants["acme"].get("/v1/jobs").json()["data"]
    refresh = next(j for j in jobs if j["kind"] == "site_refresh")
    assert refresh["items"] == 4 and set(refresh["stored"]) == {"created", "updated", "unchanged"}
    assert job_items({"preview": {"count": 3}}) == (3, None)
    assert job_items({"output": {"tracking_id": 1}}) == (None, None) and job_items(None) == (None, None)
