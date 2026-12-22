"""core.redact: login tokens and session data never leave the runner's machine (P2.1, A38, A40).

Every sample is synthetic and LinkedIn-shaped; no site is contacted."""
from __future__ import annotations

import json
import random
import time

import pytest

from scraper0.core import redact
from scraper0.core.redact import GENERIC, MARK, MIN_SECRET_CHARS, Redactor, is_secret_name

LI_AT = "AQEDARXyZ0123456789abcdefGHIJKLmnopQRSTuv_-wxYZ987654321"
AJAX = "ajax:4567890123456789012"
JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkphbmUifQ.SflKxwRJSMeKKF2QT4fwpM"


def _gone(out: str, *secrets: str) -> None:
    for s in secrets:
        assert s not in out, f"{s!r} leaked in {out!r}"
    assert MARK in out


# ------------------------------------------------------------------ rule 1: names

@pytest.mark.parametrize("name", [
    "csrfToken", "JSESSIONID", "li_at", "x-csrf-token", "loginCsrfParam", "access_token", "apiKey",
    "__Secure-next-auth.session-token", "sessionid", "Cookie", "set-cookie", "Authorization", "li_rm", "bcookie",
    "__Host-csrf", "auth_code", "sessionCount", "X-Auth", "client_secret", "password", "_csrf", "authenticity_token",
    "connect.sid", "PHPSESSID", "otp", "sig",
])
def test_secret_names(name):
    assert is_secret_name(name)


@pytest.mark.parametrize("name", [
    "author", "authorName", "headline", "keywords", "origin", "trk", "page", "name", "location", "company",
    "description", "lang", "", "start", "count",
])
def test_not_secret_names(name):
    assert not is_secret_name(name)


def test_secret_name_odd_input():
    assert is_secret_name(None) is False          # type: ignore[arg-type]
    assert is_secret_name(42) is False            # type: ignore[arg-type]


# ------------------------------------------------------------------ rule 2: value shapes

def test_bearer_keeps_scheme_drops_token():
    out = GENERIC.text("Authorization header was Bearer abcDEF1234567890.xyz_- ok")
    _gone(out, "abcDEF1234567890")
    assert "Bearer [redacted] ok" in out


def test_basic_credentials():
    out = GENERIC.text("sent Basic dXNlcjpodW50ZXIy")      # user:hunter2
    assert out == "sent Basic [redacted]"
    assert GENERIC.text("Basic Information about Acme") == "Basic Information about Acme"


def test_jwt_anywhere():
    _gone(GENERIC.text(f"id_token {JWT} trailing"), JWT, "SflKxwRJSMeKKF2QT4fwpM")


def test_linkedin_value_shapes():
    out = GENERIC.text(f"value {AJAX} and {LI_AT} inside")
    _gone(out, AJAX, LI_AT, "4567890123456789012")
    assert out == f"value {MARK} and {MARK} inside"
    assert GENERIC.text("ajax:12345 is short") == "ajax:12345 is short"            # fewer than 6 digits


# ------------------------------------------------------------------ rule 3: name-value pairs

def test_cookie_string():
    cookie = (f'bcookie="v=2&8f2c1a7e-1111-2222"; li_at={LI_AT}; JSESSIONID="{AJAX}"; lang=v=2&lang=en-us; '
              'lidc="b=VB91:s=V:r=V:a=V:p=V:g=3"; timezone=Asia/Kolkata')
    out = GENERIC.text(cookie)
    _gone(out, LI_AT, AJAX, "8f2c1a7e-1111-2222", "VB91")
    assert f'JSESSIONID="{MARK}"' in out and f"li_at={MARK}" in out
    assert "lang=v=2&lang=en-us" in out and "timezone=Asia/Kolkata" in out


def test_inline_script_assignment():
    html = '<script>window.csrfToken = "c0ffee-1234"; var page = 2; if (a == b) {}</script>'
    out = GENERIC.text(html)
    _gone(out, "c0ffee-1234")
    assert f'csrfToken = "{MARK}"' in out and "var page = 2" in out and "a == b" in out


def test_code_blob_with_html_quotes():
    blob = ('<code style="display: none" id="bpr-guid-1">{&quot;data&quot;:{&quot;csrfToken&quot;:'
            f'&quot;{AJAX}&quot;,&quot;firstName&quot;:&quot;Jane&quot;,&quot;memberToken&quot;:&quot;zz9-abc&quot;}}}}'
            '</code>')
    out = GENERIC.html(blob)
    _gone(out, AJAX, "zz9-abc")
    assert "&quot;csrfToken&quot;:&quot;[redacted]&quot;" in out
    assert "&quot;firstName&quot;:&quot;Jane&quot;" in out


def test_json_pairs_in_text_plain_and_escaped():
    out = GENERIC.text('{"csrfToken": "plainvalue1", "name": "Jane"} and {\\"sessionId\\":\\"esc4ped\\"}')
    _gone(out, "plainvalue1", "esc4ped")
    assert '"name": "Jane"' in out


def test_bare_name_colon_value_in_prose():
    # a label of several words keeps a plain value; an exact strong name loses it (accepted over-redaction)
    s = "My password: tips for a strong one. Our session: Q&A with the team."
    assert GENERIC.text(s) == s
    assert GENERIC.text("Password: tips for a strong one. Session: Q&A with the team.") == (
        "Password: [redacted] for a strong one. Session: [redacted] with the team.")   # the whole run goes


# ------------------------------------------------------------------ rule 4: exact values

def test_exact_values_also_url_encoded():
    secret = "s3cr3t/value with+plus&amp"
    r = Redactor([secret, "short7c"])
    from urllib.parse import quote, quote_plus
    s = f"a {secret} b {quote(secret, safe='')} c {quote_plus(secret)} d short7c"
    out = r.text(s)
    _gone(out, secret, quote(secret, safe=""), quote_plus(secret))
    assert out.endswith("d short7c")                                   # shorter than MIN_SECRET_CHARS: ignored
    assert len("short7c") < MIN_SECRET_CHARS


def test_exact_values_in_html_and_values():
    r = Redactor(["Profile-Cookie-Value-77"])
    assert "Profile-Cookie-Value-77" not in r.html("<p>Profile-Cookie-Value-77</p>")
    assert r.value({"note": "x Profile-Cookie-Value-77"}) == {"note": f"x {MARK}"}
    assert Redactor(["redacted"]).text("[redacted]") == "[redacted]"     # a value inside MARK cannot loop


