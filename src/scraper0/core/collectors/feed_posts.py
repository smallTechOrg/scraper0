"""The `feed_posts` collector (spec/local-runner.md P3.3): reads a list of posts off the run's page.

Ported from sales0's live-proven scraper (`search.py`, `parsing.py`, `permalink.py`, `urls.py`,
`relative_time.py`): three card strategies tried in order (outermost "sdui" posts, URN attributes and post links,
role=listitem cards with post markers), the longest text candidate outside excluded containers, author lines
filtered by a skip pattern, URNs from links and HTML only when exactly one post is named, a bounded "see more" per
card, and the copy-link menu item matched to its card by component key, with the copy intercepted in the page.

This module holds the algorithm only. It names no site: every selector, label, regex, URL shape and limit comes
from the plan's `collect` step (`selectors`, `limits`), and the collector clamps every limit into its own bounds.
A test scans this file for site literals.

What it does on the page, through the engine's `CollectEnv` (P3.4): it waits for the first content, scrolls the
result column until no growth (paced, checkpointed), clicks "see more" toggles, reads the cards, and, when asked,
opens a post's control menu and clicks the copy-link item. It never navigates, opens a tab, types, makes a request
of its own or follows a copied short link. While links are captured, a clipboard hook in the page records every
page-script write (`navigator.clipboard`, the `Clipboard` prototype a cached object still uses, `execCommand("copy")`
and the `copy` event) and never calls an original, so the person's real clipboard is untouched; everything it
replaced is put back when capture ends, on every exit path.
"""
from __future__ import annotations

import functools
import re
import time
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from scraper0.core import page_input
from scraper0.core.plans import PlanError

if TYPE_CHECKING:  # the engine's service bundle (core/action_plans.py, slice P); never imported at run time here
    from scraper0.core.action_plans import CollectEnv

# ------------------------------------------------------------------ the step's contract

_LIST_KEYS = frozenset({
    "sdui_text", "sdui_text_exclude", "listitem_post_markers", "listitem_text", "urn_attributes", "urn_prefixes",
    "post_links", "author_name_in_anchor", "author_aria_label_strip", "text_selectors", "see_more_aria",
    "short_link_hosts", "post_path_markers", "profile_path_prefixes", "search_path_prefixes",
})
_INT_KEYS = frozenset({"source_ref_key_max_len"})
_STR_KEYS = frozenset({
    "sdui_post", "sdui_listitem", "sdui_listitem_key_re", "key_attr", "sdui_actor", "sdui_expand",
    "sdui_control_menu", "sdui_scroll_container", "listitem_card", "listitem_menu", "listitem_menu_label_re",
    "listitem_key_prefix_re", "card_containers", "feed_update_href_re", "posts_slug_href_re", "any_urn_re",
    "urn_re", "author_anchor", "legacy_author_name", "legacy_author_profile_link", "legacy_author_headline",
    "legacy_relative_time", "headline_skip_re", "relative_time_short_re", "relative_time_long_re",
    "see_more_text_candidates", "see_more_text_re", "see_more_exclude_re", "legacy_see_more", "legacy_no_results",
    "no_results_text_tags", "no_results_prefix", "no_results_exact", "control_menu_trigger_label_re",
    "copy_link_text", "doc_menu", "reshare_marker", "permalink_template",
})
SELECTOR_KEYS: frozenset[str] = _LIST_KEYS | _INT_KEYS | _STR_KEYS

# name → (min, max, default)
LIMITS: dict[str, tuple[int, int, int]] = {
    "max_posts": (1, 100, 20),
    "max_scrolls": (0, 30, 20),
    "no_growth_scrolls": (1, 5, 2),
    "growth_wait_ms": (500, 10_000, 2500),
    "content_wait_ms": (1000, 30_000, 15_000),
    "max_expands": (0, 60, 40),
    "max_permalinks": (0, 20, 15),
    "permalink_misses": (1, 5, 3),
}

_PLACEHOLDER = re.compile(r"\{[A-Za-z_][\w.\-]*\}")
# Python-only regex syntax a page's JavaScript would reject (named groups, inline flags, possessive/atomic forms).
_NOT_JS = re.compile(r"\(\?P|\(\?[aiLmsux]+[:)]|\(\?>|\\A|\\Z")

DEADLINE_S = 60.0          # an interactive phase is skipped when the run has less than this left
POLL_MS = 250              # growth and first-content polls
SETTLE_MS = 1000           # before an empty read is blamed on the page's layout
CLICK_TIMEOUT_MS = 3000
MENU_ITEM_WAIT_MS = 2000   # wait for the copy-link item to be visible
MENU_ITEM_POLL_MS = 100
COPIED_POLLS, COPIED_POLL_MS = 15, 100     # read the copied string for about 1.5 s
TEXT_HEAD_CHARS = 30
KEY_REF_PREFIX = "ck:"
CARD_TEXT_CAP = 20_000
CARD_HTML_CAP = 20_000
TRIGGER_CSS = 'button, [role="button"]'
OPTIONAL_POST_FIELDS = ("author_name", "author_profile_url", "author_headline", "posted_relative")


class ParseError(ValueError):
    """One card could not be turned into a post."""


class TextMissing(ParseError):
    """A card with a ref but no readable post text (counted in `field_misses["text"]`, not as a parse error)."""


def validate(step: dict) -> None:
    """A malformed `selectors` or `limits` block of a `feed_posts` collect step → PlanError naming it."""
    sid = step.get("id") or "collect"
    sel = step.get("selectors")
    if not isinstance(sel, dict):
        raise PlanError(f"step {sid}: feed_posts needs a selectors object")
    missing = sorted(SELECTOR_KEYS - set(sel))
    extra = sorted(set(sel) - SELECTOR_KEYS)
    if missing:
        raise PlanError(f"step {sid}: selectors is missing {', '.join(missing)}")
    if extra:
        raise PlanError(f"step {sid}: unknown selectors key {', '.join(extra)}")
    for key in sorted(SELECTOR_KEYS):
        value = sel[key]
        where = f"step {sid}: selectors.{key}"
        if key in _INT_KEYS:
            if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 197:
                raise PlanError(f"{where} must be an integer from 1 to 197")
            continue
        if key in _LIST_KEYS:
            if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
                raise PlanError(f"{where} must be a non-empty list of non-empty strings")
            continue
        if not isinstance(value, str) or not value.strip():
            raise PlanError(f"{where} must be a non-empty string")
        if key.endswith("_re"):
            _check_regex(where, value)
    template = sel["permalink_template"]
    if "{base}" not in template or "{urn}" not in template:
        raise PlanError(f"step {sid}: selectors.permalink_template must contain {{base}} and {{urn}}")
    limits = step.get("limits", {})
    if not isinstance(limits, dict):
        raise PlanError(f"step {sid}: limits must be an object")
    for name, value in limits.items():
        if name not in LIMITS:
            raise PlanError(f"step {sid}: unknown limit {name}")
        if isinstance(value, bool):
            raise PlanError(f"step {sid}: limits.{name} must be an integer or a template")
        if isinstance(value, int):
            continue
        if isinstance(value, str) and _PLACEHOLDER.search(value):
            continue
        raise PlanError(f"step {sid}: limits.{name} must be an integer or a template such as \"{{input.{name}}}\"")


def _check_regex(where: str, value: str) -> None:
    if _NOT_JS.search(value):
        raise PlanError(f"{where} uses regex syntax a page script cannot run")
    try:
        re.compile(value)
    except re.error as exc:
        raise PlanError(f"{where} is not a valid regex: {exc}") from None


def clamp_limits(limits: dict | None) -> dict[str, int]:
    """Every limit as an int inside its bounds (a missing or unreadable value takes the default)."""
    out: dict[str, int] = {}
    for name, (lo, hi, default) in LIMITS.items():
        value = (limits or {}).get(name, default)
        try:
            n = default if isinstance(value, bool) else int(value)
        except (TypeError, ValueError):
            n = default
        out[name] = max(lo, min(hi, n))
    return out


# ------------------------------------------------------------------ URLs (pure)

@functools.lru_cache(maxsize=256)
def _rx(pattern: str, flags: int = 0) -> re.Pattern:
    return re.compile(pattern, flags)


def _host_key(base: str) -> tuple[str, bool]:
    """(the base host without one leading `www.`, whether hosts are matched by exact origin)."""
    parts = urlsplit(base)
    host = (parts.hostname or "").lower()
    exact = host in ("localhost",) or bool(re.fullmatch(r"[\d.]+", host)) or ":" in host
    return (host[4:] if host.startswith("www.") and not exact else host), exact


def same_site(url: str, base: str) -> bool:
    """`url` is served by the site `base` points at: the same registrable host (any subdomain of the base host
    without its `www.`), or for an IP or localhost base the exact origin."""
    try:
        target, home = urlsplit(url), urlsplit(base)
        host = (target.hostname or "").lower()
    except ValueError:
        return False
    if target.scheme not in ("http", "https"):
        return False
    root, exact = _host_key(base)
    if exact:
        return target.netloc.lower() == home.netloc.lower()
    return bool(root) and (host == root or host.endswith("." + root))


