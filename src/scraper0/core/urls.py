"""URL helpers shared by the server, the crawler and the local runner agent. Standard library only: the agent
imports this module, so it must not pull in the crawler, the database, curl_cffi or bs4 (A51)."""
from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_URL_CHARS = 8192
DEFAULT_PORTS = {"http": 80, "https": 443}


def is_public_url(url: str) -> bool:
    """SSRF guard: http(s) only, and every resolved address must be globally routable."""
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
    except socket.gaierror:
        return False
    return all(ipaddress.ip_address(i[4][0]).is_global for i in infos)


def encodable(url: str) -> bool:
    """False for a string that cannot be stored or sent: a lone surrogate (U+D800..U+DFFF, which JSON can carry as
    "\\ud800") or anything else that is not UTF-8 text."""
    if any(0xD800 <= ord(c) <= 0xDFFF for c in url):
        return False
    try:
        url.encode("utf-8")
    except UnicodeError:
        return False
    return True


def bare_host(host: str) -> str:
    """The host without one leading "www.", kept when what remains has no dot (www.com is not com)."""
    rest = host.removeprefix("www.")
    return rest if "." in rest else host


_encodable = encodable        # the names services/sites.py used before the move
_bare_host = bare_host

_STRICT_URL = re.compile(r"(https?)://([^/?#]*)([^?#]*)(?:\?([^#]*))?(?:#.*)?", re.I | re.S)
_STRICT_NETLOC = re.compile(r"([^:@\[\]]+)(?::([0-9]{1,5}))?")


def strict_url(url) -> tuple[str, str, int | None, str, str]:
    """Parse an http(s) URL so that this reading and a browser's (WHATWG URL) cannot differ.
    → (scheme, host, port, path, query): host lower-cased and IDNA-normalised (ASCII), port None when not written,
    path starting with "/", fragment dropped. ValueError (with the reason) for anything else: not a string, longer
    than MAX_URL_CHARS, a lone surrogate (not UTF-8 text), a backslash, whitespace or a control character anywhere,
    userinfo, another scheme, no host, an IPv6 literal, a port that is not 1–65535."""
    if not isinstance(url, str) or not url:
        raise ValueError("it must be a string")
    if len(url) > MAX_URL_CHARS:                    # before anything scans it
        raise ValueError(f"it must be at most {MAX_URL_CHARS} characters")
    if not encodable(url):
        raise ValueError("it must be valid text (no lone surrogate)")
    if "\\" in url:
        raise ValueError("it must not contain a backslash")
    if any(c.isspace() or ord(c) < 0x21 or 0x7f <= ord(c) <= 0x9f for c in url):
        raise ValueError("it must not contain spaces or control characters")
    m = _STRICT_URL.fullmatch(url)
    if m is None:
        raise ValueError("it must be an http(s) URL")
    scheme, netloc, path, query = m.group(1).lower(), m.group(2), m.group(3), m.group(4) or ""
    if "@" in netloc:
        raise ValueError("it must not carry a user name or password")
    n = _STRICT_NETLOC.fullmatch(netloc)
    if n is None:
        raise ValueError("it must have a host name and, at most, a numeric port")
    try:
        host = n.group(1).lower().encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError("its host name is not valid") from None
    if not host:
        raise ValueError("it must have a host name")
    port = int(n.group(2)) if n.group(2) else None
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("its port must be from 1 to 65535")
    return scheme, host, port, path or "/", query


def same_site_url(url, base_url: str) -> str:
    """`url` checked to be a page of the site at `base_url` → its canonical form
    (scheme://host[:port]/path[?query]). ValueError (with the reason) when it is not.

    Same site = the same host, scheme and port, compared against the site's base_url (never its site_id):
    - host: equal after dropping one leading "www." on each side, and only when what remains still has a dot
      (www.com is not com); no other subdomain.
    - base_url written with a port: the URL's scheme and port (its scheme's default when not written) must both
      equal the base_url's.
    - base_url without a port: the URL must be on the default port of its own scheme, and its scheme must be the
      base_url's, except that https is always accepted for an http site. Upgrade allowed, downgrade never: an
      http URL of an https site would send the signed-in profile's non-Secure cookies in clear text."""
    scheme, host, port, path, query = strict_url(url)
    site_scheme, site_host, site_port, _, _ = strict_url(base_url)
    if bare_host(host) != bare_host(site_host):
        raise ValueError("it is on another host")
    default = DEFAULT_PORTS[scheme]
    port = port or default
    if site_port is not None:
        if scheme != site_scheme:
            raise ValueError(f"it must use {site_scheme}, as the site does")
        if port != site_port:
            raise ValueError("it is on another port")
    else:
        if scheme != site_scheme and not (site_scheme == "http" and scheme == "https"):
            raise ValueError(f"it must use {site_scheme}, as the site does")
        if port != default:
            raise ValueError("it is on another port")
    return f"{scheme}://{host}" + ("" if port == default else f":{port}") + path + (f"?{query}" if query else "")


def strip_utm_params(url: str | None) -> str | None:
    """Strip utm_* tracking query params from a link.

    Mirrors the one-time cleanup already applied to existing DB rows:
        UPDATE events SET link = regexp_replace(link, '&utm_[^&]*=[^&]*', '', 'g')
        WHERE link LIKE '%utm_%';

    Unlike that one-time regex (which only matched non-leading "&utm_..." params),
    this also strips a leading "?utm_...=..." param, so links that start with a
    utm param get cleaned too.

    Apply to every scraped link before comparing against existing_links or
    returning it for saving, so new rows stay consistent with the cleaned-up ones.
    """
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    kept_params = [
        (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.startswith("utm_")
    ]
    new_query = urlencode(kept_params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
