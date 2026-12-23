"""Mahiti Kanaja's fetch_issues (site_plans/mahitikanaja-karnataka-gov-in): BBMP Sahaaya 2.0 complaints of one day.
Every value here is made up. The `browser` tests drive a real Chromium against a small fake of the portal's page."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_action_plans import H, app, clients, renderer, settings  # noqa: F401 - fixtures

from scraper0 import site_plans
from scraper0.core import action_plans as ap
from scraper0.core.plans import PlanError

SITE, ACTION = "mahitikanaja-karnataka-gov-in", "fetch_issues"
PORTAL = "https://mahitikanaja.karnataka.gov.in"
FIELDS = ["tracking_id", "created_at", "category", "sub_category", "ward", "zone", "description", "status"]
HEADERS = ["Grievance Number", "Date", "Category", "Subcategory", "WardName Number", "Zone Name", "Complainter Name",
           "Grievance Description", "Employee Designation", "Status"]
NAME, DESIGNATION = "Made-up Complainant", "Made-up Designation"
PERSONAL = (NAME, DESIGNATION)
DAY = {"date": "2026-12-21"}


def cells(n: int, description="Street light is off", date="21/12/2026", designation=DESIGNATION) -> list[str]:
    return [str(10000000 + n), date, "Electrical", "Street Light Not Working", "Example Ward/1", "Example Zone", NAME,
            description, designation, "REGISTERED"]


def row(n: int, **kw) -> dict:
    c = cells(n, **kw)
    return dict(zip(FIELDS, c[:6] + [c[7] or None, c[9]]))


def load() -> dict:
    return site_plans.load(SITE, ACTION)


# ------------------------------------------------------------------ no browser

def test_the_plan_is_valid_runs_on_the_cloud_and_needs_no_ai_or_login():
    plan = ap.validate(load())
    assert ap.cloud_problem(plan) is None and not ap.uses_ai(plan) and "auth" not in plan
    ins, outs = ap.schemas(plan)
    assert ins["required"] == ["input"] and ins["properties"]["input"]["required"] == ["date"]
    assert list(ins["properties"]["input"]["properties"]) == ["date"]
    assert plan["inputs"]["date"]["example"] and plan["inputs"]["date"]["description"]
    assert outs["properties"]["pages"]["type"] == "array"


@pytest.mark.parametrize("value", [None, "", "21/12/2026", "2026-13-01", "2026-12-32", "2026-12-21 to 2026-12-22", 5])
def test_a_bad_date_is_refused_before_the_browser_opens(value):
    with pytest.raises(PlanError, match="date"):
        ap.check_inputs(load(), {"date": value}, None)


def test_every_page_reads_only_the_eight_columns():
    extracts = [s for s in load()["steps"] if s["type"] == "extract"]
    assert len(extracts) == 20 and load()["output"]["pages"]["template"] == [f"{{vars.{s['id']}}}" for s in extracts]
    for s in extracts:
        assert list(s["fields"]) == FIELDS
        read = [HEADERS[int(f["css"].removeprefix("td:nth-child(").removesuffix(")")) - 1] for f in s["fields"].values()]
        assert read == [h for h in HEADERS if h not in ("Complainter Name", "Employee Designation")]


def test_rows_are_read_from_the_table_without_any_personal_value():
    plan = load()
    page_1 = next(s for s in plan["steps"] if s["id"] == "page_1")
    body = "".join("<tr>" + "".join(f"<td>{v}</td>" for v in c) + "</tr>" for c in (cells(1), cells(2, description="")))
    html = ('<div id="divgridData"><div id="tblDetailsList_wrapper"><table id="tblDetailsList"><tbody>' + body +
            '</tbody></table><a class="paginate_button current">1</a></div></div>')
    rows = ap.ActionRunner(plan, DAY)._each(page_1, html)
    assert rows == [row(1), row(2, description="")] and rows[1]["description"] is None
    assert not any(p in json.dumps(rows) for p in PERSONAL)


def test_seeded_as_a_draft_then_callable_once_locked(app, clients, monkeypatch):  # noqa: F811
    from scraper0.services import site_runs
    user, key = clients
    site = user.get(f"/v2/sites/{SITE}").json()["data"]
    assert site["base_url"] == PORTAL
    [a] = site["actions"]
    assert (a["name"], a["kind"], a["status"], a["run_on"]) == (ACTION, "read", "draft", "cloud")
    url = f"/v2/sites/{SITE}/actions/{ACTION}"
    assert key.post(f"{url}/read", json={"input": DAY}).status_code == 404                 # a draft is not callable
    assert user.post(f"{url}/versions/1/lock", headers=H).status_code == 200
    seen = []

    def fake_run(site_id, plan, tenant_id, data, *a, **kw):
        seen.append(data)
        return {"pages": [[row(1)], []]}, {}
    monkeypatch.setattr(site_runs, "run_action", fake_run)
    r = key.post(f"{url}/read", json={"input": DAY, "timeout_s": 60})
    assert r.status_code == 200 and r.json()["data"]["output"] == {"pages": [[row(1)], []]} and seen == [DAY]
    r = key.post(f"{url}/read", json={"input": {"date": "21/12/2026"}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_input" and len(seen) == 1


# ------------------------------------------------------------------ browser: a fake of the portal's page

PAGE = """<html><body>
<input id="dateFrom"><input id="dateTo"><button id="btnsignup" onclick="show()">Submit</button>
<div id="divgridData"></div>
<script>
const ROWS = %(rows)s, HEADERS = %(headers)s, STUCK = %(stuck)s;
let perPage = 10, at = 0;
const esc = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;');
function show(){
  const day = document.getElementById('dateFrom').value;
  if (day !== '2026-12-21' || day !== document.getElementById('dateTo').value) return;
  document.getElementById('divgridData').innerHTML = `<div id="tblDetailsList_wrapper">
    <select name="tblDetailsList_length" onchange="perPage = +this.value; at = 0; draw()"><option>10</option><option>100</option></select>
    <div class="dataTables_scrollHead"><table><thead><tr>${HEADERS.map(h => `<th>${h}</th>`).join('')}</tr></thead></table></div>
    <table id="tblDetailsList"><tbody></tbody></table><div id="tblDetailsList_paginate"></div></div>`;
  draw();
}
function draw(){
  const last = Math.max(0, Math.ceil(ROWS.length / perPage) - 1), numbers = ROWS.length ? [...Array(last + 1).keys()] : [];
  document.querySelector('#tblDetailsList tbody').innerHTML = ROWS.slice(at * perPage, (at + 1) * perPage).map(
    r => '<tr>' + r.map(c => `<td>${esc(c)}</td>`).join('') + '</tr>').join('') ||
    '<tr><td colspan="10" class="dataTables_empty">No data available in table</td></tr>';
  document.getElementById('tblDetailsList_paginate').innerHTML =
    numbers.map(i => `<a class="paginate_button ${i === at ? 'current' : ''}">${i + 1}</a>`).join('') +
    `<a id="tblDetailsList_next" class="paginate_button next ${at >= last ? 'disabled' : ''}" onclick="next()">Next</a>`;
}
function next(){ if (!STUCK) { at++; draw(); } }
</script></body></html>"""


@pytest.fixture
def read(renderer):  # noqa: F811
    """read(rows, headers=…, stuck=…) → the plan's output against a fake portal that lists those rows."""
    servers = []

    def go(rows, headers=HEADERS, stuck=False):
        html = PAGE % {"rows": json.dumps(rows), "headers": json.dumps(headers), "stuck": json.dumps(stuck)}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode())

            def log_message(self, *a):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        plan = load()
        plan["steps"][0]["url"] = plan["steps"][0]["url"].replace(PORTAL, f"http://127.0.0.1:{server.server_port}")
        return ap.run_action_plan(plan, renderer, DAY, timeout_s=60)[0]
    yield go
    for s in servers:
        s.shutdown()
        s.server_close()


