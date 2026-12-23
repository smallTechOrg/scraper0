"""Base URL strictness (spec/local-runner.md P2.9, A48): `sites.parse_base_url` is the shared onboarding path
(`POST /v2/sites`, the seeds, recipe import, the runners page's test-action form, which posts to `/v2/sites`). A
pasted URL glued to another one, an empty port, a `//` path, userinfo, a backslash, whitespace, a one-label or
numeric-TLD host, a trailing dot, an IPv6 literal or another scheme is 422 `invalid_input` and creates no site.
Offline."""
import json

import pytest
from sqlalchemy import func, select
from test_v2 import H, app, settings, tenants  # noqa: F401 - fixtures

from scraper0.db.models import Site, SiteAction
from scraper0.db.session import session_scope
from scraper0.services import recipe_export as rx
from scraper0.services import sites
from scraper0.services.sites import SiteError, parse_base_url, site_id_of

ACCEPTED = [                                # (base_url, site_id, stored base_url)
    ("https://www.teameverest.ngo", "teameverest-ngo", "https://www.teameverest.ngo"),       # the seeds
    ("https://mybharat.gov.in", "mybharat-gov-in", "https://mybharat.gov.in"),
    ("https://www.ivolunteer.in", "ivolunteer-in", "https://www.ivolunteer.in"),
    ("https://www.smartoneblr.com", "smartoneblr-com", "https://www.smartoneblr.com"),
    ("https://www.linkedin.com", "linkedin-com", "https://www.linkedin.com"),
    ("https://example.com", "example-com", "https://example.com"),
    ("https://www.example.com", "example-com", "https://www.example.com"),
    ("https://www.com", "www-com", "https://www.com"),
    ("https://foo-bar.com", "foo-bar-com", "https://foo-bar.com"),
    ("http://127.0.0.1:8765/", "127-0-0-1-8765", "http://127.0.0.1:8765"),
    ("http://127.0.0.1:54321", "127-0-0-1-54321", "http://127.0.0.1:54321"),
    ("http://Sub.Example.co.uk:8080/", "sub-example-co-uk-8080", "http://sub.example.co.uk:8080"),
    ("https://karmana.in/anything", "karmana-in", "https://karmana.in"),
    ("http://www.karmana.in/", "karmana-in", "http://www.karmana.in"),
    ("https://www.teameverest.ngo/events?x=1", "teameverest-ngo", "https://www.teameverest.ngo"),
    ("https://acts.org", "acts-org", "https://acts.org"),
    ("https://ex.org", "ex-org", "https://ex.org"),
    ("https://portal.example.org", "portal-example-org", "https://portal.example.org"),
    ("https://other.org", "other-org", "https://other.org"),
    ("http://www.plain.example.org:8080", "plain-example-org-8080", "http://www.plain.example.org:8080"),
    ("http://localhost:5001", "localhost-5001", "http://localhost:5001"),
    ("  https://example.com  ", "example-com", "https://example.com"),           # surrounding whitespace trimmed
    ("https://http.cat", "http-cat", "https://http.cat"),           # a scheme word as a label, not glued to the TLD
    ("https://https.example.com", "https-example-com", "https://https.example.com"),
]

REFUSED = [                                 # (base_url, a word the message must contain)
    ("https://example.comhttps://example.com", "two were pasted together"),     # the Phase 1 gate's bug
    ("https://example.com/https://example.com", "two were pasted together"),
    ("https://example.com https://example.com", "two were pasted together"),
    ("https://example.comhttps/", "two were pasted together"),     # the dashboard's tidy-up of example.comhttps:
    ("https://example.comhttps/example.com", "two were pasted together"),
    ("https://example.orghttp", "two were pasted together"),
    ("https://example.comhttps:", "two were pasted together"),
    ("https://example.com:https://example.com", "two were pasted together"),
    ("https:example.com", "one http(s) address"),                 # a syntax error, not two addresses
    ("https:/example.com", "one http(s) address"),
    ("https://example.com:", "one http(s) address"),
    ("https://example.com//x", "two were pasted together"),
    ("https://example.com/?next=https://evil.org", "two were pasted together"),
    ("https://user:pw@example.com", "one http(s) address"),
    ("https://example.com\\@evil.org", "one http(s) address"),
    ("https://exa mple.com", "one http(s) address"),
    ("https://intranet", "real host name"),
    ("https://example.123", "real host name"),
    ("https://example.com.", "real host name"),
    ("https://example..com", "one http(s) address"),     # IDNA refuses the empty label
    ("https://999.1.1.1", "real host name"),
    ("http://[::1]/", "one http(s) address"),
    ("ftp://x", "one http(s) address"),
    ("https://example.com:0", "one http(s) address"),
    ("https://example.com:99999", "one http(s) address"),
    ("https://example.com:abc", "one http(s) address"),
    ("example.com", "one http(s) address"),
    ("", "required"),
    ("   ", "required"),
    (None, "required"),
    (42, "required"),
    ("https://example.com/" + "a" * 8200, "8192"),
    ("https://example.com/\ud800", "valid text"),
]


@pytest.mark.parametrize("url,site_id,base", ACCEPTED)
def test_accepted_base_urls(url, site_id, base):
    got = parse_base_url(url)
    assert got[:2] == (site_id, base)


@pytest.mark.parametrize("url,word", REFUSED)
def test_refused_base_urls(url, word):
    with pytest.raises(SiteError) as e:
        parse_base_url(url)
    assert (e.value.status, e.value.code) == (422, "invalid_input")
    assert word in e.value.message, e.value.message


