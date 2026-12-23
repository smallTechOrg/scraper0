"""A51: scraper0.core is lazy, and the light modules the runner agent needs do not pull in the crawler stack."""
from __future__ import annotations

import json
import subprocess
import sys

HEAVY = ["scraper0.core.crawler", "scraper0.core.llm_extract", "curl_cffi", "bs4"]


def _loaded_after(code: str) -> list[str]:
    script = code + f"\nimport json, sys\nprint(json.dumps([m for m in {HEAVY!r} if m in sys.modules]))"
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_light_modules_do_not_load_the_crawler_stack():
    for mod in ("scraper0.core.urls", "scraper0.core.redact", "scraper0.core.render", "scraper0.core.action_plans"):
        assert _loaded_after(f"import {mod}") == [], mod
    assert _loaded_after("import scraper0.core.urls, scraper0.core.redact, scraper0.core.render, "
                         "scraper0.core.action_plans") == []


def test_redact_and_urls_are_standard_library_only():
    script = ("import sys\nbefore = set(sys.modules)\nimport scraper0.core.redact, scraper0.core.urls\n"
              "new = sorted(m for m in set(sys.modules) - before if m.startswith('scraper0') and "
              "m not in ('scraper0', 'scraper0.core', 'scraper0.core.redact', 'scraper0.core.urls'))\nprint(new)")
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120, check=True)
    assert out.stdout.strip() == "[]"


def test_public_names_still_import():
    from scraper0.core import BUILTIN_SPECS, EVENT_SPEC, CrawlOptions, Crawler, EntitySpec, FieldSpec, Store
    from scraper0.core.crawler import Crawler as C
    from scraper0.core.store import Store as S
    assert Crawler is C and Store is S and BUILTIN_SPECS and EVENT_SPEC and CrawlOptions and EntitySpec and FieldSpec
    import scraper0.core as core
    assert set(core.__all__) <= set(dir(core))


def test_unknown_core_attribute_raises():
    import pytest

    import scraper0.core as core
    with pytest.raises(AttributeError):
        core.NoSuchThing  # noqa: B018


def test_is_public_url_moved_but_still_importable():
    import scraper0.core.fetch as fetch
    import scraper0.core.render as render
    import scraper0.core.urls as urls
    assert fetch.is_public_url is urls.is_public_url
    assert render.is_public_url is urls.is_public_url
    assert urls.is_public_url("ftp://example.org/") is False
    assert urls.is_public_url("http://127.0.0.1:8765/") is False


def test_url_helpers_behave_as_before():
    from scraper0.core.urls import DEFAULT_PORTS, MAX_URL_CHARS, bare_host, encodable, same_site_url, strict_url
    assert MAX_URL_CHARS == 8192 and DEFAULT_PORTS == {"http": 80, "https": 443}
    assert bare_host("www.example.com") == "example.com" and bare_host("www.com") == "www.com"
    assert encodable("ok") and not encodable("\ud800")
    assert strict_url("https://Example.COM:8443/a?b=1#f") == ("https", "example.com", 8443, "/a", "b=1")
    assert same_site_url("https://example.com/x", "http://www.example.com") == "https://example.com/x"
    import pytest
    for bad in ("https://u:p@example.com", "https://example.com\\@evil.org", "http://[::1]/", "ftp://x"):
        with pytest.raises(ValueError):
            strict_url(bad)
