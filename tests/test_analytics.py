# ruff: noqa: F811
"""Analytics (GET /v2/analytics): what was done, named from the action; the exact errors; the attributes missing.
Same fixtures as test_v2 (a fake connector behind teameverest-ngo)."""
from datetime import datetime, timedelta, timezone

from test_v2 import H, app, day, ev, everest, read, settings, tenants  # noqa: F401  (fixtures)

from scraper0.db.models import Job, SiteAction, WriteRecord
from scraper0.db.session import session_scope
from scraper0.services.analytics import fingerprint, label_for


def analytics(c, **params):
    r = c.get("/v2/analytics", params=params)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_cards_are_named_from_the_action_and_count_what_was_stored(app, tenants, everest):
    read(tenants["acme_key"])
    a = tenants["acme"]
    data = analytics(a)
    card = next(c for c in data["cards"] if c["label"] == "Events · read")
    assert (card["entity"], card["kind"], card["mode"]) == ("event", "read", "list")
    assert card["done"] == 4 and card["runs"] == 1 and card["failed"] == 0        # 5 read, the old one is not stored
    assert read(tenants["acme_key"], freshness_hours=0).status_code == 200
    again = next(c for c in analytics(a)["cards"] if c["label"] == "Events · read")
    assert again["done"] == 4 and again["runs"] == 2                              # the second run found nothing new
    cat = next(s for s in data["catalog"] if s["site_id"] == "teameverest-ngo")
    act = next(x for x in cat["actions"] if x["action"] == "fetch_events")
    assert act["label"] == "Events · read" and act["versions"][0]["label"] == "v1 hard-coded"


def test_a_new_kind_of_action_gets_its_own_card_without_code(app, tenants, everest):
    with session_scope() as s:                                                    # a jobs action nobody wrote code for
        a = s.query(SiteAction).filter_by(site_id="teameverest-ngo", name="fetch_events").one()
        s.add(SiteAction(site_id="teameverest-ngo", name="fetch_jobs", kind="read", mode="list", entity="job", status="locked"))
        tid = s.query(Job).first().tenant_id if s.query(Job).count() else a.created_by_tenant
        s.add(Job(id="j_jobs", tenant_id=tid or "t", kind="site_refresh", status="succeeded",
                  input={"site_id": "teameverest-ngo", "action": "fetch_jobs", "version": 1},
                  result={"version": 1, "count": 3, "stored": {"created": 3, "updated": 1, "unchanged": 0}}))
    cards = {c["label"]: c for c in analytics(tenants["acme"])["cards"]}
    assert cards["Jobs · read"]["done"] == 3 and cards["Jobs · read"]["updated"] == 1


def test_attributes_missing_per_run_and_version(app, tenants, everest):
    everest.events[0]["image"] = None                                             # one event without an image
    everest.events.append(ev(6, "", day(2)))                                      # an event without a name: dropped
    read(tenants["acme_key"])
    data = analytics(tenants["acme"], site_id="teameverest-ngo")
    g = next(x for x in data["attributes"] if x["action"] == "fetch_events")
    assert g["version_label"] == "v1 hard-coded" and g["entity"] == "event" and g["checked"] == 4
    assert g["missing"]["end_time"] == 4 and g["missing"]["image"] == 1           # optional: stored without them
    assert "name" not in g["missing"] and g["dropped"] == {"name": 1}             # required: thrown away
    assert data["attribute_runs"] == {"reporting": 1, "refresh_runs": 1}
    assert sum(d["missing"].get("image", 0) for d in data["daily"]) == 1
    assert g["runs"] == 1 and g["last_at"]


def test_attributes_count_the_latest_run_not_the_sum_of_runs(app, tenants, everest):
    everest.events[0]["image"] = None
    key = tenants["acme_key"]
    read(key)
    read(key, freshness_hours=0)                                                  # the same items read again
    everest.events[1]["image"] = None                                             # and now a second one lacks it
    read(key, freshness_hours=0)
    data = analytics(tenants["acme"], site_id="teameverest-ngo")
    g = next(x for x in data["attributes"] if x["action"] == "fetch_events")
    assert g["runs"] == 3 and g["checked"] == 4 and g["missing"]["image"] == 2    # 4 events, 2 without an image
    assert sum(d["missing"].get("image", 0) for d in data["daily"]) == 2          # the day shows its latest run too


def test_runs_before_attributes_were_recorded_report_nothing(app, tenants, everest):
    with session_scope() as s:
        s.add(Job(id="j_old", tenant_id="x", kind="site_refresh", status="succeeded",
                  input={"site_id": "teameverest-ngo", "action": "fetch_events", "version": 1},
                  result={"version": 1, "count": 5, "stored": {"created": 5, "updated": 0, "unchanged": 0}}))
    data = analytics(tenants["acme"])
    assert data["attributes"] == [] and data["attribute_runs"] == {"reporting": 0, "refresh_runs": 1}
    assert next(c for c in data["cards"] if c["label"] == "Events · read")["done"] == 5   # still counted as done


