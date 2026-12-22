"""Redactor.output (spec/local-runner.md P3.9, A68): `outer_html` and `*_html` keys go through html(), every other key
as value(); a large clean output is unchanged. Offline."""
import time

from scraper0.core.redact import GENERIC, MARK, Redactor

COOKIE = "AQEDAR" + "x7Yq" * 12            # a planted session-cookie value (exact secret)
CSRF = "ajax:1234567890123456789"


def card_html(extra: str = "") -> str:
    return (f'<div class="card"><form><input type="hidden" name="csrfToken" value="{CSRF}">'
            f'<input type="hidden" name="session" value="plain-looking-value-123"></form>'
            f"<p>Hiring an AI trainer {extra}</p></div>")


def test_outer_html_goes_through_html_and_a_hidden_csrf_input_is_redacted():
    out = Redactor([COOKIE]).output({"posts": [{"text": "hello", "raw_card": {"outer_html": card_html()}}]})
    html = out["posts"][0]["raw_card"]["outer_html"]
    assert CSRF not in html and "plain-looking-value-123" not in html
    assert "Hiring an AI trainer" in html and MARK in html


def test_keys_ending_in_html_also_go_through_html():
    out = GENERIC.output({"card_html": card_html(), "Inner_HTML": card_html()})
    assert all("plain-looking-value-123" not in v for v in out.values())


def test_value_alone_would_not_catch_the_hidden_input():
    # the reason for the html pass: a hidden input's name and value are separate attributes
    as_value = GENERIC.value({"text": card_html()})["text"]
    assert "plain-looking-value-123" in as_value
    assert "plain-looking-value-123" not in GENERIC.output({"outer_html": card_html()})["outer_html"]


def test_other_keys_go_through_value():
    data = {"text": f"my cookie is {COOKIE}", "url": f"https://www.linkedin.com/feed/?csrfToken={CSRF}",
            "links": [f"https://x.example/?token={COOKIE}"], "reactions": 12, "truncated": False, "none": None,
            "password": "hunter2-long", "raw_card": {"outer_html_len": 20000, "via": {"text": "sdui_text"}}}
    out = Redactor([COOKIE]).output(data)
    assert COOKIE not in str(out) and CSRF not in str(out)
    assert out["password"] == MARK                                      # a secret key, whatever its value
    assert out["reactions"] == 12 and out["truncated"] is False and out["none"] is None
    assert out["raw_card"] == {"outer_html_len": 20000, "via": {"text": "sdui_text"}}
    assert out == Redactor([COOKIE]).value(data)                       # no html key: exactly value()


def test_a_planted_cookie_value_in_outer_html_is_removed():
    out = Redactor([COOKIE]).output({"raw_card": {"outer_html": f'<div data-x="{COOKIE}">post</div>'}})
    assert COOKIE not in out["raw_card"]["outer_html"]


def test_a_non_string_html_value_is_redacted_as_a_value():
    out = GENERIC.output({"outer_html": ["a", {"b": 1}], "x_html": None})
    assert out == {"outer_html": ["a", {"b": 1}], "x_html": None}


def test_a_one_megabyte_clean_output_is_unchanged():
    post = {"source_ref": "urn:li:activity:7212345678901234567", "author_name": "Ana Rao",
            "url": "https://www.linkedin.com/feed/update/urn:li:activity:7212345678901234567/",
            "text": "We are hiring AI trainers in Bengaluru. Apply through the form on our site. " * 30,
            "raw_card": {"outer_html": "<div class=\"post\"><p>" + "Hiring AI trainers in Bengaluru. " * 60
                         + "</p><a href=\"/in/ana-rao/\">Ana Rao</a></div>", "reactions": 3, "links": ["/in/ana-rao/"]}}
    data = {"posts": [post] * 250, "cards_found": 250, "stop_reason": "cap"}
    import json
    assert len(json.dumps(data)) > 1_000_000
    t0 = time.monotonic()
    out = Redactor([COOKIE]).output(data)
    assert out == data
    assert time.monotonic() - t0 < 30


def test_output_fails_closed():
    class Weird(dict):
        def items(self):
            raise RuntimeError("boom")
    assert GENERIC.output(Weird(a=1)) == MARK
