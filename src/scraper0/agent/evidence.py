"""Failure evidence of a local write or a dry run (spec/local-runner.md P5.9), captured on the runner.

When a write job (or a dry run) fails after its first page load, and at a dry run's stop, the plan engine calls
`ActionRunner.on_failure(page, step, code)` on the browser thread, before the tab closes; `LocalBrowser` answers it
with `capture(...)` here. What it reads, all inside one 5 s bound:

- the page's URL and title, redacted (2048 / 200 characters);
- `page_text`: the visible text of the plan's `evidence.scope` (the first visible alternative; default
  `[role='dialog']`, `main`, `body`), whitespace as lines, through the job's `Redactor.text` (2,000 characters);
- `dom_excerpt`: the `outerHTML` of the same element, with the contents of `<script>`, `<style>`, `<svg>` and
  `<noscript>` and every `data:` URL removed, then the job's `Redactor.html` (strip on the machine: hidden CSRF
  inputs, session cookie values, tokens), then cut at a tag boundary to 64 KB UTF-8 (`dom_truncated`);
- `screenshot`: the viewport only (never the full page), with `evidence.hide` hidden (`visibility: hidden`) just
  before it and restored just after: JPEG quality 60; over 400 KB, again at quality 35; still over → left out
  (`screenshot_omitted: "too_large"`). A screenshot cannot be redacted pixel by pixel (A86, accepted).

Standard library only, plus the Playwright page it is given (P5.15). Nothing here raises: a part that cannot be
read is left out. `scrub_capture` re-checks a capture's types and caps and redacts its texts again with any
`Redactor`: the agent's loop runs it with the job's redactor and the client with `GENERIC` at the door.
"""
from __future__ import annotations

import base64
import json
import re
import time

CAPTURE_S = 5.0                          # the whole capture's bound
MAX_URL = 2048
MAX_TITLE = 200
MAX_TEXT = 2000
MAX_DOM_BYTES = 64 * 1024
MAX_SHOT_BYTES = 400 * 1024
MAX_MESSAGE = 500
MAX_CAPTURE_BYTES = 1_000_000            # a capture over this, encoded, is not sent (the server drops it too)
SHOT_QUALITIES = (60, 35)
DEFAULT_SCOPE = ("[role='dialog']", "main", "body")
MAX_SELECTORS = 10
_STRIPPED = re.compile(r"(<(script|style|svg|noscript)\b[^>]*>).*?(</\2\s*>|$)", re.I | re.S)
_DATA_URL = re.compile(r"\bdata:[\w.+-]+/[\w.+-]+[^\s\"'()<>]*", re.I)
_HSPACE = re.compile(r"[ \t\f\v\u00a0\u2000-\u200b\u3000]+")
_B64 = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")
JPEG_MAGIC = b"\xff\xd8\xff"

_HIDE_JS = """(sels) => {
  const done = [];
  for (const s of sels) {
    let els = [];
    try { els = Array.from(document.querySelectorAll(s)); } catch (e) { continue; }
    for (const el of els) {
      done.push([el, el.style.getPropertyValue('visibility'), el.style.getPropertyPriority('visibility')]);
      el.style.setProperty('visibility', 'hidden', 'important');
    }
  }
  window.__scraper0_hidden = done;
  return done.length;
}"""
_RESTORE_JS = """() => {
  for (const [el, v, p] of (window.__scraper0_hidden || [])) {
    if (v) { el.style.setProperty('visibility', v, p); } else { el.style.removeProperty('visibility'); }
  }
  delete window.__scraper0_hidden;
}"""


def _selectors(spec, key: str, default=()) -> list[str]:
    raw = spec.get(key) if isinstance(spec, dict) else None
    if not isinstance(raw, list) or not raw:
        return list(default)
    return [s for s in raw if isinstance(s, str) and s.strip()][:MAX_SELECTORS] or list(default)


def lines(text: str | None) -> str:
    """Whitespace as lines: runs of spaces inside a line collapsed, lines trimmed, empty lines dropped."""
    out = []
    for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = _HSPACE.sub(" ", line).strip()
        if line:
            out.append(line)
    return "\n".join(out)


