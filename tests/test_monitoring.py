# ruff: noqa: F811
"""The Monitoring dashboard (GET /v2/monitoring, the Zer0 `monitoring` tool): what ran on each site by version, how many events
each version created, and what started the runs. Same fixtures as test_v2 (fake connector behind teameverest-ngo)."""
from test_v2 import H, app, everest, read, settings, tenants  # noqa: F401  (fixtures)

from scraper0.db.models import Job
from scraper0.db.session import session_scope


def monitoring(c, **params):
    r = c.get("/v2/monitoring", params=params)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def version_row(data, site="teameverest-ngo", action="fetch_events", version=1):
    site_row = next(s for s in data["sites"] if s["site_id"] == site)
    act = next(a for a in site_row["actions"] if a["action"] == action)
    return act, next(v for v in act["versions"] if v["version"] == version)


def test_counts_per_version_and_what_started_each_run(app, tenants, everest):
    key, acme = tenants["acme_key"], tenants["acme"]
    assert read(key).json()["data"]["complete"]                               # through acme's API key "k"
    assert acme.post("/v2/sites/teameverest-ngo/actions/fetch_events/refresh", headers=H).status_code in (200, 202)

    data = monitoring(acme, site_id="teameverest-ngo")
    act, v = version_row(data)
    assert act["locked_version"] == 1 and v["label"] == "hard-coded" and v["implementation"] == "code"
    r = v["refresh"]
    assert r["runs"] == 2 and r["succeeded"] == 2 and r["failed"] == 0
    assert r["events_created"] == 4 and r["events_unchanged"] == 4           # 2nd run: same 4 stored events, nothing new
    assert r["avg_events_read"] == 4 and r["last_error"] is None
    by = {(t["by"], t["via"], t["key"]): t for t in v["triggers"]}
    assert by[("read", "api_key", "k")]["runs"] == 1 and by[("read", "api_key", "k")]["tenant"] == "acme"
    assert by[("refresh_now", "dashboard", None)]["runs"] == 1
    assert "key_prefix" in by[("read", "api_key", "k")]
    assert data["sites"][0]["events_created_by_implementation"] == {"hard-coded": 4}
    assert sum(d["created"] for d in data["daily"]) == 4 and {d["version"] for d in data["daily"]} == {1}


def test_everyone_sees_the_same_numbers_platform_wide(app, tenants, everest):
    read(tenants["acme_key"])
    read(tenants["zed_key"], freshness_hours=0)                               # another tenant's run
    for c in (tenants["acme"], tenants["zed"], tenants["admin"], tenants["zed_key"]):
        _, v = version_row(monitoring(c, site_id="teameverest-ngo"))
        assert v["refresh"]["runs"] == 2
        assert {t["tenant"] for t in v["triggers"]} == {"acme", "zed"}


def test_a_failed_run_counts_against_the_version_it_ran(app, tenants, everest):
    key = tenants["acme_key"]
    read(key)
    everest.fail = "portal is down"
    read(key, freshness_hours=0)
    _, v = version_row(monitoring(tenants["acme"], site_id="teameverest-ngo"))
    r = v["refresh"]
    assert (r["runs"], r["succeeded"], r["failed"]) == (2, 1, 1)
    assert "portal is down" in r["last_error"] and r["last_error_at"]
    assert any(d["failed"] == 1 for d in monitoring(tenants["acme"])["daily"])


def test_each_version_is_listed_with_its_own_numbers(app, tenants, everest):
    acme = tenants["acme"]
    read(tenants["acme_key"])
    r = acme.post("/v2/sites/teameverest-ngo/actions/fetch_events/repair", headers=H)    # a new draft version
    assert r.status_code in (200, 202), r.text
    act, v1 = version_row(monitoring(acme, site_id="teameverest-ngo"))
    assert {v["version"] for v in act["versions"]} >= {1, 2}
    v2 = next(v for v in act["versions"] if v["version"] == 2)
    assert v1["refresh"]["runs"] == 1 and v2["refresh"]["runs"] == 0
    learn = [t for t in v2["triggers"] if t["by"] == "repair"]
    assert learn is not None