# ------------------------------------------------------------------ rule 5: URLs

def test_url_query_fragment_and_userinfo():
    u = ("https://jane:hunter2@www.linkedin.com/search/results/people/?keywords=data%20engineer&csrfToken=ajax%3A1"
         "&origin=GLOBAL&access_token=tok999#access_token=frag888&state=ok")
    out = GENERIC.url(u)
    _gone(out, "hunter2", "jane:", "ajax%3A1", "tok999", "frag888")
    assert out.startswith("https://www.linkedin.com/search/results/people/?keywords=data%20engineer&csrfToken=")
    assert "origin=GLOBAL" in out and "state=ok" in out


def test_urls_inside_text_and_html_amp():
    s = 'see https://u:p@x.example.org/a?token=abc&page=2 and <a href="/b?x=1&amp;csrf=zz9">'
    out = GENERIC.text(s)
    _gone(out, "u:p@", "abc", "zz9")
    assert "https://x.example.org/a?token=[redacted]&page=2" in out


def test_url_without_secret_is_byte_identical():
    u = "https://www.linkedin.com/in/jane-doe-1a2b3c/?trk=public_profile&originalSubdomain=in#experience"
    assert GENERIC.url(u) == u


# ------------------------------------------------------------------ rule 6: HTML

def test_hidden_inputs():
    html = (
        '<form><input type="hidden" name="loginCsrfParam" value="9f8e7d6c-1234">'
        "<input name='session_redirect' type='HIDDEN' value='/feed'>"
        '<input type="hidden" name="ctx" value="QmFzZTY0TG9uZ1JhbmRvbVZhbHVl">'          # token-like, 16+ chars
        f'<input type="hidden" name="x" value="{AJAX}">'
        '<input type="hidden" name="page" value="2">'
        '<input type="text" name="q" value="data engineers in Bengaluru">'
        '<input type="hidden" id="csrf" value="v1">'
        "</form>"
    )
    out = GENERIC.html(html)
    _gone(out, "9f8e7d6c-1234", "/feed", "QmFzZTY0TG9uZ1JhbmRvbVZhbHVl", AJAX, '"v1"')
    assert '<input type="hidden" name="page" value="2">' in out
    assert 'value="data engineers in Bengaluru"' in out
    assert 'name="loginCsrfParam" value="[redacted]"' in out


def test_meta_tags():
    html = ('<meta name="csrf-token" content="abcd1234"><meta property="_csrf" content="x9">'
            '<meta http-equiv="Set-Cookie" content="li_at=zz"><meta name="description" content="Jane Doe - Engineer">')
    out = GENERIC.html(html)
    _gone(out, "abcd1234", '"x9"', "li_at=zz")
    assert '<meta name="description" content="Jane Doe - Engineer">' in out


# ------------------------------------------------------------------ rule 7: structured data and bodies

def test_value_nested_secret_keys():
    data = {"included": [{"entityUrn": "urn:li:fsd_profile:ACoAA", "firstName": "Jane",
                          "session": {"id": 1, "token": "x"}, "tokens": ["a", "b"]}],
            "meta": {"csrfToken": AJAX, "count": 3, "next": "https://x.example.org/?page=2&sid=abcd"},
            "ok": True, "n": None}
    out = GENERIC.value(data)
    item = out["included"][0]
    assert item["session"] == MARK and item["tokens"] == MARK and item["firstName"] == "Jane"
    assert out["meta"]["csrfToken"] == MARK and out["meta"]["count"] == 3
    assert out["meta"]["next"] == "https://x.example.org/?page=2&sid=[redacted]"
    assert out["ok"] is True and out["n"] is None
    assert AJAX not in json.dumps(out)


def test_json_body():
    body = json.dumps({"variables": {"query": "data engineer", "auth": {"bearer": "zz"}},
                       "csrfToken": AJAX, "note": "Bearer tok123456789"})
    out = GENERIC.body(body, "application/json; charset=utf-8")
    _gone(out, AJAX, "tok123456789", '"zz"')
    parsed = json.loads(out)
    assert parsed["variables"]["query"] == "data engineer" and parsed["variables"]["auth"] == MARK
    clean = '{"a":  1, "b": "x"}'
    assert GENERIC.body(clean, "application/json") == clean            # nothing removed → byte for byte


def test_form_body():
    out = GENERIC.body("session_key=jane%40x.org&session_password=hunter22&loginCsrfParam=abc-1&keywords=sales",
                       "application/x-www-form-urlencoded")
    assert out == ("session_key=[redacted]&session_password=[redacted]&loginCsrfParam=[redacted]&keywords=sales")


def test_text_body_and_malformed_json():
    assert GENERIC.body(f"{{not json, csrfToken={AJAX}", "application/json") == "{not json, csrfToken=[redacted]"
    assert GENERIC.body("") == ""
    assert GENERIC.body(None) is None


# ------------------------------------------------------------------ rule 8: headers

def test_headers():
    h = {"Cookie": f"li_at={LI_AT}", "Set-Cookie": "JSESSIONID=x", "Authorization": "Bearer abc12345678",
         "csrf-token": AJAX, "X-Li-Track": '{"clientVersion":"1.13"}', "Accept": "application/json",
         "Referer": "https://www.linkedin.com/feed/?trk=nav&token=abc", "X-Note": "Bearer zz123456789"}
    out = GENERIC.headers(h)
    assert set(out) == {"X-Li-Track", "Accept", "Referer", "X-Note"}
    assert out["Referer"] == "https://www.linkedin.com/feed/?trk=nav&token=[redacted]"
    assert out["X-Note"] == "Bearer [redacted]"
    assert out["X-Li-Track"] == h["X-Li-Track"]
    assert GENERIC.headers({}) == {} and GENERIC.headers(None) == {}   # type: ignore[arg-type]


# ------------------------------------------------------------------ general properties

SAMPLES = [
    f'li_at={LI_AT}; JSESSIONID="{AJAX}"',
    f'<input type="hidden" name="loginCsrfParam" value="{AJAX}"><meta name="csrf-token" content="abc">',
    "https://a:b@x.example.org/?csrfToken=1#access_token=2",
    f"Bearer abc1234567 Basic dXNlcjpwYXNz {JWT}",
    '{&quot;csrfToken&quot;:&quot;ajax:1234567&quot;} {"sessionId": "x"} {\\"token\\":\\"y\\"}',
    'csrfToken = "abc"; token=[redacted]; x="[redacted]"',
    '<a href="/b?x=1&amp;csrf=zz9"> next=/l?csrfToken=a1 {csrfToken: "q", \'sid\': \'r\'}',
    "https://x.example.org/go?next=https%3A%2F%2Fy.example.org%2F%3Ftoken%3Dabc999%26page%3D2 ajax%3A1234567",
]