def strip_dom(html: str) -> str:
    """`<script>`, `<style>`, `<svg>` and `<noscript>` emptied (their tags kept) and `data:` URLs removed."""
    return _DATA_URL.sub("data:,", _STRIPPED.sub(lambda m: m.group(1) + (m.group(3) or ""), html or ""))


def cut_html(html: str, max_bytes: int = MAX_DOM_BYTES) -> tuple[str, bool]:
    """→ (html cut to at most `max_bytes` UTF-8 at a tag boundary, whether it was cut)."""
    data = html.encode("utf-8", "replace")
    if len(data) <= max_bytes:
        return html, False
    head = data[:max_bytes].decode("utf-8", "ignore")
    at = head.rfind("<")
    return (head[:at] if at > 0 else head), True


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) out of a JPEG's frame header, or None."""
    i = 2
    n = len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            i += 1 if marker == 0xFF else 2
            continue
        length = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return (w, h) if w and h else None
        i += 2 + length
    return None


def _red_text(redactor, s) -> str:
    try:
        return redactor.text(str(s)) or ""
    except Exception:  # noqa: BLE001 — fail closed
        return ""


def capture(page, spec: dict | None, redactor, step: str | None, code: str, message: str, *,
            timeout_s: float = CAPTURE_S, max_shot_bytes: int = MAX_SHOT_BYTES, clock=time.monotonic) -> dict:
    """The evidence of a failed (or dry-run) local write on `page`, every text part redacted with `redactor` (the
    job's: the profile's session cookie values for the site) before it leaves this function. Never raises; a part
    it could not read in the time left is left out (`screenshot_omitted: "timeout"` for the screenshot)."""
    deadline = clock() + max(0.0, float(timeout_s))

    def left_ms() -> int:
        return int(max(0.0, deadline - clock()) * 1000)

    out: dict = {"step": _red_text(redactor, step)[:200] if step is not None else None,
                 "code": str(code or "")[:64], "message": _red_text(redactor, message or "")[:MAX_MESSAGE],
                 "url": None, "title": None, "page_text": None, "dom_excerpt": None, "dom_truncated": False,
                 "screenshot": None}
    try:
        out["url"] = (redactor.url(str(page.url or "")) or "")[:MAX_URL]
    except Exception:  # noqa: BLE001
        pass
    if left_ms() > 0:
        try:
            out["title"] = _red_text(redactor, " ".join(str(page.title() or "").split()))[:MAX_TITLE] or None
        except Exception:  # noqa: BLE001
            pass
    scope = None
    for css in _selectors(spec, "scope", DEFAULT_SCOPE):
        if left_ms() <= 0:
            break
        try:
            loc = page.locator(css).first
            if loc.is_visible():
                scope = loc
                break
        except Exception:  # noqa: BLE001 — a selector the page refuses: the next one
            continue
    if scope is not None and left_ms() > 0:
        try:
            text = lines(scope.inner_text(timeout=max(1, left_ms())))
            out["page_text"] = _red_text(redactor, text)[:MAX_TEXT]
        except Exception:  # noqa: BLE001
            pass
    if scope is not None and left_ms() > 0:
        try:
            raw = scope.evaluate("e => e.outerHTML", timeout=max(1, left_ms())) if _takes_timeout(scope) \
                else scope.evaluate("e => e.outerHTML")
            red = redactor.html(strip_dom(str(raw or "")))
            if red is not None:
                out["dom_excerpt"], out["dom_truncated"] = cut_html(red)
        except Exception:  # noqa: BLE001
            pass
    shot, omitted = _screenshot(page, _selectors(spec, "hide"), left_ms, max_shot_bytes)
    out["screenshot"] = shot
    if omitted:
        out["screenshot_omitted"] = omitted
    return out


def _takes_timeout(loc) -> bool:
    try:
        import inspect
        return "timeout" in inspect.signature(loc.evaluate).parameters
    except (TypeError, ValueError):
        return False