def test_the_gate_bug_names_the_second_address():
    with pytest.raises(SiteError) as e:
        parse_base_url("https://example.comhttps://example.com")
    assert e.value.message == ("base_url must be one address; it looks like two were pasted together "
                               "(https://example.com)")


def test_a_glued_scheme_on_the_tld_names_it():
    for url in ("https://example.comhttps/", "https://example.comhttps/example.com"):
        with pytest.raises(SiteError) as e:
            parse_base_url(url)
        assert e.value.message == ("base_url must be one address; it looks like two were pasted together "
                                   "(the host example.comhttps ends in https)")
    with pytest.raises(SiteError, match="pasted together"):                 # a page URL too (seed URLs)
        site_id_of("https://example.orghttp/events")


def test_a_syntax_error_is_not_called_a_doubled_paste():
    """Rule 2's message comes before rule 3's, except for a genuine doubled paste (a URL starting with
    http(s):// that carries a second address)."""
    for url in ("https:example.com", "https:/example.com", "HTTPS:example.com"):
        with pytest.raises(SiteError) as e:
            parse_base_url(url)
        assert e.value.message.startswith("base_url must be one http(s) address:"), e.value.message
        assert "pasted together" not in e.value.message
    with pytest.raises(SiteError) as e:
        parse_base_url("https://example.com https://example.com")
    assert e.value.message == ("base_url must be one address; it looks like two were pasted together "
                               "(https://example.com)")


def test_a_page_url_may_carry_a_second_address_or_a_double_slash():
    """site_id_of (seed URLs, which are pages): rules 1, 2 and 4 only."""
    assert site_id_of("https://example.com//x") == "example-com"
    assert site_id_of("https://example.com/login?next=https://example.com/feed") == "example-com"
    for bad in ("https://example.com:", "https://intranet/x", "https://user:pw@example.com/", "ftp://example.com/"):
        with pytest.raises(SiteError):
            site_id_of(bad)


def _site_count() -> int:
    with session_scope() as s:
        return s.scalar(select(func.count()).select_from(Site))


@pytest.mark.parametrize("url,_word", REFUSED)
def test_onboarding_refuses_over_http_and_creates_no_site(tenants, url, _word):  # noqa: F811
    before = _site_count()
    r = tenants["acme"].post("/v2/sites", content=json.dumps({"base_url": url}),       # a lone surrogate as "\\ud800"
                             headers={**H, "Content-Type": "application/json"})
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == "invalid_input"
    assert _site_count() == before
    with session_scope() as s:
        assert s.get(Site, "example-comhttps") is None
        assert s.get(Site, "example-orghttp") is None


@pytest.mark.parametrize("url,site_id,base", ACCEPTED)
def test_onboarding_accepts_over_http(tenants, url, site_id, base):  # noqa: F811
    r = tenants["acme"].post("/v2/sites", json={"base_url": url}, headers=H)
    assert r.status_code in (200, 201), r.text
    d = r.json()["data"]
    assert (d["site_id"], d["base_url"]) == (site_id, base)
    assert d["run_on"] in ("cloud", "local")


def test_seeding_twice_is_idempotent(app):  # noqa: F811
    """`app` has seeded once; a second seed adds nothing and every seeded site still parses."""
    from scraper0.bootstrap import seed
    with session_scope() as s:
        before = (s.scalar(select(func.count()).select_from(Site)), s.scalar(select(func.count()).select_from(SiteAction)))
        bases = [site.base_url for site in s.scalars(select(Site))]
    seed()
    assert sites.seed_plan_actions() == 0                  # code connectors are gone (main #35): only plans seed
    with session_scope() as s:
        after = (s.scalar(select(func.count()).select_from(Site)), s.scalar(select(func.count()).select_from(SiteAction)))
    assert after == before
    for base in bases:
        assert parse_base_url(base)[1] == base
    for base, *_ in sites.PLAN_ACTIONS:
        parse_base_url(base)


def test_a_seed_url_with_a_double_slash_in_its_path_is_accepted(tenants):  # noqa: F811
    acme = tenants["acme"]
    assert acme.post("/v2/sites", json={"base_url": "https://example.com"}, headers=H).status_code in (200, 201)
    r = acme.post("/v2/sites/example-com/actions", headers=H,
                  json={"name": "events", "seed_urls": ["https://example.com//events", "https://example.com/a?u=https://x.org"]})
    assert r.status_code == 201, r.text
    assert r.json()["data"]["seed_urls"] == ["https://example.com//events", "https://example.com/a?u=https://x.org"]
    r = acme.post("/v2/sites/example-com/actions", headers=H,
                  json={"name": "other", "seed_urls": ["https://evil.org/x"]})
    assert r.status_code == 422


def test_recipe_import_refuses_a_glued_base_url():
    doc = {"format": rx.FORMAT, "site": {"site_id": "example-comhttps",
                                          "base_url": "https://example.comhttps://example.com"},
           "action": {"name": "x", "kind": "read", "mode": "list"}, "implementation": {"implementation": "learned"}}
    with pytest.raises(rx.RecipeError, match="pasted together"):
        rx.validate_document(doc)
    tidied = {**doc, "site": {"site_id": "example-comhttps", "base_url": "https://example.comhttps/"}}
    with pytest.raises(rx.RecipeError, match="pasted together"):
        rx.validate_document(tidied)