@pytest.mark.browser
def test_reads_every_page_as_the_portal_lists_it(read):
    listed = [cells(n) for n in range(1, 1003)]                                      # 11 pages: "1" is also in "10", "11"
    listed[1] = cells(1, designation="Another made-up designation")                 # a repeat: the backend drops it
    listed[2] = cells(3, date="20/12/2026", description="a < b & c")                # the day before: also the backend's
    out = read(listed)
    assert list(out) == ["pages"] and [len(p) for p in out["pages"]] == [100] * 10 + [2] + [0] * 9
    rows = [r for p in out["pages"] for r in p]
    assert rows[:3] == [row(1), row(1), row(3, date="20/12/2026", description="a < b & c")]
    assert [r["tracking_id"] for r in rows] == [c[0] for c in listed]
    assert all(list(r) == FIELDS for r in rows)
    assert not any(p in json.dumps(out) for p in (*PERSONAL, "Another made-up designation"))


@pytest.mark.browser
def test_a_day_without_complaints_is_empty_pages(read):
    assert read([]) == {"pages": [[]] * 20}


@pytest.mark.browser
@pytest.mark.parametrize("rows,kw,message", [
    (3, {"headers": HEADERS[:5] + ["Complainter Name", "Zone Name"] + HEADERS[7:]}, "columns of the portal's table"),
    (150, {"stuck": True}, "did not show page 2"),
    (2001, {}, "more than 2000 rows"),
])
def test_fails_instead_of_returning_wrong_or_partial_rows(read, rows, kw, message):
    with pytest.raises(PlanError, match=message) as e:
        read([cells(n) for n in range(rows)], **kw)
    assert not any(p in str(e.value) for p in PERSONAL)