def test_window_site_filter_and_validation(app, tenants, everest):
    acme = tenants["acme"]
    read(tenants["acme_key"])
    with session_scope() as s:                                               # a run from long ago
        j = s.query(Job).filter(Job.kind == "site_refresh").one()
        old = j.created_at.replace(year=j.created_at.year - 1)
        s.add(Job(id="j_old", tenant_id=j.tenant_id, kind="site_refresh", status="succeeded", created_at=old,
                  input={"site_id": "teameverest-ngo", "action": "fetch_events", "version": 1},
                  result={"count": 9, "stored": {"created": 9, "updated": 0, "unchanged": 0}}))
    assert version_row(monitoring(acme, days=30))[1]["refresh"]["runs"] == 1
    assert version_row(monitoring(acme, days=0))[1]["refresh"]["events_created"] == 13   # all history
    assert monitoring(acme, site_id="no-such-site")["sites"] == []
    for bad in (-1, 731):
        assert acme.get("/v2/monitoring", params={"days": bad}).status_code == 422


def test_several_sites_and_a_date_range(app, tenants, everest):
    from datetime import datetime, timedelta

    from scraper0.core.dates import IST
    acme = tenants["acme"]
    read(tenants["acme_key"])
    today = datetime.now(IST).date()
    with session_scope() as s:                                               # three runs on known IST days, two sites
        tid = s.query(Job).first().tenant_id
        for jid, site, ago in (("j_a", "teameverest-ngo", 10), ("j_b", "other-site", 10), ("j_c", "teameverest-ngo", 3)):
            s.add(Job(id=jid, tenant_id=tid, kind="site_refresh", status="succeeded",
                      created_at=datetime.now(IST).replace(hour=12) - timedelta(days=ago),
                      input={"site_id": site, "action": "fetch_events", "version": 1},
                      result={"count": 2, "stored": {"created": 2, "updated": 0, "unchanged": 0}}))

    def sites(**p):
        return sorted(s["site_id"] for s in monitoring(acme, **p)["sites"]
                      if any(v["refresh"]["runs"] for a in s["actions"] for v in a["versions"]))   # ran in the window
    assert sites(site_id=["teameverest-ngo", "other-site"], days=0) == ["other-site", "teameverest-ngo"]
    assert sites(site_id="teameverest-ngo,other-site", days=0) == ["other-site", "teameverest-ngo"]   # comma form
    assert sites(site_id="other-site", days=0) == ["other-site"]
    def day(n):
        return (today - timedelta(days=n)).isoformat()

    only_old = monitoring(acme, site_id="teameverest-ngo", **{"from": day(11), "to": day(9)})
    assert only_old["from"] == day(11) and only_old["window_days"] is None
    assert version_row(only_old)[1]["refresh"]["runs"] == 1 and {d["date"] for d in only_old["daily"]} == {day(10)}
    assert sites(**{"from": day(3), "to": day(3)}) == ["teameverest-ngo"]    # one IST day, both ends included
    assert sites(**{"from": day(2)}) == ["teameverest-ngo"]                  # open end: the read from today is there
    assert sites(**{"to": day(4)}) == ["other-site", "teameverest-ngo"]
    for bad in ({"from": "nope"}, {"from": day(1), "to": day(5)}, {"from": day(800), "to": day(0)}):
        assert acme.get("/v2/monitoring", params=bad).status_code == 422


def test_needs_sign_in(app, tenants, everest):
    from fastapi.testclient import TestClient
    assert TestClient(app).get("/v2/monitoring").status_code in (401, 403)


def test_old_jobs_without_a_trigger_still_count(app, tenants, everest):
    from scraper0.db.models import Tenant
    with session_scope() as s:
        s.add(Job(id="j_legacy", tenant_id=s.query(Tenant).filter_by(slug="acme").one().id, kind="site_refresh", status="succeeded",
                  input={"site_id": "teameverest-ngo", "action": "fetch_events", "version": 1},
                  result={"count": 5, "stored": {"created": 5, "updated": 0, "unchanged": 0}}))
    _, v = version_row(monitoring(tenants["acme"], site_id="teameverest-ngo"))
    assert v["refresh"]["events_created"] == 5 and v["triggers"][0]["by"] is None