def _site_path(url: str, base: str) -> str | None:
    """The path of `url` with the base's own path prefix removed (a base such as `http://h/prefix`)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    path = parts.path or "/"
    prefix = urlsplit(base).path.rstrip("/")
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        path = path[len(prefix):] or "/"
    return path


def _is_post_path(path: str, sel: dict) -> bool:
    return any(path.startswith(m) for m in sel["post_path_markers"])


def permalink(base: str, urn: str, sel: dict) -> str:
    return sel["permalink_template"].replace("{base}", base.rstrip("/")).replace("{urn}", urn)


def _urn_of_kind(kind: str, number: str, sel: dict) -> str | None:
    for prefix in sel["urn_prefixes"]:
        if prefix.endswith(kind + ":"):
            return f"{prefix}{number}"
    return None


def urn_from_href(href: Any, sel: dict) -> str | None:
    """A post URN named by a post link (the update form or the slug form), else None."""
    if not isinstance(href, str) or not href:
        return None
    href = unquote(href)
    m = _rx(sel["feed_update_href_re"]).search(href)
    if m:
        return m.group(1)
    m = _rx(sel["posts_slug_href_re"]).search(href)
    if m:
        return _urn_of_kind(m.group(1), m.group(2), sel)
    return None


def is_short_link(url: Any, sel: dict) -> bool:
    try:
        parts = urlsplit((url or "").strip()) if isinstance(url, str) else None
    except ValueError:
        return False
    hosts = {h.lower() for h in sel["short_link_hosts"]}
    return bool(parts) and parts.scheme in ("http", "https") and (parts.hostname or "").lower() in hosts \
        and len(parts.path) > 1


def _strip_query(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path, "", ""))


def canonical_post_url(copied: Any, base: str, sel: dict) -> tuple[str | None, str | None]:
    """What the copy-link menu item copied → (urn | None, url | None), pure. Off-site or not a URL → (None, None); a URN
    in the link → (urn, the permalink); a same-site post path → (None, that URL without query or fragment)."""
    if not isinstance(copied, str) or not copied.strip():
        return None, None
    url = copied.strip()
    if url.startswith("/") and not url.startswith("//"):
        url = base.rstrip("/") + url
    if not same_site(url, base):
        return None, None
    urn = urn_from_href(url, sel)
    if urn is not None:
        return urn, permalink(base, urn, sel)
    path = _site_path(url, base)
    if path is not None and _is_post_path(path, sel):
        return None, _strip_query(url)
    return None, None


def link_kind_of(url: Any, base: str, sel: dict) -> str | None:
    """What a post's `url` points at: post | profile | search | other (None for an empty value)."""
    if not isinstance(url, str) or not url.strip():
        return None
    if is_short_link(url, sel):
        return "post"
    url = url.strip()
    if not same_site(url, base):
        return "other"
    path = _site_path(url, base)
    if path is None:
        return "other"
    if _is_post_path(path, sel):
        return "post"
    if path.startswith(tuple(sel["profile_path_prefixes"])):
        return "profile"
    if path.startswith(tuple(sel["search_path_prefixes"])):
        return "search"
    return "other"


# ------------------------------------------------------------------ relative time (pure)

_EDITED_PREFIX = re.compile(r"^\s*edited\s*[•·]\s*", re.IGNORECASE)
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_NOW_WORDS = ("now", "just now")
_SHORT_DAYS = {"s": 0, "m": 0, "min": 0, "mins": 0, "h": 0, "hr": 0, "hrs": 0,
               "d": 1, "w": 7, "wk": 7, "mo": 30, "y": 365, "yr": 365, "yrs": 365}