@pytest.mark.parametrize("s", SAMPLES)
def test_idempotent(s):
    r = Redactor(["supersecretvalue"])
    for fn in (r.text, r.html, r.url, r.body):
        once = fn(s)
        assert fn(once) == once


def test_realistic_profile_output_untouched():
    profile = {
        "name": "Jane Doe", "headline": "Senior Data Engineer at Acme | Authorization & identity systems",
        "location": "Bengaluru, Karnataka, India", "about": "I run training sessions on secure tokens of trust. "
        "Author of 3 books. Password managers? Ask me.",
        "experience": [{"title": "Data Engineer", "company": "Acme Corp", "dates": "Jan 2020 - Present · 5 yrs",
                        "description": "Built a = b pipelines; x <= y; scale 10x"}],
        "url": "https://www.linkedin.com/in/jane-doe-1a2b3c/",
        "image": "https://media.licdn.com/dms/image/v2/C4D03AQEfXtX4k0pP5A/profile-displayphoto-shrink_800_800/0/1?e=1700000000&v=beta&t=Zx9",
        "company": {"name": "Acme Corp", "industry": "Software Development", "size": "1,001-5,000 employees",
                    "website": "https://acme.example.com/?utm_source=linkedin", "followers": 12345},
        "keywords": "data engineer", "trk": "public_profile", "origin": "GLOBAL_SEARCH_HEADER",
    }
    assert GENERIC.value(profile) == profile
    for v in ("Jane Doe", profile["headline"], profile["about"], profile["image"]):
        assert GENERIC.text(v) == v


