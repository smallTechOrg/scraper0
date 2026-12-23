"""RenderWire: `core.render.RenderResult` as the runner sends it (spec/local-runner.md "Calling a local action").

What must not leave the machine is removed here, whatever the browser layer handed over: credential request headers
(filtered again with `clean_headers`), `Set-Cookie` and credential response headers, and `raw_secret_values`; then
every part of it (HTML, final URL, each call's URL, bodies and header values) goes through the job's redactor
(spec/local-runner.md P2.1), with the values of the dropped credential headers as exact secrets too.
`json_responses` is not sent: `from_wire` rebuilds it from `requests` with render.py's rule."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

from scraper0.agent.browser import RenderError, evidence_of
from scraper0.core.redact import GENERIC, Redactor
from scraper0.core.render import (MAX_CAPTURED, MAX_JSON_BYTES, MAX_JSON_RESPONSES, CapturedRequest, RenderResult,
                                  _site, clean_headers)

MAX_HTML_BYTES = 3_000_000        # over this the job fails: result_too_large
MAX_BODY_BYTES = 500_000          # a captured body over this is sent as null
MAX_RESULT_BYTES = 8_000_000      # the encoded result; the largest bodies are set to null until it fits


def _size(text: str | None) -> int:
    return len(text.encode("utf-8", "replace")) if text else 0


def _response_headers(headers: dict) -> dict:
    keep, _ = clean_headers(headers)
    return {k: v for k, v in keep.items() if not k.startswith("set-cookie")}


def _call(c: CapturedRequest, red) -> dict:
    headers, dropped = clean_headers(c.headers)
    secret = list(dict.fromkeys([*(c.secret_headers or []), *dropped]))
    request_type = str(headers.get("content-type") or "")
    body = c.body if _size(c.body) <= MAX_BODY_BYTES else None
    return {"method": c.method, "url": red.url(c.url) or "", "headers": red.headers(headers),
            "body": red.body(body, request_type) if body is not None else None,
            "status": int(c.status), "content_type": c.content_type or "",
            "response": red.body(c.response, c.content_type or "") if c.response is not None else None,
            "secret_headers": secret, "response_headers": red.headers(_response_headers(c.response_headers))}


def raw_secrets(r: RenderResult) -> list[str]:
    """The values of the credential headers the browser dropped from the captured calls (kept in memory only):
    exact values for the job's redactor. Never sent or logged."""
    out: list[str] = []
    for c in r.requests or []:
        for v in (getattr(c, "raw_secret_values", None) or {}).values():
            if isinstance(v, str) and v:
                out.append(v)
                scheme, _, rest = v.partition(" ")
                if rest and scheme.lower() in ("bearer", "basic", "token"):
                    out.append(rest.strip())
    return out


def encoded_size(wire: dict) -> int:
    return len(json.dumps(wire).encode("utf-8"))


def to_wire(r: RenderResult, redactor=None) -> dict:
    """→ RenderWire, redacted, with the size caps applied. `redactor` is the job's (None → `core.redact.GENERIC`);
    the render's own `raw_secret_values` are always searched for as exact values as well.
    Raises RenderError("result_too_large")."""
    red = redactor or GENERIC
    raws = raw_secrets(r)
    if raws:
        red = _Both(red, Redactor(raws))
    html = r.html or ""
    if _size(html) > MAX_HTML_BYTES:
        raise RenderError("result_too_large", f"the page's HTML is {_size(html)} bytes; the limit is {MAX_HTML_BYTES}",
                          evidence_of(red.url(r.final_url) or "", red.html(html[:200_000])))
    html = red.html(html) or ""
    final_url = red.url(r.final_url or "") or ""
    calls = [_call(c, red) for c in list(r.requests or [])[:MAX_CAPTURED]]
    dropped = 0
    for c in calls:
        if c["response"] is not None and _size(c["response"]) > MAX_BODY_BYTES:
            c["response"], dropped = None, dropped + 1
    wire = {"html": html, "final_url": final_url, "requests": calls, "opened": [], "dropped_responses": dropped}
    total = encoded_size(wire)
    while total > MAX_RESULT_BYTES:
        with_body = [c for c in calls if c["response"] is not None]
        if not with_body:
            raise RenderError("result_too_large", f"the result is {total} bytes; the limit is {MAX_RESULT_BYTES}",
                              evidence_of(final_url, html))
        max(with_body, key=lambda c: len(c["response"]))["response"] = None
        wire["dropped_responses"] += 1
        total = encoded_size(wire)
    return wire


class _Both:
    """Two redactors, one after the other (the job's, then the render's own exact values)."""
    def __init__(self, first, second):
        self.first, self.second = first, second

    def __getattr__(self, name):
        a, b = getattr(self.first, name), getattr(self.second, name)
        return lambda *args, **kw: b(a(*args, **kw), *args[1:], **kw)


def from_wire(d: dict, url: str | None = None) -> RenderResult:
    """RenderWire → RenderResult. `url` is the URL the job asked for: render.py keeps the JSON responses of THAT
    site, so with it the rebuilt `json_responses` are exactly the renderer's. Without it the final URL stands in,
    which names the same site: the runner fails a job that ended on another host (`off_site_redirect`) and sends
    no result for it."""
    final = d.get("final_url") or ""
    site = _site(urlsplit(url or final).hostname or "")
    calls, pairs = [], []
    for c in d.get("requests") or []:
        req = CapturedRequest(c.get("method") or "GET", c.get("url") or "", dict(c.get("headers") or {}), c.get("body"),
                              int(c.get("status") or 0), c.get("content_type") or "", c.get("response"),
                              list(c.get("secret_headers") or []), dict(c.get("response_headers") or {}))
        calls.append(req)
        if (req.method == "GET" and req.status == 200 and "json" in req.content_type and req.response is not None
                and len(req.response) <= MAX_JSON_BYTES and _site(urlsplit(req.url).hostname or "") == site
                and len(pairs) < MAX_JSON_RESPONSES):
            pairs.append((req.url, req.response))
    return RenderResult(html=d.get("html") or "", final_url=final, json_responses=pairs, requests=calls,
                        opened=list(d.get("opened") or []))
