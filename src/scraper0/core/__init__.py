"""Generic learning scraper core: entity specs, recipes (learned layouts), crawler, store.

The public names are loaded lazily (PEP 562), so importing a light submodule such as `scraper0.core.urls` or
`scraper0.core.redact` (the local runner agent does) does not pull in the crawler, the LLM extractor, curl_cffi or
bs4 (A51)."""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

_LAZY = {
    "Crawler": "scraper0.core.crawler",
    "CrawlOptions": "scraper0.core.crawler",
    "EntitySpec": "scraper0.core.entities",
    "FieldSpec": "scraper0.core.entities",
    "EVENT_SPEC": "scraper0.core.entities",
    "BUILTIN_SPECS": "scraper0.core.entities",
    "Store": "scraper0.core.store",
}

__all__ = ["Crawler", "CrawlOptions", "EntitySpec", "FieldSpec", "EVENT_SPEC", "BUILTIN_SPECS", "Store"]

if TYPE_CHECKING:  # pragma: no cover
    from scraper0.core.crawler import CrawlOptions, Crawler
    from scraper0.core.entities import BUILTIN_SPECS, EVENT_SPEC, EntitySpec, FieldSpec
    from scraper0.core.store import Store


def __getattr__(name: str):
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module), name)
    globals()[name] = value          # cache: the next lookup is a plain attribute
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