def _big_page() -> str:
    block = (
        '<div class="card"><a href="https://www.example.org/events/42?ref=home&amp;page=3">Beach clean-up</a>'
        '<p>Join 120 volunteers on Saturday. Tickets: free. Session one starts at 9:00, a = b, x &lt;= y.</p>'
        '<img src="https://cdn.example.org/img/42.png" alt="beach"><input type="hidden" name="page" value="3">'
        '<script>var count = 3; window.dataLayer = window.dataLayer || [];</script>'
        '<span data-id="card-42">{"title": "Beach", "starts": "2026-12-27T09:00"}</span></div>\n'
    )
    head = ('<!doctype html><html><head><meta charset="utf-8"><meta name="description" content="Volunteer events">'
            '<title>Events</title></head><body>')
    return head + block * ((1_000_000 // len(block)) + 1) + "</body></html>"


def test_one_megabyte_page_without_secrets_is_byte_identical():
    page = _big_page()
    assert len(page) >= 1_000_000
    t0 = time.monotonic()
    out = GENERIC.html(page)
    assert out == page
    assert time.monotonic() - t0 < 10


def test_one_megabyte_page_with_secrets():
    page = _big_page().replace("<body>", f'<body><meta name="csrf-token" content="{AJAX}">', 1)
    page = page.replace("</body>", f'<script>csrfToken="{AJAX}"</script></body>')
    out = GENERIC.html(page)
    assert AJAX not in out and out.count(MARK) >= 2


def test_failing_input_becomes_mark(monkeypatch):
    assert GENERIC.text(b"bytes are not text") == MARK                    # type: ignore[arg-type]
    assert GENERIC.text(None) is None and GENERIC.html(None) is None and GENERIC.url(None) is None

    def boom(s):
        raise RuntimeError("regex engine exploded")
    monkeypatch.setattr(redact, "_shapes", boom)
    assert GENERIC.text("li_at=whatever") == MARK
    assert GENERIC.html("<p>x</p>") == MARK
    assert GENERIC.url("https://x.example.org/") == MARK
    assert GENERIC.body("plain") == MARK
    assert GENERIC.value({"a": "x", "b": 1}) == {"a": MARK, "b": 1}


def test_generic_has_no_exact_values():
    assert GENERIC.text("supersecretvalue") == "supersecretvalue"
    assert Redactor(["supersecretvalue"]).text("supersecretvalue") == MARK


# ------------------------------------------------------------------ regressions (review of the slice)

def test_pairs_nested_inside_a_harmless_value():
    # a harmless name whose value holds a secret pair must not hide it
    out = GENERIC.text('<a href="/b?x=1&amp;csrf=zz9"> next=/login?csrfToken=abc123&x=1 <a href=\'/c?token=q77\'>')
    _gone(out, "zz9", "abc123", "q77")
    assert 'href="/b?x=1&amp;csrf=[redacted]"' in out and "next=/login?csrfToken=[redacted]&x=1" in out
    clean = '<a href="/b?x=1&amp;page=2"> next=/login?from=feed'
    assert GENERIC.text(clean) == clean


def test_javascript_object_literals():
    out = GENERIC.html(f'<script>var cfg = {{csrfToken: "c0ffee-77", page: 2}}; x={{\'sessionId\':\'{AJAX}\'}}</script>')
    _gone(out, "c0ffee-77", AJAX)
    assert 'csrfToken: "[redacted]"' in out and "page: 2" in out
    prose = 'Headline: "Data Engineer". My password: tips. Next session: Q&A.'
    assert GENERIC.text(prose) == prose
    assert GENERIC.text('Headline: "Data Engineer". Password: tips.') == 'Headline: "Data Engineer". Password: [redacted].'



def test_token_in_url_encoded_redirect_parameter():
    u = "https://www.linkedin.com/login?session_redirect=https%3A%2F%2Fwww.linkedin.com%2Ffeed%2F%3FcsrfToken%3Dabc999"
    out = GENERIC.url(u)
    _gone(out, "abc999")
    assert out.startswith("https://www.linkedin.com/login?session_redirect=[redacted]")    # secret name: whole value
    u2 = "https://x.example.org/go?next=https%3A%2F%2Fy.example.org%2F%3Ftoken%3Dabc999%26page%3D2&ref=a%20b"
    out2 = GENERIC.url(u2)
    _gone(out2, "abc999")
    assert "page%3D2" in out2 and out2.endswith("&ref=a%20b") and GENERIC.url(out2) == out2
    clean = "https://x.example.org/go?next=https%3A%2F%2Fy.example.org%2F%3Fpage%3D2&q=a+b"
    assert GENERIC.url(clean) == clean


def test_url_encoded_ajax_shape():
    out = GENERIC.text("seen JSESSIONID%3D%22ajax%3A4567890123%22 in a log")
    _gone(out, "4567890123")


# ------------------------------------------------------------------ regressions (audit of slice R; strip on the machine)

def test_value_that_only_begins_with_mark_is_replaced_whole():
    assert GENERIC.text("csrf=ajax:12345678901234567890tail") == "csrf=[redacted]"
    assert Redactor(["abcdefgh12345678"]).text("csrf=abcdefgh12345678.SIGNATUREPART") == "csrf=[redacted]"
    assert GENERIC.text("token=[redacted]abc; x=1") == "token=[redacted]; x=1"
    assert GENERIC.text('csrf="[redacted]tail" csrf=&quot;[redacted]x&quot;') == 'csrf="[redacted]" csrf=&quot;[redacted]&quot;'
    assert GENERIC.text("csrf=[redacted]; li_at=[redacted]") == "csrf=[redacted]; li_at=[redacted]"


@pytest.mark.parametrize("s", [
    "Authorization: Bearer abcdefgh-ijklmnop_qrst.uvwx",
    "Bearer abcdefghijklmnopqrstuvwxyzABCDEF",
    "bearer abcd.efgh",
    "Bearer abcdefgh~ijkl",
])
def test_bearer_token_without_a_digit(s):
    out = GENERIC.text(s)
    assert out.endswith("earer [redacted]"), out


def test_bearer_in_prose_is_kept():
    for s in ("the bearer of bad news", "Bearer bonds are risky.", "pay the bearer something."):
        assert GENERIC.text(s) == s


def test_headers_never_raise_and_redact_non_string_values():
    assert GENERIC.headers([("Cookie", "x")]) == {}                         # type: ignore[arg-type]
    assert GENERIC.headers("Cookie: x") == {}                               # type: ignore[arg-type]
    assert GENERIC.headers(42) == {}                                        # type: ignore[arg-type]
    out = GENERIC.headers({"x-foo": [f"li_at={LI_AT}"], "x-bar": {"token": "zz"}, "x-n": 3, 7: "seven"})
    assert out == {"x-foo": ["li_at=[redacted]"], "x-bar": {"token": MARK}, "x-n": 3}
    assert "x-li-identity" not in GENERIC.headers({"x-li-identity": "dXJuOmxp", "Accept": "*/*"})


def test_linkedin_style_blobs_any_third_letter():
    blob = "AQFDAR" + "y" * 40
    assert GENERIC.text(f"some {blob} thing") == f"some {MARK} thing"
    assert GENERIC.text("AQHabcdefghijklmnopqrstuvwxyz0123456789") == MARK
    clean = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAQFabcdefghijklmnopqrstuvwxyz0123456789"
    assert GENERIC.text(clean) == clean                                      # inside a longer run: not a blob


def test_entity_and_unicode_quoted_pairs():
    for q in ("&#34;", "&#x22;", "&#X22;", "\\u0022", "&#034;"):
        s = f"{q}csrfToken{q}:{q}secretval{q},{q}name{q}:{q}Jane{q}"
        out = GENERIC.text(s)
        _gone(out, "secretval")
        assert f"{q}name{q}:{q}Jane{q}" in out
        s2 = f"csrf={q}secretval{q} page={q}2{q}"
        out2 = GENERIC.text(s2)
        _gone(out2, "secretval")
        assert f"page={q}2{q}" in out2 and GENERIC.text(out2) == out2
    for s in ("x ajax&#58;1234567890 y", "x ajax&#x3a;1234567890 y", "x ajax\\u003a1234567890 y", "x AJAX%3a1234567 y"):
        assert GENERIC.text(s) == f"x {MARK} y"
    out = GENERIC.html('<input type="hidden" name="foo" value="ajax&#58;1234567890">')
    _gone(out, "1234567890")


def test_secret_name_colon_token_in_free_text():
    assert GENERIC.text("csrf-token: abcdef1234567890XYZ") == "csrf-token: [redacted]"
    assert GENERIC.text("x-li-identity: dXJuOmxpOm1lbWJlcjoxMjM0NQ") == "x-li-identity: [redacted]"
    assert GENERIC.text("csrfToken: ajaxsecret9.") == "csrfToken: [redacted]."
    assert GENERIC.text('{"csrf":12345678}') == '{"csrf":[redacted]}'
    assert is_secret_name("x-li-identity") and is_secret_name("X-Li-Identity")
    assert GENERIC.text("csrfToken: ajaxsecret") == "csrfToken: [redacted]"      # strong name: any value
    prose = "My password: tips for a strong one. Our session: Q&A. Headline: Data Engineer at Acme"
    assert GENERIC.text(prose) == prose
    assert GENERIC.text("Token: none. Headline: Data Engineer") == "Token: [redacted]. Headline: Data Engineer"


def test_header_dump_lines():
    dump = ("> GET /feed HTTP/1.1\n> Cookie: foo=bar; baz=qux\n< Set-Cookie: sess=abc; Path=/; HttpOnly\n"
            "> Authorization: Bearer abcdefgh\n> Accept: */*\n")
    out = GENERIC.text(dump)
    _gone(out, "foo=bar", "baz=qux", "sess=abc", "abcdefgh")
    assert "> Cookie: [redacted]\n" in out and "< Set-Cookie: [redacted]\n" in out
    assert "> Authorization: Bearer [redacted]\n" in out and "> Accept: */*" in out
    assert GENERIC.text(out) == out


def test_bracketed_property_assignment():
    out = GENERIC.text('window["csrfToken"]="abcdef"; a["page"]="2"')
    assert out == 'window["csrfToken"]="[redacted]"; a["page"]="2"'


def test_exact_values_in_other_spellings():
    import html
    from urllib.parse import quote
    li = "AQEDARabc/def+ghi=jkl_mno-pqr0123456789"
    r = Redactor([li, '"ajax:1234567890123"'])
    for form in (quote(li, safe="").lower(), quote(li, safe=""), li.replace("/", "\\/"),
                 html.escape(li).replace("+", "&#43;"), li.replace("/", "&#x2F;"), li.replace("/", "\\u002f"),
                 li.lower()):
        out = r.text(f"x {form} y")
        assert out == f"x {MARK} y", (form, out)
    assert r.text('v=&quot;ajax:1234567890123&quot;') == f"v={MARK}"
    assert r.text("nothing here") == "nothing here"


def test_escaped_url_userinfo_and_path_parameters():
    assert GENERIC.text("https:\\/\\/u:pw@x.com\\/cb") == "https:\\/\\/x.com\\/cb"
    assert GENERIC.text('{\\"u\\":\\"https:\\/\\/u:pw@x.com\\/cb\\"}') == '{\\"u\\":\\"https:\\/\\/x.com\\/cb\\"}'
    clean = "https:\\/\\/x.com\\/cb?page=2"
    assert GENERIC.text(clean) == clean
    assert GENERIC.url("https://x.com/p;jsessionid=ABC?x=1") == "https://x.com/p;jsessionid=[redacted]?x=1"
    assert GENERIC.text("see https://x.com/p;jsessionid=ABC?x=1 now") == "see https://x.com/p;jsessionid=[redacted]?x=1 now"


def test_value_redacts_bytes():
    assert GENERIC.value({"x": b"li_at=" + LI_AT.encode()}) == {"x": b"li_at=[redacted]"}
    assert GENERIC.value(b"plain") == b"plain"


def test_one_megabyte_page_with_exact_values_is_fast():
    page = _big_page()
    r = Redactor([LI_AT, AJAX, "Profile-Cookie-Value-77"] + [f"cookieval{i:04d}xyz/abc" for i in range(30)])
    t0 = time.monotonic()
    assert r.html(page) == page
    assert time.monotonic() - t0 < 5
    hit = page.replace("Beach clean-up", "Profile-Cookie-Value-77", 1)
    assert "Profile-Cookie-Value-77" not in r.html(hit)


@pytest.mark.parametrize("s", [
    "csrf=ajax:12345678901234567890tail", "Authorization: Bearer abcdefgh-ijklmnop", "&#34;csrf&#34;:&#34;v&#34;",
    "csrf-token: abcdef1234567890XYZ", "Cookie: a=b; c=d", "https:\\/\\/u:pw@x.com\\/cb?token=1",
    "https://x.com/p;jsessionid=ABC?x=1", 'window["sid"]="q"', "AQFDAR" + "y" * 40,
])
def test_idempotent_new_rules(s):
    r = Redactor(["abcdefgh12345678"])
    for fn in (r.text, r.html, r.url, r.body):
        once = fn(s)
        assert fn(once) == once


# ------------------------------------------------------------------ re-audit of slice R: hostile input, URL runs, shapes

def _timed(fn, s, limit=2.0):
    t0 = time.monotonic()
    out = fn(s)
    took = time.monotonic() - t0
    assert took < limit, f"{took:.2f}s on {s[:30]!r}…"
    return out


@pytest.mark.parametrize("fn_name,s", [
    ("html", "<input " * 140000),
    ("html", "<meta " * 160000),
    ("html", '<textarea name="csrf">' * 50000),
    ("html", '<input a="' * 100000),
    ("text", "q" + "=a" * 500000),
    ("html", "q" + "=a" * 500000),
    ("html", "a=" * 500000),
    ("text", "https://a:" * 100000 + "@"),
    ("text", "https:\\/\\/" * 100000 + "@"),
    ("text", "//a:" * 250000 + "@"),
    ("text", "https://" + "u@" * 500000),
    ("text", "csrf%3D" * 140000),
    ("text", 'a=b="' * 250000),
], ids=["input", "meta", "textarea", "input-open-quote", "pairs-chain", "pairs-chain-html", "a=", "scheme-colon",
        "escaped-scheme", "protocol-relative", "userinfo-at-run", "encoded-pairs", "quoted-cookie"])
def test_megabyte_hostile_input_is_linear(fn_name, s):
    fn = getattr(GENERIC, fn_name)
    out = _timed(fn, s)
    assert isinstance(out, str)
    assert _timed(fn, out) == out


def test_tag_reading_is_quote_aware():
    out = GENERIC.html('<input data-x="a>b" type="hidden" name="csrf" value="abc"><p>after</p>')
    assert out == '<input data-x="a>b" type="hidden" name="csrf" value="[redacted]"><p>after</p>'
    out = GENERIC.html("<meta data-x='>' name=\"csrf-token\" content=\"abc\">")
    assert out == "<meta data-x='>' name=\"csrf-token\" content=\"[redacted]\">"
    clean = '<input type=text placeholder=Don\'t value="x"><meta name="description" content="a > b">'
    assert GENERIC.html(clean) == clean


def test_unterminated_or_overlong_tag_fails_closed():
    assert GENERIC.html('<p>hi</p><input type="hidden" name="csrf" value="abc') == f"<p>hi</p>{MARK}"
    out = GENERIC.html('<p>hi</p><input type="hidden" name="csrf" value="abc>tail')     # quote never closed
    assert "abc" not in out and out.startswith(f"<p>hi</p>{MARK}")
    big = '<input type="hidden" name="x" data-a="' + "z" * (redact._MAX_TAG + 10) + '" value="abc"><p>end</p>'
    out = GENERIC.html(big)
    assert out == f"{MARK}<p>end</p>"                                          # the whole over-long tag goes
    big_q = '<input type="hidden" name="x" data-a="' + "z>" * redact._MAX_TAG + '" value="abc"><p>end</p>'
    assert GENERIC.html(big_q) == f"{MARK}<p>end</p>"                         # `>` inside the quote is text


def test_textarea_with_secret_name():
    out = GENERIC.html('<form><textarea name=csrf>secretvalue</textarea><textarea name="bio">Hello</textarea></form>')
    assert out == f'<form><textarea name=csrf>{MARK}</textarea><textarea name="bio">Hello</textarea></form>'
    assert GENERIC.html('<TEXTAREA id="csrfToken">abc') == f'<TEXTAREA id="csrfToken">{MARK}'
    assert GENERIC.html("<textarea name=csrf></textarea>") == "<textarea name=csrf></textarea>"


def test_pairs_nested_deeply_are_capped():
    assert GENERIC.text("q=a=a=a=a=a=a=a") == f"q=a=a=a=a={MARK}"
    assert GENERIC.text("next=/a?b=/c?csrf=zz9") == f"next=/a?b=/c?csrf={MARK}"
    assert GENERIC.text("x=1 y=2 z=a=b") == "x=1 y=2 z=a=b"


B3_CASES = [
    "see https://x.com/a,https://u:pw@y.com/b",
    "https://x.com/a|https://u:pw@y.com/b",
    "https://x.com/a?q=1&next=https://u:pw@y.com/",
    "&quot;a&quot;:&quot;https://x.com/a&quot;,&quot;b&quot;:&quot;https://u:pw@y.com/b&quot;",
    "&#34;a&#34;:&#34;https://x.com/a&#34;,&#34;b&#34;:&#34;https://u:pw@y.com/b&#34;",
    r"\u0022a\u0022:\u0022https:\/\/x.com\/a\u0022,\u0022b\u0022:\u0022https:\/\/u:pw@y.com\/b\u0022",
    r'"https:\/\/x.com\/a\",\"b\":\"https:\/\/u:pw@y.com\/b"',
    'src="//u:pw@y.com/a"',
    "wss://u:pw@y.com/socket",
    "HTTPS://u:pw@y.com/",
    "https://u:p/w@y.com/", "https://u:p?w@y.com/", "https://u:p#w@y.com/", "https://u:p@w@y.com/",
]


@pytest.mark.parametrize("s", B3_CASES)
def test_userinfo_dropped_at_every_url(s):
    for fn in (GENERIC.text, GENERIC.html, GENERIC.url):
        out = fn(s)
        assert "u:p" not in out and "pw@" not in out and "w@y" not in out, out
        assert "y.com" in out and fn(out) == out


def test_userinfo_rule_keeps_ports_paths_and_emails():
    for clean in ("https://x.com:8080/@jane/posts", "https://medium.com/@jane", "mail jane@x.com // note",
                  "https://x.com/a?email=jane@x.com", "a // b@c", '&quot;https://x.com&quot;,&quot;me@y.com&quot;'):
        assert GENERIC.text(clean) == clean, clean


def test_url_runs_end_at_quotes_in_any_spelling():
    s = "https://x.com/a;jsessionid=ABC123&quot;,&quot;https://y.com/b?page=2"
    assert GENERIC.text(s) == "https://x.com/a;jsessionid=[redacted]&quot;,&quot;https://y.com/b?page=2"
    s = r"\u0022https:\/\/y.com\/b?x=2&amp;csrfToken=SECRETABC\u0022,\u0022n\u0022"
    assert GENERIC.text(s) == r"\u0022https:\/\/y.com\/b?x=2&amp;csrfToken=[redacted]\u0022,\u0022n\u0022"


def test_path_parameter_keeps_fragment():
    assert GENERIC.url("https://x.com/a;JSESSIONID=ABC123#frag") == "https://x.com/a;JSESSIONID=[redacted]#frag"
    assert GENERIC.text("see https://x.com/a;jsessionid=ABC#top now") == "see https://x.com/a;jsessionid=[redacted]#top now"
    assert GENERIC.text("csrf=pa#ss") == "csrf=[redacted]"                       # a raw value loses everything


def test_url_encoded_pairs_in_free_text():
    assert GENERIC.text("csrfToken%3Dabc") == "csrfToken%3D[redacted]"
    assert GENERIC.text("next%3FcsrfToken%3Dabc%26page%3D2") == "next%3FcsrfToken%3D[redacted]%26page%3D2"
    assert GENERIC.text("a%3Db%26token%3Dxyz123") == "a%3Db%26token%3D[redacted]"
    clean = "q%3Dsales%26page%3D2"
    assert GENERIC.text(clean) == clean


def test_quoted_part_inside_an_unquoted_cookie_value():
    out = GENERIC.text('cookie=bcookie="v=2&abc"; lang=en')
    assert out == "cookie=[redacted]; lang=en"


def test_exact_values_as_named_entities():
    sec = "AbC/dEf+GhI=jKl_123"
    r = Redactor([sec])
    for form in (sec.replace("/", "&sol;"), sec.replace("=", "&equals;"), sec.replace("+", "&plus;"),
                 sec.replace("_", "&lowbar;")):
        assert r.text(f"x {form} y") == f"x {MARK} y", form


@pytest.mark.parametrize("prose", [
    "My session: Introduction to AI", "Keynote session: Keynote", "The token: Unbelievable things happened",
    "Your password: Use a strong passphrase", "my session: INTRODUCTION", "Next session: Machine-Learning basics",
    "Signature: Product", "OTP: 123456", "Auth: Unbelievable", "session title: Intro", "the cookie: chocolate chip",
    "Session title: Keynote", "Sessions: 3", "Tokenomics: Basics",
])
def test_colon_rule_keeps_plain_words(prose):
    # weak labels (several words, or a secret name that is not strong) keep a value that is not token-shaped
    assert GENERIC.text(prose) == prose


@pytest.mark.parametrize("s,want", [
    ("csrf-token: abcdef1234567890XYZ", "csrf-token: [redacted]"),
    ("csrfToken: ajaxsecret9", "csrfToken: [redacted]"),               # a digit
    ("session: abc/defgh", "session: [redacted]"),                     # one of + / = _ ~ %
    ("token: abcdefghijklmnopqrstu", "token: [redacted]"),             # 20+ characters
    ("token: abcdEFghij", "token: [redacted]"),                        # mixed case beyond an initial capital
    ("JSESSIONID: ajaxsecret99", "JSESSIONID: [redacted]"),
    ("csrf: [redacted]tailpart", "csrf: [redacted]"),                  # partly replaced: the whole value goes
])
def test_colon_rule_redacts_token_shapes(s, want):
    assert GENERIC.text(s) == want


@pytest.mark.parametrize("s,want", [
    ("csrfToken: ajaxsecret", "csrfToken: [redacted]"),
    ("Session: abc", "Session: [redacted]"),                           # accepted over-redaction of a heading
    ("Session: Keynote", "Session: [redacted]"),
    ("Password: hunter", "Password: [redacted]"),
    ("token: x", "token: [redacted]"),
    ("access_token: abc.", "access_token: [redacted]."),
    ("accessToken: abc", "accessToken: [redacted]"),
    ("refresh-token: abc", "refresh-token: [redacted]"),
    ("client_secret: abc", "client_secret: [redacted]"),
    ("XSRF-TOKEN: abc", "XSRF-TOKEN: [redacted]"),
    ("x-csrf: abc", "x-csrf: [redacted]"),
    ("JSESSIONID: ab", "JSESSIONID: [redacted]"),
    ("li_at: q", "li_at: [redacted]"),
    ("li_rm: q", "li_rm: [redacted]"),
    ("bcookie: v", "bcookie: [redacted]"),
    ("X-Li-Identity: abc", "X-Li-Identity: [redacted]"),
    ("api_key: abc", "api_key: [redacted]"),
    ("apiKey: abc", "apiKey: [redacted]"),
    ("sessionId: abc", "sessionId: [redacted]"),
    ("sid: abc", "sid: [redacted]"),
    ("__Secure-session: abc", "__Secure-session: [redacted]"),
    ("my csrf: abc", "my csrf: [redacted]"),                           # compound names stay strong after a word
    ("(session: abc)", "(session: [redacted])"),                      # not after a word: strong
    ("my session: Ab3defghij", "my session: [redacted]"),              # weak label, token-shaped value
    ("Auth: Abcdefgh1", "Auth: [redacted]"),                           # weak name, token-shaped value
])
def test_colon_rule_strong_names_lose_any_value(s, want):
    out = GENERIC.text(s)
    assert out == want
    assert GENERIC.text(out) == out


@pytest.mark.parametrize("s,want", [
    ("log: Authorization: Custom abc123, next", "log: Authorization: Custom [redacted], next"),
    ("x proxy-authorization: Basic plainword.", "x proxy-authorization: Basic [redacted]."),
    ("Authorization: Bearer [redacted]tail", "Authorization: Bearer [redacted]"),
    ("Authorization: plain", "Authorization: [redacted]"),
])
def test_authorization_inline_keeps_scheme_drops_credentials(s, want):
    out = GENERIC.text(s)
    assert out == want
    assert GENERIC.text(out) == out


@pytest.mark.parametrize("s", ["csrf: ", "Session:", "token: ...", "Password:  \n"])
def test_colon_rule_empty_value_is_kept(s):
    assert GENERIC.text(s) == s


_FUZZ_PIECES = list("abc=;&\"' :/\\?#@%<>[]{}u0022&#34;ajax123AQEtoken csrf li_at Bearer redacted\n") + [
    "[redacted]", "csrf=", "&quot;", "\\u0022", "li_at=", "Bearer ", "ajax:1234567", "https://", "https:\\/\\/",
    '"csrfToken":"', "Cookie: ", "&#34;", ":", "eyJ", "<input ", "<meta ", "<textarea name=csrf>", "</textarea>",
    "type=hidden ", "value=", ">", "%3D", "//", "u:pw@", "#frag", "Session: ", "Introduction", "My ",
    "Authorization: ", "Token: ", "Bearer x ",
]


def test_idempotent_on_random_input():
    rng = random.Random(20261222)
    r = Redactor(["abcdefgh12345678", "AQEDARxxxxyyyyzz"])
    fns = (GENERIC.text, GENERIC.html, r.text, r.html, r.url, r.body)
    for _ in range(4000):
        s = "".join(rng.choice(_FUZZ_PIECES) for _ in range(rng.randint(1, 40)))
        for fn in fns:
            once = fn(s)
            assert fn(once) == once, (fn.__name__, s, once)


# ------------------------------------------------------------------ final audit of slice R: strong values whole

@pytest.mark.parametrize("s,want", [
    ("password: p@ssw0rd!", "password: [redacted]"),
    ("password:\tp@ss", "password:\t[redacted]"),
    ("password: p\\@ss", "password: [redacted]"),
    ("password: #abc123", "password: [redacted]"),
    ("secret: *abc*", "secret: [redacted]"),
    ("secret: (abc)", "secret: [redacted]"),
    ("token: !abc", "token: [redacted]"),
    ("password: пароль123", "password: [redacted]"),
    ("secret: été123", "secret: [redacted]"),
    ("token: 'unterminated", "token: [redacted]"),
    ("(session: abc)", "(session: [redacted])"),                    # an unbalanced closer stays
    ("x \"password: abc\" y", "x \"password: [redacted]\" y"),        # a closing quote stays
    ("token: abc, next", "token: [redacted], next"),
    ('{"token":12345,"x":1}', '{"token":[redacted],"x":1}'),          # JSON: the value ends at `,`
    ('{"csrfToken":"abc","x":1}', '{"csrfToken":"[redacted]","x":1}'),
    ("<td>password: abc</td>", "<td>password: [redacted]</td>"),      # a tag after the value stays
])
def test_strong_colon_value_goes_whole(s, want):
    out = GENERIC.text(s)
    assert out == want
    assert GENERIC.text(out) == out


@pytest.mark.parametrize("s,want", [
    ("password=(abc)", "password=[redacted]"),
    ("password={abc}", "password=[redacted]"),
    ("token=[abc]", "token=[redacted]"),
    ("password=<abc>", "password=[redacted]"),
    ("password=(a b)", "password=[redacted] b)"),                     # through the next whitespace
    ("token=`a b` x", "token=`[redacted]` x"),
    ("password=p&ss", "password=[redacted]"),
    ("token=abc&page=2", "token=[redacted]&page=2"),                  # query-string splitting kept
    ("token=abc&amp;page=2", "token=[redacted]&amp;page=2"),
    ("a=1&amp;b=2&amp;c=3&amp;d=4&amp;e=5&amp;f=6", "a=1&amp;b=2&amp;c=3&amp;d=4&amp;e=5&amp;f=6"),
])
def test_strong_pair_value_starting_with_bracket_or_holding_amp(s, want):
    out = GENERIC.text(s)
    assert out == want
    assert GENERIC.text(out) == out


@pytest.mark.parametrize("s,want", [
    ("csrf-token=&#97;bc", "csrf-token=[redacted]"),
    ("token: &#97;bc123", "token: [redacted]"),
    ("token: a&amp;b", "token: [redacted]"),
    ("csrf=a&amp;b", "csrf=[redacted]"),
    ("csrf=a&#x62;c", "csrf=[redacted]"),
    ("csrf=a&lt;b", "csrf=[redacted]"),
    ("csrf=a&quot;b", "csrf=[redacted]&quot;b"),                      # a quote entity still ends the value
    ("Auth: &#65;bcdefgh1", "Auth: [redacted]"),                      # weak name, entity inside a token
])
def test_entity_split_values_go_whole(s, want):
    out = GENERIC.text(s)
    assert out == want
    assert GENERIC.text(out) == out


@pytest.mark.parametrize("s,want", [
    ("PassWord: hunter", "PassWord: [redacted]"),
    ("PASSWORD: hunter", "PASSWORD: [redacted]"),
    ("pass_word: hunter", "pass_word: [redacted]"),
    ("SECRET_KEY: abcdefgh", "SECRET_KEY: [redacted]"),
    ("secret_key: s3cr", "secret_key: [redacted]"),
    ("secretKey: x", "secretKey: [redacted]"),
    ("x_li_identity: abc", "x_li_identity: [redacted]"),
    ("X_LI_IDENTITY=abc", "X_LI_IDENTITY=[redacted]"),
    ("{ token : `abc` }", "{ token : `[redacted]` }"),
    ("{ token : `a b c` }", "{ token : `[redacted]` }"),
    ("curl -H 'Authorization: Token abc' x", "curl -H 'Authorization: Token [redacted]' x"),
    ('curl -H "Authorization: Bearer abcdefgh1" x', 'curl -H "Authorization: Bearer [redacted]" x'),
])
def test_strong_names_normalised_and_quoted_forms(s, want):
    out = GENERIC.text(s)
    assert out == want
    assert GENERIC.text(out) == out


def test_x_li_identity_spellings_are_secret_names():
    for n in ("x_li_identity", "X_LI_IDENTITY", "x.li.identity", "x-li-identity"):
        assert is_secret_name(n), n


@pytest.mark.parametrize("s", [
    "ajax&colon;5739216180428870563", "ajax:&#53;739216180428870563", "ajax:&#x35;&#x37;39216180428870563",
    "ajax&#58;&#53;&#55;&#51;&#57;&#50;&#49;", "AJAX&COLON;5739216180428870563",
])
def test_ajax_shape_with_entities(s):
    out = GENERIC.text(s)
    assert out == MARK
    assert GENERIC.text(out) == out


@pytest.mark.parametrize("prose", [
    "My password: Use a strong passphrase", "Secretary: Jane", "Note: (see above)", "ratio: 3:4",
])
def test_final_audit_keeps_prose(prose):
    assert GENERIC.text(prose) == prose


@pytest.mark.parametrize("s", [
    "password: " + "p@ss!" * 200000, "password=" + "(" * 1000000, "token=" + "&a" * 500000,
    "token=" + "&amp;" * 200000, "token: " + "&#97;" * 200000, "x: " + "\"" * 1000000,
    "token: \"" * 140000, "{\"token\":" * 100000, "ajax&colon;" * 90000, "a=" + "&aaaa" * 200000 + "=",
])
def test_final_audit_megabyte_inputs_are_linear(s):
    for fn in (GENERIC.text, GENERIC.html):
        out = _timed(fn, s)
        assert _timed(fn, out) == out


@pytest.mark.parametrize("s,want", [
    ('{"name":"li_at","value":"short"}', '{"name":"li_at","value":"[redacted]"}'),
    ('{"name":"JSESSIONID","value":"\\"ajax:1234\\""}', '{"name":"JSESSIONID","value":"[redacted]"}'),
    ('{"name": "lang", "value": "v=2&en"}', '{"name": "lang", "value": "v=2&en"}'),
    ("__Secure-3PSID: abc", "__Secure-3PSID: [redacted]"),
    ("__Secure-1PSIDTS=abc", "__Secure-1PSIDTS=[redacted]"),
])
def test_cookie_export_and_numbered_sid_names(s, want):
    out = GENERIC.text(s)
    assert out == want
    assert GENERIC.text(out) == out


@pytest.mark.parametrize("s,want_head", [
    ("password: x" + ";" * 1000000, "password: [redacted];;"),
    ("password: x" + ")" * 1000000, "password: [redacted]))"),
    ("password: x" + "&quot;" * 150000, "password: [redacted]&quot;"),
    ("x (password: " + "a)" * 300000, "x (password: [redacted])"),
])
def test_strong_value_trailing_trim_is_linear(s, want_head):
    for fn in (GENERIC.text, GENERIC.html):
        out = _timed(fn, s)
        assert out.startswith(want_head)
        assert _timed(fn, out) == out


# R-1: `inner_text` turns `&nbsp;` into `\xa0`; any non-newline whitespace and a full-width colon separate too.
@pytest.mark.parametrize("s,want", [
    ("password:\xa0p@ssw0rd", "password:\xa0[redacted]"),
    ("token:\xa0abcdef123456", "token:\xa0[redacted]"),
    ("csrf-token:\u2003abc123def456", "csrf-token:\u2003[redacted]"),
    ("password:\u3000hunter", "password:\u3000[redacted]"),
    ("password\uff1ap@ss", "password\uff1a[redacted]"),
    ("password\uff1a p@ss", "password\uff1a [redacted]"),
    ("password\xa0:\xa0p@ss rest", "password\xa0:\xa0[redacted] rest"),
    ("Password: p@ss\xa0next", "Password: [redacted]\xa0next"),
    ("password:\u2003p@ss\u2003next", "password:\u2003[redacted]\u2003next"),
    ("Authorization:\xa0Bearer\xa0xyz123secret", "Authorization:\xa0Bearer\xa0[redacted]"),
    ("authorization\uff1aBearer abc", "authorization\uff1aBearer [redacted]"),
    ("Cookie:\xa0li_at=AQEDAxyz; JSESSIONID=ajax:123", "Cookie:\xa0[redacted]"),
    ("x-li-identity\uff1a abcdef", "x-li-identity\uff1a [redacted]"),
])
def test_colon_rule_unicode_separators(s, want):
    for fn in (GENERIC.text, GENERIC.html):
        out = fn(s)
        assert out == want
        assert fn(out) == out


@pytest.mark.parametrize("s", [
    "My session:\xa0Introduction to AI", "password:\npass", "Note\uff1a see above", "ratio:\xa03:4",
])
def test_colon_rule_unicode_separators_keep_prose(s):
    assert GENERIC.text(s) == s


@pytest.mark.parametrize("s", [
    "password:" + "\xa0" * 1000000, "password\uff1a" * 200000, "a" + "\xa0" * 1000000 + ":",
    "token:\u3000" * 150000, "Authorization:\xa0Bearer" + "\xa0" * 500000,
])
def test_colon_rule_unicode_separators_linear(s):
    for fn in (GENERIC.text, GENERIC.html):
        out = _timed(fn, s)
        assert _timed(fn, out) == out