_LONG_DAYS = {"second": 0, "minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}


def normalize_relative(raw: str | None) -> str | None:
    """'2d • Edited •' → '2d'; 'Edited • 3h' → '3h'; '• 5d •' → '5d'; None when nothing usable is left."""
    if raw is None:
        return None
    text = " ".join(raw.split()).lstrip("•· ")
    text = _EDITED_PREFIX.sub("", text)
    head = re.split(r"[•·]", text, maxsplit=1)[0].strip()
    return head or None


def parse_relative(raw: str | None, today: date, sel: dict) -> date | None:
    head = normalize_relative(raw)
    if head is None:
        return None
    if head.lower() in _NOW_WORDS:
        return today
    if _ISO_RE.match(head):
        try:
            return datetime.fromisoformat(head.replace("Z", "+00:00")).date()
        except ValueError:
            return None
    m = _rx(sel["relative_time_short_re"], re.IGNORECASE).match(head)
    if m and m.group(2).lower() in _SHORT_DAYS:
        return today - timedelta(days=int(m.group(1)) * _SHORT_DAYS[m.group(2).lower()])
    m = _rx(sel["relative_time_long_re"], re.IGNORECASE).search(head)
    if m and m.group(2).lower() in _LONG_DAYS:
        return today - timedelta(days=int(m.group(1)) * _LONG_DAYS[m.group(2).lower()])
    return None


# ------------------------------------------------------------------ parsing (pure)

_TOGGLE_RE = re.compile(r"^(…|\.\.\.)?\s*((see|show)\s+)?(more|less)$", re.IGNORECASE)
_MANY_BLANK_LINES = re.compile(r"\n{3,}")
_INLINE_TOGGLE_RE = re.compile(r"\s*(…|\.\.\.)\s*((see|show)\s+)?more$", re.IGNORECASE)
_COUNT_RE = re.compile(r"^\s*(\d[\d,.]*)\s*([KkMm]?)\s*$")


def clean_text(value: str) -> str:
    """Whitespace normalised keeping the line structure; trailing "see more"/"…more" toggles dropped."""
    value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    lines = [line.rstrip() for line in value.split("\n")]
    while lines and (not lines[-1].strip() or _TOGGLE_RE.match(lines[-1].strip())
                     or lines[-1].strip() in ("…", "...")):
        lines.pop()
    text = _INLINE_TOGGLE_RE.sub("", "\n".join(lines)).strip()
    if _TOGGLE_RE.match(text):
        return ""
    return _MANY_BLANK_LINES.sub("\n\n", text)


def _line(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None


def _profile_url(href: Any, base: str) -> str | None:
    if not isinstance(href, str) or not href.strip():
        return None
    return _strip_query(urljoin(base.rstrip("/") + "/", href.strip()))


def component_key_of(value: Any, sel: dict) -> str | None:
    if not isinstance(value, str):
        return None
    key = value.strip()
    if not key or any(ch.isspace() for ch in key) or len(key) > sel["source_ref_key_max_len"]:
        return None
    return key


def _valid_urn(value: Any, sel: dict) -> str | None:
    if isinstance(value, str) and _rx(sel["urn_re"]).match(value.strip()):
        return value.strip()
    return None


def _is_key_ref(ref: str) -> bool:
    return ref.startswith(KEY_REF_PREFIX)


def ref_of_raw(raw: dict, sel: dict) -> str | None:
    """The ref a card carries before any capture: its URN (own or from its post link), else `ck:<key>`."""
    urn = _valid_urn(raw.get("urn"), sel) or urn_from_href(raw.get("post_href"), sel)
    if urn:
        return urn
    key = component_key_of(raw.get("component_key"), sel)
    return f"{KEY_REF_PREFIX}{key}" if key else None


def source_ref_of(raw: dict, base: str, sel: dict) -> str | None:
    """The post's identity: its URN (own, from its post link, from a copied same-site link), else `ck:<key>`."""
    copied_urn, _ = canonical_post_url(raw.get("copied_url"), base, sel)
    urn = _valid_urn(raw.get("urn"), sel) or urn_from_href(raw.get("post_href"), sel) or copied_urn
    if urn:
        return urn
    key = component_key_of(raw.get("component_key"), sel)
    return f"{KEY_REF_PREFIX}{key}" if key else None


def _has_urn(raw: dict, sel: dict) -> bool:
    return _valid_urn(raw.get("urn"), sel) is not None or urn_from_href(raw.get("post_href"), sel) is not None


def parse_count(value: Any) -> int | None:
    """A count as shown ("1,234", "1.2K", "3M") → int; None when it is not one."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return None
    m = _COUNT_RE.match(value)
    if not m:
        return None
    digits, suffix = m.group(1), m.group(2).lower()
    try:
        number = float(digits.replace(",", "")) if suffix else float(digits.replace(",", "").rstrip("."))
    except ValueError:
        return None
    return int(round(number * {"": 1, "k": 1_000, "m": 1_000_000}[suffix]))


def raw_card_of(raw: dict) -> dict | None:
    """The card's extra raw capture (`raw["card"]` from the page) plus the parser's provenance, bounded."""
    card = raw.get("card") if isinstance(raw.get("card"), dict) else {}
    out: dict[str, Any] = {}
    inner = card.get("inner_text")
    if isinstance(inner, str) and inner:
        out["inner_text"] = inner[:CARD_TEXT_CAP]
    for key in ("reactions", "comments", "reposts"):
        count = parse_count(card.get(key))
        if count is not None:
            out[key] = count
            out[f"{key}_raw"] = str(card.get(key))[:20]
    for key, cap in (("links", 25), ("hashtags", 30)):
        values = card.get(key)
        if isinstance(values, list):
            out[key] = [str(v)[:500] for v in values if isinstance(v, str) and v][:cap]
    if isinstance(card.get("images"), int) and not isinstance(card.get("images"), bool):
        out["images"] = card["images"]
    if isinstance(card.get("has_video"), bool):
        out["has_video"] = card["has_video"]
    html = card.get("outer_html")
    if isinstance(html, str) and html and len(html) <= CARD_HTML_CAP:
        out["outer_html"] = html
    if isinstance(card.get("outer_html_len"), int) and not isinstance(card.get("outer_html_len"), bool):
        out["outer_html_len"] = card["outer_html_len"]
    for key in ("strategy", "card_index", "menu_label", "component_key", "post_href", "author_profile_url",
                "author_headline"):
        value = raw.get(key)
        if isinstance(value, (str, int)) and not isinstance(value, bool) and value != "":
            out[key] = value[:500] if isinstance(value, str) else value
    via = raw.get("via")
    if isinstance(via, dict):
        out["via"] = {str(k)[:40]: str(v)[:80] for k, v in list(via.items())[:30]}
    short = raw.get("short_url")
    if isinstance(short, str) and short:
        out["copied_url"] = _strip_query(short)[:500]
    return out or None


def card_post_urn(raw: dict, base: str, sel: dict) -> str | None:
    """The post's own URN read off what the card capture already holds (its same-site links and its HTML), only
    when the card names exactly one post (one id of the first URN kind, else one of any kind) and is not a
    reshare. None otherwise."""
    text = raw.get("text")
    if isinstance(text, str) and sel["reshare_marker"] in text:
        return None
    card = raw.get("card")
    if not isinstance(card, dict):
        return None
    found: set[str] = set()
    links = card.get("links")
    for href in links if isinstance(links, list) else ():
        if not isinstance(href, str) or not href:
            continue
        absolute = base.rstrip("/") + href if href.startswith("/") and not href.startswith("//") else href
        if same_site(absolute, base):
            urn = urn_from_href(absolute, sel)
            if urn:
                found.add(urn)
    html = card.get("outer_html")
    if isinstance(html, str) and html:
        found.update(m.group(0) for m in _rx(sel["any_urn_re"]).finditer(html))
    first_kind = sel["urn_prefixes"][0]
    preferred = {u for u in found if u.startswith(first_kind)}
    pool = preferred or found
    return next(iter(pool)) if len(pool) == 1 else None


def post_from_raw(raw: dict, base: str, today: date, search_url: str | None, sel: dict) -> dict:
    """One raw card → a Post (P3.2), pure. ParseError when it has no ref or no link; TextMissing when no text."""
    ref = source_ref_of(raw, base, sel)
    if ref is None:
        raise ParseError(f"card has no post URN or component key: {raw.get('urn')!r}")
    text_raw = raw.get("text")
    text = clean_text(text_raw) if isinstance(text_raw, str) else ""
    if not text:
        raise TextMissing(f"card {ref} has no post text")
    profile = _profile_url(raw.get("author_profile_url"), base)
    urn = None if _is_key_ref(ref) else ref
    _, copied_post_url = canonical_post_url(raw.get("copied_url"), base, sel)
    card_urn = card_post_urn(raw, base, sel) if urn is None and copied_post_url is None else None
    if urn is not None:
        url = permalink(base, urn, sel)
    elif copied_post_url is not None:
        url = copied_post_url
    elif card_urn is not None:
        url = permalink(base, card_urn, sel)
    elif profile is not None:
        url = profile
    elif isinstance(search_url, str) and search_url.strip():
        url = search_url.strip()
    else:
        raise ParseError(f"card {ref} has no post, author or search link")
    relative = normalize_relative(_line(raw.get("posted_relative")))
    posted = parse_relative(relative, today, sel)
    return {
        "source_ref": ref[: len(KEY_REF_PREFIX) + sel["source_ref_key_max_len"]],
        "url": url,
        "link_kind": link_kind_of(url, base, sel) or "other",
        "author_name": _line(raw.get("author_name")),
        "author_headline": _line(raw.get("author_headline")),
        "author_profile_url": profile,
        "posted_relative": relative,
        "posted_date": posted.isoformat() if posted else None,
        "text": text,
        "search_url": search_url,
        "truncated": raw.get("truncated") is True,
        "raw_card": raw_card_of(raw),
    }


def field_misses_of(posts: list[dict], sel: dict) -> dict[str, int]:
    """Optional field → posts missing it (non-zero only). Only a person has a headline: an author whose profile is
    not under the first profile prefix (a company or a group) never counts as missing one."""
    person = sel["profile_path_prefixes"][0]

    def never(p: dict, name: str) -> bool:
        return name == "author_headline" and person not in (p.get("author_profile_url") or "")

    misses = {n: sum(1 for p in posts if p.get(n) is None and not never(p, n)) for n in OPTIONAL_POST_FIELDS}
    return {n: c for n, c in misses.items() if c}


def drift_detected(posts_parsed: int, cards_found: int, no_results: bool) -> bool:
    return posts_parsed == 0 and (cards_found > 0 or not no_results)


def _strategy_of(raws: list[dict]) -> str:
    if not raws:
        return "none"
    value = raws[0].get("strategy")
    return value if value in ("sdui", "urn", "listitem") else "urn"


def parse_cards(raws: list[dict], base_url: str, today: date, cap: int, search_url: str, sel: dict) -> dict:
    """All raw cards of one page → {posts, parse_errors, cards_found, field_misses, strategy}: DOM order, deduped by
    `source_ref`, at most `cap`. A card with a ref but no text counts in `field_misses["text"]`."""
    posts: list[dict] = []
    seen: set[str] = set()
    errors = 0
    textless: set[str | None] = set()
    for raw in raws:
        if cap is not None and len(posts) >= cap:
            break
        if not isinstance(raw, dict):
            errors += 1
            continue
        try:
            post = post_from_raw(raw, base_url, today, search_url, sel)
        except TextMissing:
            textless.add(source_ref_of(raw, base_url, sel))
            continue
        except ParseError:
            errors += 1
            continue
        if post["source_ref"] in seen:
            continue
        seen.add(post["source_ref"])
        posts.append(post)
    misses: dict[str, int] = {}
    text_misses = len(textless - seen)
    if text_misses:
        misses["text"] = text_misses
    misses.update(field_misses_of(posts, sel))
    truncated = sum(1 for p in posts if p["truncated"])
    if truncated:
        misses["truncated"] = truncated
    return {"posts": posts, "parse_errors": errors, "cards_found": len(raws), "field_misses": misses,
            "strategy": _strategy_of(raws)}


# ------------------------------------------------------------------ in-page JavaScript
# Card discovery shared by the counter, the extractor and the "see more" finder, so "cards found" means one thing.
# `sel` is built by js_args() from the step's selectors.

CARDS_PRELUDE_JS = r"""
const __scope = () => document.querySelector('main') || document;
const __domOrder = (a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
const __urnCards = (sel, scope) => {
  const found = [];
  for (const el of scope.querySelectorAll(sel.card_attr)) {
    if (!(el.parentElement && el.parentElement.closest(sel.card_attr))) found.push(el);
  }
  for (const a of scope.querySelectorAll(sel.post_links)) {
    if (found.some((c) => c.contains(a))) continue;
    const c = a.closest(sel.containers);
    if (!c || found.includes(c) || found.some((f) => c.contains(f))) continue;
    found.push(c);
  }
  const cards = found.filter((c) => !found.some((o) => o !== c && o.contains(c)));
  cards.sort(__domOrder);
  return cards;
};
const __listCards = (sel, scope) => Array.from(scope.querySelectorAll(sel.listitem_card))
  .filter((li) => !(li.parentElement && li.parentElement.closest(sel.listitem_card))
    && sel.listitem_markers.some((m) => li.querySelector(m)));
const __cards = (sel) => {
  const scope = __scope();
  if (!scope || !scope.querySelectorAll) return { strategy: 'none', cards: [] };
  const sdui = Array.from(scope.querySelectorAll(sel.sdui_post))
    .filter((el) => !(el.parentElement && el.parentElement.closest(sel.sdui_post)));
  if (sdui.length) return { strategy: 'sdui', cards: sdui };
  const urn = __urnCards(sel, scope);
  if (urn.length) return { strategy: 'urn', cards: urn };
  const lst = __listCards(sel, scope);
  if (lst.length) return { strategy: 'listitem', cards: lst };
  return { strategy: 'none', cards: [] };
};
const __cardsFound = (sel) => {
  const r = __cards(sel);
  if (r.strategy !== 'none') return r.cards.length;
  const scope = __scope();
  return scope && scope.querySelectorAll ? scope.querySelectorAll(sel.sdui_listitem).length : 0;
};
const __noResults = (sel) => {
  const scope = __scope();
  if (!scope || !scope.querySelector) return false;
  if (scope.querySelector(sel.legacy_no_results)) return true;
  for (const el of scope.querySelectorAll(sel.no_results_tags)) {
    const t = (el.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase();
    if (t.startsWith(sel.no_results_prefix) || t === sel.no_results_exact) return true;
  }
  return false;
};
"""

SIGNALS_JS = "(sel) => {" + CARDS_PRELUDE_JS + "return {cards: __cardsFound(sel), no_results: __noResults(sel)}; }"
COUNT_CARDS_JS = "(sel) => {" + CARDS_PRELUDE_JS + "return __cardsFound(sel); }"

# One raw dict per discovered card (DOM order); with sel.extras the card's raw capture (`card`) too.
EXTRACT_JS = (
    "(sel) => {"
    + CARDS_PRELUDE_JS
    + r"""
const clean = (s) => (typeof s === 'string' ? s.replace(/\s+/g, ' ').trim() : '');
const lines = (el) => (el ? (el.innerText || el.textContent || '') : '').split('\n').map(clean).filter(Boolean);
const own = (el) => clean(Array.from(el.childNodes).filter((n) => n.nodeType === 3).map((n) => n.textContent).join(' '));
const prefixes = sel.urn_prefixes;
const validUrn = (v) => (typeof v === 'string' && prefixes.some((p) => v.trim().startsWith(p)) ? v.trim() : null);
const urnOfKind = (kind, num) => { const p = prefixes.find((x) => x.endsWith(kind + ':')); return p ? p + num : null; };
const relShort = new RegExp(sel.rel_short, 'i');
const relLong = new RegExp(sel.rel_long, 'i');
const isRel = (t) => {
  if (!t) return false;
  const head = t.replace(/^[\s•·]+/, '').replace(/^\s*edited\s*[•·]\s*/i, '').split(/[•·]/)[0].trim();
  return /^(just )?now$/i.test(head) || relShort.test(head) || relLong.test(head);
};
const skipRe = new RegExp(sel.headline_skip_re, 'i');
const feedRe = new RegExp(sel.feed_re);
const postsRe = new RegExp(sel.posts_re);
const anyUrnRe = new RegExp(sel.any_urn_re);
const keyRe = new RegExp(sel.listitem_key_re);
const decode = (h) => { try { return decodeURIComponent(h); } catch (e) { return h; } };
const isSkip = (l) => skipRe.test(l) || isRel(l) || /^[•·|\-\s]+$/.test(l) || (/^view /i.test(l) && /profile$/i.test(l));
const degreeTail = /\s*[•·]\s*(?:1st|2nd|3rd\+?|\d+(?:st|nd|rd|th)\+?)\s*$/i;
const isHidden = (el) => {
  for (let x = el; x && x.nodeType === 1; x = x.parentElement) {
    if (x.hidden || getComputedStyle(x).display === 'none') return true;
  }
  return false;
};
const shown = (el) => (!el || isHidden(el) ? '' : (el.innerText !== undefined ? el.innerText : (el.textContent || '')));
const truncatedOf = (textEl, rawText) => {
  if (!textEl) return false;
  const expand = textEl.querySelector(sel.sdui_expand) || (textEl.parentElement ? textEl.parentElement.querySelector(sel.sdui_expand) : null);
  if (expand && !isHidden(expand) && expand.getAttribute('aria-expanded') !== 'true') return true;
  return /(…|\.\.\.)\s*((see|show)\s+)?(more)?$/i.test((rawText || '').replace(/\s+$/, ''));
};
// Contact links whose address is not in the visible text (mailto:/tel:, an external link with a cut label) are
// appended so a published e-mail or phone is not lost. The site's own links are not contact data.
const contactTail = (el, text) => {
  if (!el) return '';
  const norm = (v) => v.toLowerCase().replace(/[\s()-]+/g, '');
  const hay = norm(text || '');
  const extra = [];
  for (const a of el.querySelectorAll('a[href^="mailto:" i], a[href^="tel:" i]')) {
    const h = decode(a.getAttribute('href') || '').replace(/^(mailto:|tel:)/i, '').split('?')[0].trim();
    if (h && !hay.includes(norm(h)) && !extra.includes(h)) extra.push(h);
  }
  for (const a of el.querySelectorAll('a[href]')) {
    const raw = (a.getAttribute('href') || '').trim();
    if (!/^https?:\/\//i.test(raw)) continue;
    let host = '', origin = '';
    try { const u = new URL(raw); host = u.hostname.toLowerCase(); origin = u.host.toLowerCase(); } catch (e) { continue; }
    if (sel.site_exact ? origin === sel.site_host : (host === sel.site_host || host.endsWith('.' + sel.site_host))) continue;
    const bare = norm(raw.replace(/^https?:\/\//i, '').replace(/\/$/, ''));
    if (hay.includes(bare) || extra.includes(raw)) continue;
    extra.push(raw);
  }
  return extra.length ? '\n' + extra.join('\n') : '';
};
const validKey = (v) => {
  const t = typeof v === 'string' ? v.trim() : '';
  return t && !/\s/.test(t) && t.length <= sel.key_max_len ? t : null;
};
const cutToggle = (textEl, text) => {
  const expand = textEl.querySelector(sel.sdui_expand) || (textEl.parentElement ? textEl.parentElement.querySelector(sel.sdui_expand) : null);
  if (expand) {
    const raw = (expand.innerText || expand.textContent || '').trim();
    for (const tail of [raw, clean(raw)]) {
      if (tail && text.endsWith(tail)) { return text.slice(0, -tail.length).replace(/\s+$/, ''); }
    }
  }
  return text;
};

// ---------------------------------------------------------------- URN layout
const urnRaw = (card, idx) => {
  const nested = Array.from(card.querySelectorAll(sel.card_attr));
  const outside = (el) => !nested.some((n) => n.contains(el));
  const all = (css) => Array.from(card.querySelectorAll(css)).filter(outside);
  const first = (css) => all(css)[0] || null;
  const via = { strategy: 'urn' };
  let urn = null;
  for (const attr of sel.urn_attributes) { urn = urn || validUrn(card.getAttribute(attr)); }
  if (urn) via.urn = 'attr';
  if (!urn) {
    const d = card.querySelector(sel.card_attr);
    if (d) { for (const attr of sel.urn_attributes) { urn = urn || validUrn(d.getAttribute(attr)); } }
    if (urn) via.urn = 'descendant_attr';
  }
  let postHref = null;
  const hrefs = all('a[href]').map((a) => decode(a.getAttribute('href') || ''));
  for (const h of hrefs) { const m = h.match(feedRe); if (m) { postHref = postHref || h; if (!urn) { urn = m[1]; via.urn = 'update_href'; } break; } }
  if (!urn) {
    for (const h of hrefs) { const m = h.match(postsRe); if (m) { const u = urnOfKind(m[1], m[2]); if (u) { postHref = postHref || h; urn = u; via.urn = 'slug_href'; break; } } }
  }
  const anchor = first(sel.author_anchor);
  let name = null;
  if (anchor) {
    for (const css of sel.name_in_anchor) {
      const el = anchor.querySelector(css);
      const t = el ? clean(el.innerText || el.textContent) : '';
      if (t) { name = t; via.author_name = css; break; }
    }
    if (!name) {
      let label = anchor.getAttribute('aria-label') || '';
      for (const s of sel.aria_strip) label = label.split(s).join(' ');
      label = clean(label);
      if (label) { name = label; via.author_name = 'aria-label'; }
    }
    if (!name) { const l = lines(anchor)[0]; if (l) { name = l; via.author_name = 'first_line'; } }
  }
  if (!name) { const el = first(sel.legacy_name); const t = el ? clean(el.innerText || el.textContent) : ''; if (t) { name = t; via.author_name = 'legacy'; } }
  let profile = null;
  if (anchor && anchor.getAttribute('href')) { profile = anchor.getAttribute('href'); via.author_profile_url = 'author_anchor'; }
  if (!profile) { const el = first(sel.legacy_link); if (el && el.getAttribute('href')) { profile = el.getAttribute('href'); via.author_profile_url = 'legacy'; } }
  let textEl = null, textLen = -1;
  for (const css of sel.text_selectors) {
    for (const el of all(css)) {
      if (anchor && (anchor.contains(el) || el.contains(anchor))) continue;
      if (nested.some((n) => el.contains(n))) continue;
      const len = clean(el.innerText || el.textContent).length;
      if (len > textLen) { textEl = el; textLen = len; via.text = css; }
    }
  }
  const text = textEl && textLen > 0 ? (textEl.innerText || textEl.textContent || '') : null;
  if (!text) delete via.text;
  const truncated = !!text && truncatedOf(textEl, text);
  const skip = (l) => (name && l.includes(name)) || isSkip(l);
  let headline = null;
  if (anchor) {
    headline = lines(anchor).find((l) => !skip(l)) || null;
    if (headline) via.author_headline = 'author_anchor';
    const parent = anchor.parentElement;
    if (!headline && parent && parent !== card && !(textEl && parent.contains(textEl))) {
      headline = lines(parent).find((l) => !skip(l)) || null;
      if (headline) via.author_headline = 'author_parent';
    }
  }
  if (!headline) { const el = first(sel.legacy_headline); const t = el ? clean(el.innerText || el.textContent) : ''; if (t) { headline = t; via.author_headline = 'legacy'; } }
  let posted = null;
  const timeEl = first('time');
  if (timeEl) { posted = clean(timeEl.innerText || timeEl.textContent) || clean(timeEl.getAttribute('datetime')) || null; if (posted) via.posted_relative = 'time'; }
  if (!posted) {
    for (const el of all('*')) {
      if (textEl && (el === textEl || textEl.contains(el) || (textEl.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING))) break;
      const t = own(el);
      if (t && t !== name && isRel(t)) { posted = t; via.posted_relative = 'own_text'; break; }
      const label = clean(el.getAttribute('aria-label'));
      if (label && label !== name && isRel(label)) { posted = label; via.posted_relative = 'aria-label'; break; }
    }
  }
  if (!posted) { const el = first(sel.legacy_time); const t = el ? clean(el.innerText || el.textContent) : ''; if (t) { posted = t; via.posted_relative = 'legacy'; } }
  return { strategy: 'urn', urn, component_key: null, post_href: postHref, author_name: name, author_profile_url: profile,
           author_headline: headline, posted_relative: posted, text, has_control_menu: false,
           card_index: idx, menu_label: null, truncated, via };
};

// ---------------------------------------------------------------- outermost-post layout ("sdui")
const textCss = sel.sdui_text.join(', ');
const exclCss = sel.sdui_text_exclude.join(', ');
const sduiRaw = (card, idx) => {
  const via = { strategy: 'sdui' };
  const nestedPosts = Array.from(card.querySelectorAll(sel.sdui_post));
  const inNested = (el) => nestedPosts.some((n) => n.contains(el));
  const within = (el, css) => { const x = el.closest(css); return !!x && card.contains(x) && x !== card; };
  const usable = (el) => !inNested(el) && !within(el, exclCss);
  const li = card.closest(sel.sdui_listitem);
  const liMatch = li ? (li.getAttribute(sel.key_attr) || '').trim().match(keyRe) : null;
  const liKey = liMatch ? validKey(liMatch[1]) : null;
  const keyed = [card, ...card.querySelectorAll('[' + sel.key_attr + ']')].filter((el) => el.hasAttribute(sel.key_attr) && !inNested(el));
  const inner = keyed.map((el) => (el.getAttribute(sel.key_attr) || '').trim()).filter((v) => v && !keyRe.test(v));
  let key = null;
  if (liKey) { key = liKey; via.component_key = inner.includes(liKey) ? 'inner' : 'listitem'; }
  else if (inner.length && validKey(inner[0])) { key = validKey(inner[0]); via.component_key = 'inner'; }
  let urn = null, postHref = null;
  const hrefs = Array.from(card.querySelectorAll('a[href]')).filter((a) => !inNested(a)).map((a) => decode(a.getAttribute('href') || ''));
  for (const h of hrefs) { const m = h.match(feedRe); if (m) { postHref = h; urn = m[1]; via.urn = 'update_href'; break; } }
  if (!urn) { for (const h of hrefs) { const m = h.match(postsRe); if (m) { const u = urnOfKind(m[1], m[2]); if (u) { postHref = h; urn = u; via.urn = 'slug_href'; break; } } } }
  const elements = [card, ...card.querySelectorAll('*')].filter((el) => !inNested(el));
  if (!urn) {
    for (const el of elements) {
      for (const attr of sel.urn_attributes) { urn = urn || validUrn(el.getAttribute(attr)); }
      if (urn) { via.urn = 'attr'; break; }
    }
  }
  if (!urn) {
    outer: for (const el of elements) {
      for (const at of Array.from(el.attributes)) {
        const m = decode(at.value || '').match(anyUrnRe);
        if (m) { urn = m[0]; via.urn = 'any_attr'; break outer; }
      }
    }
  }
  const actors = Array.from(card.querySelectorAll(sel.sdui_actor)).filter((a) => usable(a) && !within(a, textCss));
  const collapse = (ls) => ls.filter((l, i) => i === 0 || ls[i - 1] !== l);
  const okBlock = (el) => el && el !== card && card.contains(el) && !el.matches(textCss) && !el.querySelector(textCss)
    && !el.querySelector(exclCss) && !el.querySelector(sel.sdui_control_menu) && !el.querySelector(sel.sdui_post)
    && !el.querySelector('h1, h2, h3');
  let block = null;
  if (actors.length >= 2) {
    let c = actors[0];
    while (c && !actors.every((a) => c.contains(a))) c = c.parentElement;
    if (okBlock(c)) block = c;
    if (!block) {
      for (const a0 of actors) {
        let d = a0;
        while (d.parentElement && okBlock(d.parentElement)) d = d.parentElement;
        if (d !== a0 && lines(d).some(isRel)) { block = d; break; }
      }
    }
  } else if (actors.length === 1) {
    let c = actors[0];
    while (c.parentElement && okBlock(c.parentElement)) c = c.parentElement;
    if (c !== actors[0]) block = c;
  }
  const actorLines = collapse(actors.flatMap((a) => lines(a)));
  const ls = block ? collapse(lines(block)) : actorLines;
  via.actor_lines = block ? 'actor_block' : 'actors';
  let anchor = null;
  for (const a of actors) {
    anchor = a.matches(sel.author_anchor) ? a : a.querySelector(sel.author_anchor);
    if (anchor) break;
  }
  const profile = anchor ? (anchor.getAttribute('href') || null) : null;
  if (profile) via.author_profile_url = 'actor_anchor';
  let name = null;
  const nameAt = ls.findIndex((l) => !isSkip(l) && clean(l.replace(degreeTail, '')));
  if (nameAt >= 0) { name = clean(ls[nameAt].replace(degreeTail, '')); via.author_name = 'actor_line'; }
  if (!name) {
    for (const a of actors) {
      const holder = a.matches('[aria-label]') ? a : (a.querySelector(sel.author_anchor + ', [aria-label]'));
      let label = holder ? (holder.getAttribute('aria-label') || '') : '';
      for (const s of sel.aria_strip) label = label.split(s).join(' ');
      label = clean(label);
      if (label && !isRel(label)) { name = label; via.author_name = 'aria-label'; break; }
    }
  }
  let headline = null;
  if (name) {
    headline = ls.slice(nameAt + 1).find((l) => !isSkip(l) && !l.includes(name)) || null;
    if (headline) via.author_headline = via.actor_lines;
  }
  let posted = ls.find((l) => isRel(l)) || null;
  if (posted) via.posted_relative = via.actor_lines;
  if (!posted) {
    const scopeEls = block ? [block, ...block.querySelectorAll('[aria-label]')] : actors.flatMap((a) => [a, ...a.querySelectorAll('[aria-label]')]);
    for (const el of scopeEls) {
      const label = clean(el.getAttribute('aria-label'));
      if (label && isRel(label)) { posted = label; via.posted_relative = 'aria-label'; break; }
    }
  }
  if (!posted) {
    const timeEl = Array.from(card.querySelectorAll('time')).find(usable);
    if (timeEl) { posted = clean(timeEl.innerText || timeEl.textContent) || clean(timeEl.getAttribute('datetime')) || null; if (posted) via.posted_relative = 'time'; }
  }
  let textEl = null;
  for (const css of sel.sdui_text) {
    textEl = Array.from(card.querySelectorAll(css)).find((el) => usable(el) && clean(shown(el))) || null;
    if (textEl) { via.text = css; break; }
  }
  if (!textEl) {
    let best = -1;
    for (const css of sel.text_selectors) {
      for (const el of card.querySelectorAll(css)) {
        if (!usable(el) || within(el, sel.sdui_control_menu) || within(el, sel.sdui_actor)) continue;
        if ((block && (block.contains(el) || el.contains(block))) || actors.some((a) => el.contains(a))) continue;
        const len = clean(shown(el)).length;
        if (len > best && len > 0) { textEl = el; best = len; via.text = 'fallback:' + css; }
      }
    }
  }
  let text = null, truncated = false;
  if (textEl) {
    text = shown(textEl);
    truncated = truncatedOf(textEl, text);
    text = cutToggle(textEl, text.replace(/\s+$/, ''));
    text = text.replace(/\s*(…|\.\.\.)$/, '');
    if (!clean(text)) { text = null; truncated = false; delete via.text; }
    else text += contactTail(textEl, text);
  }
  if (nestedPosts.length) {
    for (const n of nestedPosts) {
      const el = Array.from(n.querySelectorAll(textCss)).find((e) => clean(shown(e)) && !e.closest(exclCss));
      if (!el) continue;
      const rawNested = shown(el);
      const t = rawNested.replace(/\s+$/, '').replace(/\s*(…|\.\.\.)\s*((see|show)\s+)?more$/i, '').replace(/\s*(…|\.\.\.)$/, '');
      if (!clean(t)) continue;
      const nestedTruncated = truncatedOf(el, rawNested);
      if (!text) { text = t + contactTail(el, t); via.text = 'reshared_original'; truncated = nestedTruncated; }
      else { text += '\n\n' + sel.reshare_marker + ' ' + t + contactTail(el, t); via.reshared = 'appended'; truncated = truncated || nestedTruncated; }
      break;
    }
  }
  const menuButton = card.querySelector(sel.sdui_control_menu + ' button, ' + sel.listitem_menu);
  return { strategy: 'sdui', urn, component_key: key, post_href: postHref, author_name: name, author_profile_url: profile,
           author_headline: headline, posted_relative: posted, text, has_control_menu: !!card.querySelector(sel.sdui_control_menu),
           truncated, card_index: idx, menu_label: menuButton ? (clean(menuButton.getAttribute('aria-label')) || null) : null,
           via };
};

// ---------------------------------------------------------------- role=listitem layout
const listRaw = (card, idx) => {
  const via = { strategy: 'listitem' };
  const menu = card.querySelector(sel.listitem_menu);
  const label = menu ? clean(menu.getAttribute('aria-label')) : '';
  const lm = label.match(new RegExp(sel.listitem_menu_re, 'i'));
  let name = lm ? clean(lm[1]) : null;
  if (name) via.author_name = 'control_menu_label';
  const anchor = Array.from(card.querySelectorAll(sel.author_anchor))[0] || null;
  const profile = anchor ? (anchor.getAttribute('href') || null) : null;
  if (profile) via.author_profile_url = 'first_profile_link';
  if (!name && anchor) {
    const holder = anchor.matches('[aria-label]') ? anchor : anchor.querySelector('[aria-label]');
    let l = holder ? (holder.getAttribute('aria-label') || '') : '';
    for (const s of sel.aria_strip) l = l.split(s).join(' ');
    l = clean(l.replace(degreeTail, ''));
    if (l) { name = l; via.author_name = 'anchor_label'; }
  }
  let textEl = null, best = 0;
  for (const css of sel.listitem_text) {
    for (const el of card.querySelectorAll(css)) {
      if (exclCss && el.closest(exclCss)) continue;
      const len = clean(shown(el)).length;
      if (len > best) { textEl = el; best = len; via.text = css; }
    }
  }
  let text = null, truncated = false;
  if (textEl) {
    text = shown(textEl).replace(/\s+$/, '');
    truncated = truncatedOf(textEl, text);
    text = cutToggle(textEl, text);
    text = text.replace(/\s*(…|\.\.\.)$/, '');
    if (!clean(text)) { text = null; truncated = false; delete via.text; }
    else text += contactTail(textEl, text);
  }
  const head = [];
  const walker = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const el = n.parentElement;
    if (!el) continue;
    if (textEl && (textEl.contains(el) || (textEl.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING))) break;
    if (el.closest('button, h1, h2, h3, h4, script, style') || isHidden(el)) continue;
    const t = clean(n.textContent);
    if (t && t !== '\u200b') head.push(t);
  }
  const skipLine = (l) => isSkip(l) || (name && l === name);
  if (!name) {
    const firstLine = head.find((l) => !skipLine(l));
    if (firstLine) { name = clean(firstLine.replace(degreeTail, '')); via.author_name = 'first_line'; }
  }
  const posted = head.find((l) => isRel(l)) || null;
  if (posted) via.posted_relative = 'head_lines';
  const nameAt = name ? head.findIndex((l) => l === name || clean(l.replace(degreeTail, '')) === name) : -1;
  let headline = null;
  for (const l of head.slice(nameAt + 1)) {
    if (/^with$/i.test(l)) break;
    if (!skipLine(l) && !(name && l.includes(name))) { headline = l; break; }
  }
  if (headline) via.author_headline = 'head_lines';
  const rawKey = (card.getAttribute(sel.key_attr) || '').trim().replace(new RegExp(sel.listitem_key_prefix_re), '');
  const key = validKey(rawKey) || (() => {
    const inner = Array.from(card.querySelectorAll('[' + sel.key_attr + ']')).map((e) => (e.getAttribute(sel.key_attr) || '').trim());
    return validKey(inner[0]);
  })();
  if (key) via.component_key = 'listitem';
  return { strategy: 'listitem', urn: null, component_key: key, post_href: null, author_name: name,
           author_profile_url: profile, author_headline: headline, posted_relative: posted, text,
           has_control_menu: !!menu, card_index: idx, menu_label: label || null, truncated, via };
};

const found = __cards(sel);
let cardEls = found.cards;
let raws = found.cards.map((card, i) => (found.strategy === 'sdui' ? sduiRaw(card, i) : found.strategy === 'listitem' ? listRaw(card, i) : urnRaw(card, i)));
if (found.strategy !== 'listitem' && !raws.some((r) => r && r.text)) {
  const altCards = __listCards(sel, __scope());
  const alt = altCards.map((c, i) => listRaw(c, i));
  if (alt.some((r) => r.text)) { raws = alt; cardEls = altCards; }
}
if (sel.extras) {
  const cardExtras = (card) => {
    const full = card.innerText || card.textContent || '';
    const labels = [full].concat(Array.from(card.querySelectorAll('[aria-label]')).map((e) => e.getAttribute('aria-label') || ''));
    const count = (re) => { for (const l of labels) { const m = l.replace(/\s+/g, ' ').match(re); if (m) return m[1]; } return null; };
    const num = '(\\d[\\d,.]*\\s?[KkMm]?)';
    const hrefs = Array.from(card.querySelectorAll('a[href]')).map((a) => decode(a.getAttribute('href') || '')).filter(Boolean);
    const html = card.outerHTML || '';
    return {
      inner_text: full.slice(0, 20000),
      reactions: count(new RegExp(num + '\\s+(?:reactions?|likes?)', 'i')),
      comments: count(new RegExp(num + '\\s+comments?', 'i')),
      reposts: count(new RegExp(num + '\\s+(?:reposts?|shares?)', 'i')),
      links: Array.from(new Set(hrefs)).slice(0, 25).map((h) => h.slice(0, 500)),
      hashtags: Array.from(new Set((full.match(/#[\p{L}\p{N}_]+/gu) || []))).slice(0, 30),
      images: card.querySelectorAll('img').length,
      has_video: !!card.querySelector('video'),
      outer_html: html.length <= 20000 ? html : null,
      outer_html_len: html.length,
    };
  };
  raws.forEach((r, i) => { if (r && cardEls[i]) { try { r.card = cardExtras(cardEls[i]); } catch (e) { r.card = null; } } });
}
return raws;
}"""
)

# The "see more" toggle of each of the first `n` cards (an array of elements): never a link with an href, never an
# element whose aria-label matches the exclusion pattern.
SEE_MORE_JS = (
    "(sel) => {"
    + CARDS_PRELUDE_JS
    + r"""
const textRe = new RegExp(sel.see_more_text_re, 'i');
const excludeRe = new RegExp(sel.see_more_exclude_re, 'i');
const ok = (el) => !(el.tagName === 'A' && el.hasAttribute('href')) && !excludeRe.test(el.getAttribute('aria-label') || '');
const out = [];
for (const card of __cards(sel).cards.slice(0, sel.n)) {
  const nested = Array.from(card.querySelectorAll(sel.card_attr));
  const outside = (el) => !nested.some((n) => n.contains(el));
  const all = (css) => Array.from(card.querySelectorAll(css)).filter(outside).filter(ok);
  let button = null;
  for (const css of sel.see_more_aria) { button = button || all(css)[0] || null; }
  if (!button) {
    button = all(sel.see_more_candidates).find((el) => textRe.test((el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim())) || null;
  }
  if (!button) button = all(sel.legacy_see_more)[0] || null;
  if (button) out.push(button);
}
return out;
}"""
)

# The centre of the visible part of the scroll column (null when absent or off screen).
SCROLL_TARGET_JS = r"""(css) => {
  const el = document.querySelector(css);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const top = Math.max(r.top, 0), bottom = Math.min(r.bottom, window.innerHeight);
  const left = Math.max(r.left, 0), right = Math.min(r.right, window.innerWidth);
  if (bottom - top < 2 || right - left < 2) return null;
  return { x: (left + right) / 2, y: (top + bottom) / 2 };
}"""

# Idempotent. Installs an in-page recorder for every way a page script can write the clipboard, and keeps what
# it took out so RESTORE_CLIPBOARD_JS can put it back:
#   - `navigator.clipboard` becomes a recorder object;
#   - `Clipboard.prototype.writeText/write/readText/read` are replaced too, so a clipboard object the page cached
#     before the hook is caught: writeText(t) records String(t), write(items) records each item's "text/plain",
#     both resolve; reads resolve empty;
#   - `document.execCommand("copy"|"cut")` records what a `copy` handler set through `clipboardData.setData` (a
#     recorder event is dispatched, never a real one), else the current selection (an input's selected value
#     included), and returns true; other commands go to the original;
#   - a capturing `copy`/`cut` listener on window (for a copy the browser itself started, e.g. a cached
#     execCommand) records `setData` / `items.add` text on that event's own clipboardData without storing it,
#     falls back to the selection text, and cancels the event, so the browser writes nothing.
# The originals are kept only to be restored: none is ever called for a copy, a cut or a read.
CLIPBOARD_HOOK_JS = r"""() => {
  if (!Array.isArray(window.__scraper0_copied)) window.__scraper0_copied = [];
  if (window.__scraper0_clipboard_hooked) return true;
  const rec = (t) => { window.__scraper0_copied.push(String(t)); };
  const TEXT = new Set(["text/plain", "text", "text/uri-list"]);
  const isText = (type) => TEXT.has(String(type).toLowerCase());
  const undo = [];
  const swap = (obj, name, value) => {
    const d = Object.getOwnPropertyDescriptor(obj, name);
    Object.defineProperty(obj, name, { configurable: true, writable: true, enumerable: d ? !!d.enumerable : false, value });
    undo.push(() => { if (d) Object.defineProperty(obj, name, d); else delete obj[name]; });
  };
  const fromItems = (items) => {
    let list = [];
    try { list = Array.from(items || []); } catch (e) { list = []; }
    return Promise.all(list.map((it) => {
      try {
        if (!it || !Array.from(it.types || []).includes("text/plain")) return null;
        return Promise.resolve(it.getType("text/plain"))
          .then((b) => (typeof b === "string" ? b : b.text())).then(rec, () => null);
      } catch (e) { return null; }
    })).then(() => undefined);
  };
  const writeText = function (t) { rec(t); return Promise.resolve(); };
  const write = function (items) { return fromItems(items); };
  const readText = function () { return Promise.resolve(""); };
  const read = function () { return Promise.resolve([]); };
  const selectionText = () => {
    const a = document.activeElement;
    if (a && (a.tagName === "INPUT" || a.tagName === "TEXTAREA")) {
      try {
        const s = a.selectionStart, e = a.selectionEnd;
        if (typeof s === "number" && typeof e === "number" && e > s) return String(a.value).slice(s, e);
      } catch (err) { /* an input type without a selection */ }
    }
    try { const sel = window.getSelection(); return sel ? sel.toString() : ""; } catch (err) { return ""; }
  };
  const OURS = Symbol("scraper0-copy");
  const fakeData = (store) => ({
    setData: (type, v) => { store.push([String(type).toLowerCase(), String(v)]); },
    getData: (type) => { const t = String(type).toLowerCase(); const hit = store.filter((x) => x[0] === t).pop(); return hit ? hit[1] : ""; },
    clearData: () => { store.length = 0; },
    items: { add: (v, type) => { if (typeof v === "string") store.push([String(type || "").toLowerCase(), v]); return null; }, length: 0 },
    types: [], files: [], dropEffect: "none", effectAllowed: "all",
  });
  const origExec = document.execCommand;
  const exec = function (cmd, ...rest) {
    const c = String(cmd).toLowerCase();
    if (c !== "copy" && c !== "cut") return origExec.apply(this, [cmd, ...rest]);
    const text = selectionText();
    const store = [];
    const ev = new Event(c, { bubbles: true, cancelable: true, composed: true });
    Object.defineProperty(ev, "clipboardData", { value: fakeData(store) });
    ev[OURS] = true;
    const target = document.activeElement || document.body || document;
    try { target.dispatchEvent(ev); } catch (e) { /* a page handler threw */ }
    const set = store.filter((x) => isText(x[0]));
    if (set.length) set.forEach((x) => rec(x[1])); else if (text) rec(text);
    return true;
  };
  const onCopy = (e) => {
    if (e[OURS]) return;
    const text = selectionText();
    let got = false;
    const cd = e.clipboardData;
    if (cd) {
      const setData = (type, v) => { if (isText(type)) { got = true; rec(v); } };
      const items = { add: (v, type) => { if (typeof v === "string" && isText(type || "")) { got = true; rec(v); } return null; }, length: 0 };
      try { Object.defineProperty(cd, "setData", { configurable: true, value: setData }); } catch (err) { /* sealed */ }
      try { Object.defineProperty(cd, "items", { configurable: true, value: items }); } catch (err) { /* sealed */ }
    }
    e.preventDefault();
    queueMicrotask(() => { if (!got && text) rec(text); });
  };
  try {
    swap(navigator, "clipboard", { writeText, write, readText, read });
    if (window.Clipboard && window.Clipboard.prototype) {
      const proto = window.Clipboard.prototype;
      swap(proto, "writeText", writeText);
      swap(proto, "write", write);
      swap(proto, "readText", readText);
      swap(proto, "read", read);
    }
    swap(Document.prototype, "execCommand", exec);
    if (Object.prototype.hasOwnProperty.call(document, "execCommand")) swap(document, "execCommand", exec);
    window.addEventListener("copy", onCopy, true);
    window.addEventListener("cut", onCopy, true);
    undo.push(() => { window.removeEventListener("copy", onCopy, true); window.removeEventListener("cut", onCopy, true); });
  } catch (err) {
    while (undo.length) { try { undo.pop()(); } catch (e) { /* keep undoing */ } }
    throw err;
  }
  window.__scraper0_clipboard_restore = () => {
    while (undo.length) { try { undo.pop()(); } catch (e) { /* keep undoing */ } }
    delete window.__scraper0_clipboard_hooked;
    delete window.__scraper0_clipboard_restore;
    delete window.__scraper0_copied;
    return true;
  };
  window.__scraper0_clipboard_hooked = true;
  return true;
}"""

# Puts back everything CLIPBOARD_HOOK_JS replaced (true), or false when no hook is installed on this page.
RESTORE_CLIPBOARD_JS = r"""() => {
  const f = window.__scraper0_clipboard_restore;
  return typeof f === "function" ? f() : false;
}"""

TAKE_COPIED_JS = r"""() => {
  const out = Array.isArray(window.__scraper0_copied) ? window.__scraper0_copied.slice() : [];
  window.__scraper0_copied = [];
  return out;
}"""

# A post's control-menu trigger: by component key (exact attribute value), else by position only when the
# trigger's label (and, on the outermost-post layout, the post's leading text) match what was extracted.
FIND_TRIGGER_JS = r"""(a) => {
  if (a.tier === "listitem") {
    const stripRe = new RegExp(a.key_prefix_re);
    const outermost = (els) => els.filter((p) => !(p.parentElement && p.parentElement.closest(a.listitem_card)));
    const label = (card) => { const b = card.querySelector(a.listitem_menu); return b ? (b.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim() : null; };
    let card = null;
    if (a.key) {
      for (const el of document.querySelectorAll("[" + a.key_attr + "]")) {
        const v = (el.getAttribute(a.key_attr) || "").trim();
        if (v !== a.key && v.replace(stripRe, "") !== a.key) continue;
        card = el.closest(a.listitem_card);
        if (card && card.querySelector(a.listitem_menu)) break;
        card = null;
      }
    }
    if (!card && a.index >= 0) {
      const cards = outermost(Array.from(document.querySelectorAll(a.listitem_card)))
        .filter((li) => a.listitem_markers.some((m) => li.querySelector(m)));
      const cand = cards[a.index] || null;
      if (cand && a.menu_label && label(cand) === a.menu_label) card = cand;
    }
    return card ? card.querySelector(a.listitem_menu) : null;
  }
  const outermost = (els) => els.filter((p) => !(p.parentElement && p.parentElement.closest(a.post_sel)));
  const labelRe = new RegExp(a.trigger_label_re, "i");
  const norm = (t) => (t || "").replace(/\s+/g, " ").trim().toLowerCase();
  const labelOf = (b) => (b.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim();
  const triggerOf = (post) => {
    const menu = post.querySelector(a.menu_sel);
    if (!menu) return null;
    const cands = menu.matches(a.trigger_sel) ? [menu] : Array.from(menu.querySelectorAll(a.trigger_sel));
    return cands.find((b) => labelRe.test(labelOf(b))) || null;
  };
  let post = null;
  if (a.key) {
    for (const el of document.querySelectorAll("[" + a.key_attr + "]")) {
      if (el.getAttribute(a.key_attr) !== a.key) continue;
      post = el.matches(a.post_sel) ? el : (el.querySelector(a.post_sel) || el.closest(a.post_sel));
      if (post) break;
    }
  }
  if (post) return triggerOf(post);
  if (a.index < 0 || !a.menu_label) return null;
  const cand = outermost(Array.from(document.querySelectorAll(a.post_sel)))[a.index] || null;
  if (!cand) return null;
  const trig = triggerOf(cand);
  if (!trig || labelOf(trig) !== a.menu_label) return null;
  if (a.text_head && !norm(cand.innerText).includes(a.text_head)) return null;
  return trig;
}"""

# The innermost visible element whose trimmed text equals the copy-link label: inside the post's control menu, else
# a visible document-level menu (a portal), else anywhere visible. null until it appears.
FIND_COPY_ITEM_JS = r"""([trigger, a]) => {
  const visible = (e) => {
    if (!e || !e.isConnected) return false;
    const r = e.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) return false;
    const cs = getComputedStyle(e);
    return cs.visibility !== "hidden" && cs.display !== "none";
  };
  const label = (e) => (e.innerText || "").trim().toLowerCase();
  const pick = (scopes) => {
    const hits = [];
    for (const scope of scopes) {
      for (const e of scope.querySelectorAll("*")) if (label(e) === a.text && visible(e)) hits.push(e);
    }
    const innermost = hits.filter((e) => !hits.some((o) => o !== e && e.contains(o)));
    return innermost[0] || null;
  };
  const post = trigger && trigger.isConnected ? (trigger.closest(a.post_sel) || trigger.closest(a.listitem_card)) : null;
  const menus = post ? Array.from(post.querySelectorAll(a.menu_sel)) : [];
  return pick(menus) || pick(Array.from(document.querySelectorAll(a.doc_menu_sel)).filter(visible))
    || pick([document.body]) || null;
}"""


def js_args(sel: dict, base_url: str) -> dict:
    """The step's selectors in the shape the page scripts read."""
    root, exact = _host_key(base_url)
    card_attr = ", ".join(f'[{attr}^="{prefix}"]' for attr in sel["urn_attributes"] for prefix in sel["urn_prefixes"])
    return {
        "sdui_post": sel["sdui_post"], "sdui_listitem": sel["sdui_listitem"], "listitem_card": sel["listitem_card"],
        "listitem_markers": list(sel["listitem_post_markers"]), "card_attr": card_attr,
        "post_links": ", ".join(sel["post_links"]), "containers": sel["card_containers"],
        "legacy_no_results": sel["legacy_no_results"], "no_results_tags": sel["no_results_text_tags"],
        "no_results_prefix": sel["no_results_prefix"].strip().lower(),
        "no_results_exact": sel["no_results_exact"].strip().lower(),
        "urn_attributes": list(sel["urn_attributes"]), "urn_prefixes": list(sel["urn_prefixes"]),
        "feed_re": sel["feed_update_href_re"], "posts_re": sel["posts_slug_href_re"], "any_urn_re": sel["any_urn_re"],
        "author_anchor": sel["author_anchor"], "name_in_anchor": list(sel["author_name_in_anchor"]),
        "aria_strip": list(sel["author_aria_label_strip"]), "legacy_name": sel["legacy_author_name"],
        "legacy_link": sel["legacy_author_profile_link"], "legacy_headline": sel["legacy_author_headline"],
        "legacy_time": sel["legacy_relative_time"], "headline_skip_re": sel["headline_skip_re"],
        "text_selectors": list(sel["text_selectors"]), "rel_short": sel["relative_time_short_re"],
        "rel_long": sel["relative_time_long_re"], "listitem_key_re": sel["sdui_listitem_key_re"],
        "key_attr": sel["key_attr"], "key_max_len": sel["source_ref_key_max_len"], "sdui_actor": sel["sdui_actor"],
        "sdui_text": list(sel["sdui_text"]), "sdui_text_exclude": list(sel["sdui_text_exclude"]),
        "sdui_expand": sel["sdui_expand"], "sdui_control_menu": sel["sdui_control_menu"],
        "listitem_text": list(sel["listitem_text"]), "listitem_menu": sel["listitem_menu"],
        "listitem_menu_re": sel["listitem_menu_label_re"], "listitem_key_prefix_re": sel["listitem_key_prefix_re"],
        "see_more_aria": list(sel["see_more_aria"]), "see_more_candidates": sel["see_more_text_candidates"],
        "see_more_text_re": sel["see_more_text_re"], "see_more_exclude_re": sel["see_more_exclude_re"],
        "legacy_see_more": sel["legacy_see_more"], "reshare_marker": sel["reshare_marker"],
        "site_host": root if not exact else (urlsplit(base_url).netloc.lower()), "site_exact": exact,
        "extras": False, "n": 0,
    }


# ------------------------------------------------------------------ the run

def _soft(env: CollectEnv, fn, default=None):
    """A page call whose failure is not fatal (a stop raised by the engine always passes through): on failure the
    latch is checked, then `default` is returned."""
    try:
        return fn()
    except PlanError:
        raise
    except Exception:  # noqa: BLE001 - Playwright errors: the page moved or an element went away
        env.latch()
        return default


class _Run:
    def __init__(self, env: CollectEnv):
        self.env = env
        self.page = env.page
        self.sel = env.selectors
        self.lim = clamp_limits(env.limits)
        self.base = env.base_url
        self.search_url = env.page_url
        self.args = js_args(self.sel, self.base)
        self.r: dict[str, Any] = {
            "search_url": self.search_url, "posts": [], "cards_found": 0, "no_results": False,
            "drift_warning": False, "strategy": "none", "scrolls": 0, "expanded": 0, "parse_errors": 0,
            "field_misses": {}, "permalink_attempts": 0, "permalinks_found": 0, "short_links": 0,
            "stop_reason": "no_growth",
        }
        self.deadline = False

    # ---- page reads
    def signals(self) -> tuple[int, bool]:
        out = _soft(self.env, lambda: self.page.evaluate(SIGNALS_JS, self.args), None) or {}
        return int(out.get("cards") or 0), bool(out.get("no_results"))

    def count(self) -> int:
        return int(self.page.evaluate(COUNT_CARDS_JS, self.args) or 0)

    def extract(self, extras: bool) -> list[dict]:
        raws = _soft(self.env, lambda: self.page.evaluate(EXTRACT_JS, {**self.args, "extras": extras}), None)
        return [r for r in (raws or []) if isinstance(r, dict)]

    def parse(self, raws: list[dict]) -> dict:
        return parse_cards(raws, self.base, self.env.today, self.lim["max_posts"], self.search_url, self.sel)

    def take(self, parsed: dict, cards: int) -> None:
        r = self.r
        r["posts"] = parsed["posts"]
        r["parse_errors"] = parsed["parse_errors"]
        r["field_misses"] = parsed["field_misses"]
        if parsed["strategy"] != "none":
            r["strategy"] = parsed["strategy"]
        r["cards_found"] = max(r["cards_found"], cards, parsed["cards_found"])

    def publish(self) -> None:
        self.env.publish(_copy_result(self.r))

    def out_of_time(self) -> bool:
        if not self.deadline and self.env.time_left() < DEADLINE_S:
            self.deadline = True
        return self.deadline

    # ---- 1. first content
    def wait_content(self) -> None:
        end = time.monotonic() + self.lim["content_wait_ms"] / 1000
        polls = 0
        while True:
            cards, no_results = self.signals()
            if cards > 0 or no_results or time.monotonic() >= end:
                return
            self.env.wait_ms(POLL_MS)
            self.env.latch()
            polls += 1
            if polls % 4 == 0:      # a safety page (captcha, sign-in) ends the wait at once, not at its end
                self.env.checkpoint()

    # ---- 2. scroll loop
    def hover_column(self) -> None:
        point = _soft(self.env, lambda: self.page.evaluate(SCROLL_TARGET_JS, self.sel["sdui_scroll_container"]))
        if point:
            steps = self.env.randint(4, 12)
            _soft(self.env, lambda: page_input.move(self.page, float(point["x"]), float(point["y"]), steps))

    def wait_growth(self, before: int, extend: bool) -> bool:
        window = self.lim["growth_wait_ms"] / 1000
        end = time.monotonic() + window * (2 if extend else 1)
        while True:
            self.env.wait_ms(POLL_MS)
            self.env.latch()
            try:
                if self.count() > before:
                    return True
            except PlanError:
                raise
            except Exception:  # noqa: BLE001 - mid-navigation: the next checkpoint decides
                self.env.latch()
                return False
            if time.monotonic() >= end:
                return False

    def scroll_loop(self, cards: int, no_results: bool) -> tuple[int, bool]:
        env, lim, r = self.env, self.lim, self.r
        idle = 0
        stop = "no_growth"
        while True:
            if cards >= lim["max_posts"]:
                stop = "cap"
                break
            if r["scrolls"] >= lim["max_scrolls"]:
                stop = "max_scrolls"
                break
            if self.out_of_time():
                break
            before = cards
            env.pace("action")
            self.hover_column()
            env.wheel(env.randint(700, 1400))
            r["scrolls"] += 1
            grew = self.wait_growth(before, extend=idle == 0)
            env.checkpoint()
            cards, no_results = self.signals()
            r["no_results"] = no_results
            if grew and cards > before:
                idle = 0
                self.take(self.parse(self.extract(False)), cards)
                self.publish()
            else:
                idle += 1
            env.note("feed_posts: scrolled", {"scrolls": r["scrolls"], "cards": cards, "posts": len(r["posts"])})
            if idle >= lim["no_growth_scrolls"]:
                stop = "cap" if cards >= lim["max_posts"] else "no_growth"
                break
        r["stop_reason"] = stop
        return cards, no_results

    # ---- 3. see more
    def expand(self, n: int) -> None:
        env, budget = self.env, self.lim["max_expands"]
        if n <= 0 or budget <= 0 or self.out_of_time():
            return
        handle = _soft(env, lambda: self.page.evaluate_handle(SEE_MORE_JS, {**self.args, "n": n}))
        if handle is None:
            return
        try:
            buttons = [p.as_element() for p in handle.get_properties().values()]
        except PlanError:
            raise
        except Exception:  # noqa: BLE001
            env.latch()
            return
        for button in [b for b in buttons if b is not None]:
            if self.r["expanded"] >= budget or self.out_of_time():
                break
            if not _soft(env, button.is_visible, False):
                continue
            env.pace("short")
            try:
                button.click(timeout=CLICK_TIMEOUT_MS)
                self.r["expanded"] += 1
                env.count("expands")
            except PlanError:
                raise
            except Exception:  # noqa: BLE001 - a card that does not expand is read as it is
                env.latch()
            env.checkpoint()

    # ---- 5. permalinks
    def find_trigger(self, raw: dict):
        pos = raw.get("card_index")
        text = raw.get("text")
        args = {
            "tier": "listitem" if raw.get("strategy") == "listitem" else "sdui",
            "key": (raw.get("component_key") or "").strip(),
            "index": pos if isinstance(pos, int) and not isinstance(pos, bool) else -1,
            "trigger_label_re": self.sel["control_menu_trigger_label_re"],
            "text_head": " ".join(text.split()).lower()[:TEXT_HEAD_CHARS] if isinstance(text, str) else "",
            "menu_label": (raw.get("menu_label") or "").strip(),
            "key_attr": self.sel["key_attr"], "key_prefix_re": self.sel["listitem_key_prefix_re"],
            "post_sel": self.sel["sdui_post"], "menu_sel": self.sel["sdui_control_menu"], "trigger_sel": TRIGGER_CSS,
            "listitem_card": self.sel["listitem_card"], "listitem_markers": list(self.sel["listitem_post_markers"]),
            "listitem_menu": self.sel["listitem_menu"],
        }
        handle = self.page.evaluate_handle(FIND_TRIGGER_JS, args)
        element = handle.as_element()
        if element is None:
            handle.dispose()
        return element

    def wait_copy_item(self, trigger):
        args = {"text": self.sel["copy_link_text"].strip().lower(), "post_sel": self.sel["sdui_post"],
                "listitem_card": self.sel["listitem_card"], "menu_sel": self.sel["sdui_control_menu"],
                "doc_menu_sel": self.sel["doc_menu"]}
        end = time.monotonic() + MENU_ITEM_WAIT_MS / 1000
        while True:
            handle = _soft(self.env, lambda: self.page.evaluate_handle(FIND_COPY_ITEM_JS, [trigger, args]))
            element = handle.as_element() if handle is not None else None
            if element is not None:
                return element
            if handle is not None:
                _soft(self.env, handle.dispose)
            if time.monotonic() >= end:
                return None
            self.env.wait_ms(MENU_ITEM_POLL_MS)
            self.env.latch()

    def take_copied(self) -> list[str]:
        values = self.page.evaluate(TAKE_COPIED_JS) or []
        return [v for v in values if isinstance(v, str) and v.strip()]

    def poll_copied(self) -> str | None:
        for poll in range(COPIED_POLLS):
            copied = _soft(self.env, self.take_copied, None)
            if copied is None:
                return None
            if copied:
                return copied[-1].strip()
            if poll < COPIED_POLLS - 1:
                self.env.wait_ms(COPIED_POLL_MS)
                self.env.latch()
        return None

    def attempt(self, raw: dict) -> tuple[str, str | None]:
        """One copy-link attempt: ("no_card" | "hit" | "miss", what was copied)."""
        env = self.env
        env.pace("action")
        try:
            trigger = self.find_trigger(raw)
            if trigger is None:
                env.checkpoint()
                return "no_card", None
            _soft(env, lambda: trigger.evaluate("(e) => e.scrollIntoView({block: 'center', inline: 'nearest'})"))
            env.wait_ms(env.jitter_ms(700))
            _soft(env, lambda: trigger.hover(timeout=CLICK_TIMEOUT_MS))
            env.wait_ms(env.jitter_ms(250))
            trigger.click(timeout=CLICK_TIMEOUT_MS)
            env.count("menus")
        except PlanError:
            raise
        except Exception:  # noqa: BLE001
            env.latch()
            env.checkpoint()
            return "miss", None
        env.checkpoint()
        env.pace("short")
        copied = None
        item = self.wait_copy_item(trigger)
        if item is not None:
            _soft(env, self.take_copied, [])          # drop anything the page wrote before this click
            clicked = _soft(env, lambda: item.click(timeout=CLICK_TIMEOUT_MS) or True, False)
            env.checkpoint()
            if clicked:
                copied = self.poll_copied()
        env.pace("short")
        _soft(env, lambda: page_input.press(self.page, "Escape"))
        env.checkpoint()
        return ("hit" if copied else "miss"), copied

    def classify_copied(self, raw: dict, copied: str) -> bool:
        """A hit: a same-site post link (kept as `copied_url`, it becomes the permalink) or a short link (kept for
        `raw_card.copied_url`). Anything else is a miss."""
        _, url = canonical_post_url(copied, self.base, self.sel)
        if url:
            raw["copied_url"] = copied
            return True
        if is_short_link(copied, self.sel):
            raw["short_url"] = copied
            self.r["short_links"] += 1
            return True
        return False

    def permalinks(self, raws: list[dict]) -> None:
        cap, r = self.lim["max_permalinks"], self.r
        if cap <= 0 or not r["posts"]:
            return
        by_ref = {}
        for raw in raws:
            ref = ref_of_raw(raw, self.sel)
            if ref is not None and ref not in by_ref:
                by_ref[ref] = raw
        targets = []
        for post in r["posts"]:
            raw = by_ref.get(post["source_ref"])
            if raw is None or _has_urn(raw, self.sel) or not raw.get("has_control_menu") \
                    or not component_key_of(raw.get("component_key"), self.sel):
                continue
            targets.append((post["source_ref"], raw))
        if not targets or self.out_of_time():
            return
        hit_refs: dict[str, dict] = {}
        try:
            self.capture(targets, cap, hit_refs)
        finally:
            self.unhook()           # every exit path: done, a miss streak, out of time, a stop, an error
        if hit_refs:
            self.apply_links(hit_refs)
            self.publish()

    def capture(self, targets: list[tuple[str, dict]], cap: int, hit_refs: dict[str, dict]) -> None:
        env, r = self.env, self.r
        try:
            start_path = urlsplit(self.page.url).path
            self.page.evaluate(CLIPBOARD_HOOK_JS)
        except PlanError:
            raise
        except Exception:  # noqa: BLE001 - no hook: no capture (a stop still wins)
            env.latch()
            env.checkpoint()
            return
        misses = 0
        for ref, raw in targets:
            if r["permalink_attempts"] >= cap or self.out_of_time():
                break
            if _soft(env, lambda: urlsplit(self.page.url).path, None) != start_path:
                break
            outcome, copied = self.attempt(raw)
            if outcome == "no_card":
                continue
            r["permalink_attempts"] += 1
            if copied and self.classify_copied(raw, copied):
                r["permalinks_found"] += 1
                hit_refs[ref] = raw
                misses = 0
                continue
            misses += 1
            if misses >= self.lim["permalink_misses"]:
                break

    def unhook(self) -> None:
        """Put back what the clipboard hook replaced. Never raises: a page that moved on has no hook left, and a
        stop or error already in flight must pass through unchanged."""
        try:
            self.page.evaluate(RESTORE_CLIPBOARD_JS)
        except Exception:  # noqa: BLE001 - the page navigated or closed: nothing left to restore
            pass

    def apply_links(self, hit_refs: dict[str, dict]) -> None:
        """Posts that got a link re-derived from their card (url, link_kind, source_ref when the link names a URN);
        a post whose new ref repeats an earlier one is dropped."""
        out, seen = [], set()
        for post in self.r["posts"]:
            raw = hit_refs.get(post["source_ref"])
            if raw is not None:
                try:
                    post = post_from_raw(raw, self.base, self.env.today, self.search_url, self.sel)
                except ParseError:
                    pass
            if post["source_ref"] in seen:
                continue
            seen.add(post["source_ref"])
            out.append(post)
        self.r["posts"] = out

    # ---- the whole pass
    def run(self) -> dict:
        env, r, lim = self.env, self.r, self.lim
        self.wait_content()
        env.checkpoint()
        cards, no_results = self.signals()
        r["no_results"] = no_results
        r["cards_found"] = cards
        if cards > 0:
            self.take(self.parse(self.extract(False)), cards)
        self.publish()
        if cards > 0:
            cards, no_results = self.scroll_loop(cards, no_results)
            self.expand(min(lim["max_posts"], cards))
        raws = self.extract(True) if cards > 0 else []
        parsed = self.parse(raws)
        self.take(parsed, max(cards, len(raws)))
        r["cards_found"] = max(cards, len(raws))
        self.publish()
        if r["posts"]:
            self.permalinks(raws)
        posts = r["posts"]
        if drift_detected(len(posts), r["cards_found"], r["no_results"]):
            env.wait_ms(SETTLE_MS)  # or the page was being replaced just then: let it settle and look once more
            env.checkpoint()        # a safety page is reported as that, not as a changed layout
            r["drift_warning"] = True
            r["stop_reason"] = "drift"
        elif not posts and r["no_results"]:
            r["stop_reason"] = "no_results"
        elif self.deadline:
            r["stop_reason"] = "deadline"
        elif len(posts) >= lim["max_posts"]:
            r["stop_reason"] = "cap"
        self.publish()
        return _copy_result(r)


def _copy_result(r: dict) -> dict:
    out = dict(r)
    out["posts"] = [dict(p) for p in r["posts"]]
    out["field_misses"] = dict(r["field_misses"])
    return out


def collect(env: CollectEnv) -> dict:
    """One pass over the run's page → a FeedResult (P3.2). A LocalStop (or any PlanError) from the engine's
    services passes through unchanged; the last `publish` is what a stopped run returns."""
    return _Run(env).run()