def test_errors_are_exact_and_group_when_only_numbers_differ(app, tenants, everest):
    key = tenants["acme_key"]
    read(key)
    everest.fail = "HTTP 502 from https://x.example/events?page=3 (attempt 1)"
    read(key, freshness_hours=0)
    everest.fail = "HTTP 502 from https://x.example/events?page=9 (attempt 7)"
    read(key, freshness_hours=0)
    everest.fail = "portal login rejected"
    read(key, freshness_hours=0)
    data = analytics(tenants["acme"])
    errs = {e["message"]: e for e in data["errors"]}
    grouped = errs["HTTP 502 from https://x.example/events?page=9 (attempt 7)"]      # the latest text is shown
    assert grouped["count"] == 2 and grouped["recent"] is True and grouped["version_label"] == "v1 hard-coded"
    assert grouped["site_id"] == "teameverest-ngo" and grouped["action"] == "fetch_events" and grouped["latest_job_id"]
    assert errs["portal login rejected"]["count"] == 1
    assert len(data["errors"]) == 2 and sum(d["failed"] for d in data["daily"]) == 3
    assert next(c for c in data["cards"] if c["label"] == "Events · read")["failed"] == 3


def test_an_error_not_seen_for_a_day_is_not_recent(app, tenants, everest):
    with session_scope() as s:
        s.add(Job(id="j_e", tenant_id="x", kind="site_refresh", status="failed", error="old problem",
                  input={"site_id": "teameverest-ngo", "action": "fetch_events", "version": 1},
                  created_at=datetime.now(timezone.utc) - timedelta(days=3)))
    e = analytics(tenants["acme"])["errors"][0]
    assert e["message"] == "old problem" and e["recent"] is False


def test_filters_by_action_site_and_version(app, tenants, everest):
    read(tenants["acme_key"])
    a = tenants["acme"]
    assert analytics(a, action="fetch_events")["cards"] and analytics(a, action="track_issue")["cards"] == []
    assert analytics(a, action="learn")["cards"] == []                            # learning is its own action
    assert analytics(a, site_id="teameverest-ngo")["cards"] and analytics(a, site_id="other-site")["cards"] == []
    assert analytics(a, site_id="teameverest-ngo", version=1)["cards"] and analytics(a, site_id="teameverest-ngo", version=2)["cards"] == []
    assert a.get("/v2/analytics", params={"days": 731}).status_code == 422
    assert a.get("/v2/analytics", params={"from": "nope"}).status_code == 422


def test_learning_and_repair_errors_are_listed_apart_from_the_actions(app, tenants, everest):
    with session_scope() as s:
        s.add(Job(id="j_l", tenant_id="x", kind="site_learn", status="failed", error="Learner gave up after 3 attempts",
                  input={"site_id": "teameverest-ngo", "action": "fetch_events", "version": 2}))
    a = tenants["acme"]
    errs = analytics(a, action="learn")["errors"]
    assert [e["label"] for e in errs] == ["Learning and repair"] and errs[0]["message"].startswith("Learner gave up")
    assert analytics(a, action="fetch_events")["errors"] == []                    # not an error of the read action
    assert all(c["label"] != "Learning and repair" for c in analytics(a)["cards"])


def test_writes_count_what_went_through_and_the_unknown_outcomes(app, tenants, everest):
    with session_scope() as s:
        s.add(SiteAction(site_id="teameverest-ngo", name="report_issue", kind="write", mode="write", entity="issue", status="locked"))
        base = {"site_id": "teameverest-ngo", "site_action": "report_issue", "version": 1}
        s.add(Job(id="w_ok", tenant_id="x", kind="site_write", status="succeeded", input=base, result={"write": {"status": "succeeded"}}))
        s.add(Job(id="w_unk", tenant_id="x", kind="site_write", status="failed", input=base, error="Submit timed out after step 7"))
        s.add(WriteRecord(tenant_id="x", site_id="teameverest-ngo", action="report_issue", idem_key="k", status="outcome_unknown",
                          job_id="w_unk"))
        s.add(Job(id="l_ok", tenant_id="x", kind="site_lookup", status="succeeded",
                  input={"site_id": "teameverest-ngo", "action": "fetch_events", "version": 1}, result={"data": {}}))
    cards = {c["label"]: c for c in analytics(tenants["acme"])["cards"]}
    w = cards["Issues · write"]
    assert (w["done"], w["unknown"], w["failed"], w["runs"]) == (1, 1, 1, 2)
    err = next(e for e in analytics(tenants["acme"], action="report_issue")["errors"])
    assert err["outcome_unknown"] is True and "timed out" in err["message"]


def test_an_action_that_no_longer_exists_keeps_its_history_but_gets_no_card(app, tenants, everest):
    with session_scope() as s:
        s.add(Job(id="j_gone", tenant_id="x", kind="site_refresh", status="failed", error="gone wrong",
                  input={"site_id": "teameverest-ngo", "action": "fetch_events_learned", "version": 2}))
    data = analytics(tenants["acme"])
    assert all("removed" not in c["label"] for c in data["cards"])
    assert data["errors"][0]["label"] == "fetch_events_learned (removed)" and data["errors"][0]["version_label"] == "v2 removed"


def test_the_helpers():
    assert label_for("event", "read") == "Events · read" and label_for(None, None) == "Items · read"
    assert label_for("issue_status", "read") == "Issue statuses · read" and label_for("entity", "write") == "Entities · write"
    assert fingerprint("HTTP 502 page=3 id 9f86d081884c7d65") == fingerprint("HTTP 502 page=12 id aaaaaaaabbbbbbbb")
    assert fingerprint("a") != fingerprint("b")


def test_needs_sign_in(app, tenants, everest):
    from fastapi.testclient import TestClient
    assert TestClient(app).get("/v2/analytics").status_code in (401, 403)