def _screenshot(page, hide: list[str], left_ms, max_bytes: int) -> tuple[dict | None, str | None]:
    if left_ms() <= 0:
        return None, "timeout"
    hidden = False
    try:
        if hide:
            try:
                page.evaluate(_HIDE_JS, hide)
                hidden = True
            except Exception:  # noqa: BLE001 — nothing hidden: the screenshot is still taken
                pass
        for quality in SHOT_QUALITIES:
            ms = left_ms()
            if ms <= 0:
                return None, "timeout"
            try:
                data = page.screenshot(type="jpeg", quality=quality, full_page=False, timeout=ms)
            except Exception as e:  # noqa: BLE001 — a page that never settles (fonts), or a closed tab
                # by the error first: Playwright's timer can fire some ms before this clock reaches the deadline
                return None, "timeout" if type(e).__name__ == "TimeoutError" or left_ms() <= 0 else "failed"
            if not isinstance(data, (bytes, bytearray)) or not bytes(data).startswith(JPEG_MAGIC):
                return None, "failed"
            if len(data) <= max_bytes:
                w, h = jpeg_size(bytes(data)) or (0, 0)
                return {"mime": "image/jpeg", "data_b64": base64.b64encode(bytes(data)).decode("ascii"),
                        "width": w, "height": h}, None
        return None, "too_large"
    finally:
        if hidden:
            try:
                page.evaluate(_RESTORE_JS)
            except Exception:  # noqa: BLE001
                pass


def _shot_ok(shot) -> dict | None:
    """A screenshot part as it may be sent: a JPEG within the cap, base64, with integer sizes; else None."""
    if not isinstance(shot, dict) or shot.get("mime") != "image/jpeg" or not isinstance(shot.get("data_b64"), str):
        return None
    b64 = shot["data_b64"]
    if not _B64.match(b64) or len(b64) > (MAX_SHOT_BYTES * 4) // 3 + 4:
        return None
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception:  # noqa: BLE001
        return None
    if not raw.startswith(JPEG_MAGIC) or len(raw) > MAX_SHOT_BYTES:
        return None
    w, h = shot.get("width"), shot.get("height")
    w = w if isinstance(w, int) and not isinstance(w, bool) and 0 <= w <= 100_000 else 0
    h = h if isinstance(h, int) and not isinstance(h, bool) and 0 <= h <= 100_000 else 0
    return {"mime": "image/jpeg", "data_b64": b64, "width": w, "height": h}


def scrub_capture(cap, redactor, *, step=..., code=None, message=None) -> dict | None:
    """A capture as it may leave this machine: every text part through `redactor` again (the html part through
    `html()`), the caps applied again, the screenshot kept only when it is a JPEG within its cap. `step`, `code`
    and `message`, when given, replace the capture's own (the failure as it is finally reported). → None when
    `cap` is not a capture, or when it is still over 1 MB encoded."""
    if not isinstance(cap, dict):
        return None
    try:
        out: dict = {}
        st = cap.get("step") if step is ... else step
        out["step"] = _red_text(redactor, st)[:200] if st is not None else None
        out["code"] = str(code if code is not None else cap.get("code") or "")[:64]
        msg = message if message is not None else cap.get("message")
        out["message"] = _red_text(redactor, msg or "")[:MAX_MESSAGE]
        url = cap.get("url")
        out["url"] = (redactor.url(url) or "")[:MAX_URL] if isinstance(url, str) else None
        title = cap.get("title")
        out["title"] = _red_text(redactor, title)[:MAX_TITLE] if isinstance(title, str) else None
        text = cap.get("page_text")
        out["page_text"] = _red_text(redactor, text)[:MAX_TEXT] if isinstance(text, str) else None
        dom = cap.get("dom_excerpt")
        truncated = cap.get("dom_truncated") is True
        if isinstance(dom, str):
            red = redactor.html(dom)
            dom, cut = cut_html(red if isinstance(red, str) else "")
            truncated = truncated or cut
        else:
            dom = None
        out["dom_excerpt"], out["dom_truncated"] = dom, truncated
        out["screenshot"] = _shot_ok(cap.get("screenshot"))
        omitted = cap.get("screenshot_omitted")
        if out["screenshot"] is None and isinstance(omitted, str) and omitted in ("too_large", "timeout", "failed"):
            out["screenshot_omitted"] = omitted
        elif out["screenshot"] is None and cap.get("screenshot") is not None:
            out["screenshot_omitted"] = "failed"
    except Exception:  # noqa: BLE001 — fail closed: no capture rather than an unredacted one
        return None
    if size_of(out) > MAX_CAPTURE_BYTES:
        return None
    return out


def size_of(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8", "replace"))
