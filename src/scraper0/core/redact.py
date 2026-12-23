"""Strip login tokens and private session data from anything that leaves the runner's machine (P2.1, A38, A40).

Standard library only, and imports nothing from scraper0: the local runner agent and the server both use it.

Every replacement writes MARK in place of the value and keeps the name, so a reader sees that something was removed
and where. A Redactor never raises: a string it fails to process becomes MARK (fail closed). It is idempotent and
leaves text that has no secret in it byte for byte unchanged.

Rules (spec/local-runner.md, P2.1). The binding decision is STRIP ON THE MACHINE: when in doubt, redact.
1. secret names (is_secret_name);
2. value shapes anywhere: `Bearer <token>`, `Basic <base64 user:pass>`, JWTs, LinkedIn's `ajax:<digits>` (also
   `ajax%3A`, `ajax&#58;`, `ajax&#x3a;`, `ajax&colon;`, `ajax\\u003a`, digits as numeric entities) and `AQ[A-Z]…`
   (li_at-style) blobs;
3. `name=value` pairs, JSON-style `"name": "value"` pairs (quotes as `"`, `\\"`, `&quot;`, `&#34;`, `&#x22;`,
   `\\u0022`, single quotes alike), `name%3Dvalue` (URL-encoded, in free text) and `name: token` (header-dump
   style: a STRONG name (_is_strong_name) loses its whole non-space run, or its quoted string, whatever the
   characters; a weak one only a token-shaped value, see _is_token), JS template literals and cookie exports
   (`{"name":"li_at","value":"…"}`) with a secret name: the WHOLE value goes, even when part of it was already
   replaced; entities that are not quotes (`&#97;`, `&amp;`) are part of a value, and an unquoted `name=value`
   runs through a bracketed part (`password=(abc)`) and over a `&` that starts no new `name=` (`password=p&ss`;
   `token=abc&page=2` stays two pairs; `;` and `,` still end it, so `password=p;ss` keeps `;ss`, accepted);
   `Cookie:`/`Set-Cookie:`/`Authorization:` header lines lose everything after the colon (an
   authorization scheme word is kept). A harmless value is searched for pairs inside it, at most _MAX_DEPTH levels
   deep (deeper: MARK);
4. exact values (cookie values, raw_secret_values) of at least MIN_SECRET_CHARS, also percent-encoded (either hex
   case), JSON-escaped (`\\/`, `\\uXXXX`) and as HTML entities, matched without regard to case;
5. URLs (also JSON-escaped `https:\\/\\/…`, ws/wss, protocol-relative `//u:pw@host`): userinfo dropped at every
   occurrence, query/fragment/`;path` parameters with a secret name; a URL in text ends at a quote in any spelling
   (`"`, `\\"`, `&quot;`, `&#34;`, `\\u0022`);
6. HTML: hidden inputs, meta tags and textareas with a secret name. A tag is read quote-aware and at most
   _MAX_TAG characters long: a longer tag is MARK through its `>`, one without a `>` is MARK to the end (fail
   closed);
7. structured data: secret keys;
8. headers: secret names dropped.
"""
from __future__ import annotations

import base64
import binascii
import functools
import json
import re
from collections.abc import Iterable, Mapping
from urllib.parse import quote, unquote_plus

MARK = "[redacted]"
MIN_SECRET_CHARS = 8                 # exact values shorter than this are not searched for (too many false hits)

# ------------------------------------------------------------------ rule 1: secret names

_EXACT_NAMES = frozenset({
    "cookie", "set-cookie", "authorization", "proxy-authorization", "li_at", "li_rm", "li_a", "liap", "bcookie",
    "bscookie", "lidc", "jsessionid", "phpsessid", "asp.net_sessionid", "connect.sid", "sid", "ssid", "hsid",
    "apisid", "sapisid", "sessid", "sidstring", "_csrf", "authenticity_token", "x-li-identity", "li-identity",
    "x-li-pem-metadata", "x-restli-csrf", "x-li-session", "li_theme_set",
})
# exact names compared with `-` `_` `.` and space as one `_` (`x_li_identity` = `x-li-identity`)
_EXACT_NORM = frozenset(re.sub(r"[-_. ]+", "_", n) for n in _EXACT_NAMES)
_NUM_SID = re.compile(r"\d*p?sid(?:cc|ts)?")              # `__Secure-3PSID`, `__Secure-1PSIDTS`, `3PSIDCC`
_NAME_PARTS = ("csrf", "xsrf", "token", "secret", "password", "passwd", "sessionid", "apikey", "accesskey",
               "privatekey", "authorization", "authenticity", "jsessionid", "cookie")
_NAME_WORDS = frozenset({"auth", "session", "sid", "pwd", "otp", "bearer", "signature", "sig"})
_PREFIX = re.compile(r"^__(?:secure|host)-", re.I)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORD_SPLIT = re.compile(r"[-_. ]+")
_NOT_ALNUM = re.compile(r"[^a-z0-9]+")


@functools.lru_cache(maxsize=4096)
def is_secret_name(name: str) -> bool:
    """True for a cookie, header, parameter, field or key name that carries a login token or session data."""
    if not isinstance(name, str):
        return False
    name = _PREFIX.sub("", name.strip())
    if not name:
        return False
    low = name.lower()
    if low in _EXACT_NAMES or _WORD_SPLIT.sub("_", low) in _EXACT_NORM or _NUM_SID.fullmatch(low):
        return True
    joined = _NOT_ALNUM.sub("", low)
    if any(part in joined for part in _NAME_PARTS):
        return True
    words = _WORD_SPLIT.split(_CAMEL.sub(" ", name))
    return any(w.lower() in _NAME_WORDS for w in words if w)


# ------------------------------------------------------------------ rule 2: value shapes

_BEARER = re.compile(r"\b(bearer)(\s+)([A-Za-z0-9\-._~+/]{8,}=*)", re.I)
_BASIC = re.compile(r"\b(basic)(\s+)([A-Za-z0-9+/]{4,}={0,2})(?![A-Za-z0-9+/=])", re.I)
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]{2,}\.[A-Za-z0-9_-]*")
# the colon also as `&colon;`, the digits also as numeric entities (`ajax:&#53;739…`)
_AJAX = re.compile(r"ajax(?::|%3a|&#0*58;|&#x0*3a;|&colon;|\\u003a)(?:\d|&#0*(?:4[89]|5[0-7]);|&#x0*3[0-9];){6,}", re.I)
# li_at and its relatives (`AQE…`, `AQF…`, `AQH…`); not inside a longer run of the same alphabet (a base64 image)
_LI_AT = re.compile(r"(?<![A-Za-z0-9_-])AQ[A-Z][A-Za-z0-9_-]{30,}")


def _bearer_sub(m: re.Match) -> str:
    """A bearer token has a digit, one of `-._~+/=`, or 20+ characters; `bearer instrument` stays."""
    tok = m.group(3)
    core = tok.rstrip(".")                     # a sentence's full stop is not part of the token
    if len(core) < 8:
        return m.group(0)
    if not (len(core) >= 20 or re.search(r"[0-9\-._~+/=]", core)):
        return m.group(0)
    return m.group(1) + m.group(2) + MARK + tok[len(core):]


def _basic_sub(m: re.Match) -> str:
    raw = m.group(3)
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return m.group(0)
    if ":" not in decoded:                      # HTTP Basic credentials are base64("user:password")
        return m.group(0)
    return m.group(1) + m.group(2) + MARK


def _shapes(s: str) -> str:
    if "earer" in s or "EARER" in s:
        s = _BEARER.sub(_bearer_sub, s)
    if "asic" in s or "ASIC" in s:
        s = _BASIC.sub(_basic_sub, s)
    if "eyJ" in s:
        s = _JWT.sub(MARK, s)
    if "ajax" in s or "AJAX" in s or "Ajax" in s:
        s = _AJAX.sub(MARK, s)
    if "AQ" in s:
        s = _LI_AT.sub(MARK, s)
    return s


def _has_shape(s: str) -> bool:
    return _shapes(s) != s


# ------------------------------------------------------------------ rule 3: name-value pairs in text

_MARK_RE = re.escape(MARK)
# Entity and unicode-escape spellings of a quote (`&quot;`, `&#34;`, `&#x22;`, `\u0022`, `&#39;`, `&#x27;`).
_ENT_Q = r"(?i:&quot;|&#0*34;|&#x0*22;|\\u0022|&#0*39;|&#x0*27;|&apos;)"
# What may follow `&` / `\` inside an unquoted run without ending it: not a quote in another spelling.
_AMP_OK = r"&(?!(?i:quot;|#0*34;|#x0*22;|#0*39;|#x0*27;|apos;))"
_BSL_OK = r"\\(?![\"']|(?i:u00(?:22|27)))"
# An entity that is not a quote (`&#97;`, `&#x62;`, `&lt;`): part of a value, not its end.
_ENT_VALUE = (r"&#(?!0*3[49];)[0-9]{1,7};|&#[xX](?!0*2[27];)[0-9a-fA-F]{1,6};"
              r"|&(?!(?i:quot|apos|amp);)[A-Za-z]{2,10};")
# `&` or `&amp;` inside an unquoted `name=value`, unless a `name=` follows (query-string splitting is kept) or it
# is a quote entity: `password=p&ss` is one value, `token=abc&page=2` two pairs.
_AMP_IN_VALUE = (r"&(?:amp;(?![A-Za-z_$][\w.\-$]{0,99}=)"
                 r"|(?!amp;|(?i:quot;|apos;|#0*3[49];|#x0*2[27];))(?![A-Za-z_$][\w.\-$]{0,99}=))")
# name=value: cookie strings, query strings in text, inline scripts (`csrfToken = "…"`). Not `==`, `<=`, `!=`.
# An unquoted value runs over MARK too, so a value that only BEGINS with MARK is still caught whole.
_PAIR = re.compile(
    r"(?<![A-Za-z0-9_.\-$])([A-Za-z_$][A-Za-z0-9_.\-$]*)(\s*)(?<![=!<>])=(?!=)(\s*)"
    r"((?P<eq>" + _ENT_Q + r")(?:(?!(?P=eq))[^\n<])*(?P=eq)"
    r"|\\\"(?:[^\"\\\n]|\\(?!\"))*\\\"|\"(?:[^\"\\\n]|\\.)*\""
    r"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\\n]|\\.)*`"
    # unquoted; a quoted part right after an inner `=` belongs to it (`cookie=bcookie="v=2&x"`); a bracketed part
    # runs through its closing bracket or the next whitespace / `;` / `&` (`password=(abc)`); entities and a lone
    # `&` that starts no new pair belong to it (`csrf=&#97;bc`, `password=p&ss`)
    r"|(?:[^\s;&,\"'<>()\[\]{}\\]++|" + _BSL_OK + r"|" + _MARK_RE + r"|(?<==)\"[^\"\n<]{0,4096}\""
    r"|(?:[(\[{]|(?<=[=\s])<)[^\s;&()\[\]{}<>\"']*+[)\]}>]?|" + _ENT_VALUE + r"|" + _AMP_IN_VALUE + r")++)"
)
# name%3Dvalue (URL-encoded, in free text): `csrfToken%3Dabc`, `%3FcsrfToken%3Dabc%26x%3D1`
_ENC_PAIR = re.compile(
    r"(?:(?<=%26)|(?<=%3[fF])|(?<![A-Za-z0-9_.\-$]))([A-Za-z_$][\w.\-$]{0,99})(%3[dD])"
    r"((?:[A-Za-z0-9_.~+\-]++|%(?!26|3[dD])[0-9A-Fa-f]{2}|" + _MARK_RE + r")++)"
)
_MAX_DEPTH = 4                       # pairs inside pairs' values: deeper than this, the value is MARK
_JSON_VALUE = r"((?:[^\"\\\n]|\\.)*)"
# JSON-style "name": "value", quotes written as ", \", or an entity / unicode escape (inline JSON, LinkedIn's
# <code> blobs).
_JSON_PAIRS = (
    re.compile(r"(\"([\w.$@:\- ]{1,100})\"\s*:\s*\")" + _JSON_VALUE + r"(\")"),
    # also JavaScript object literals: `{csrfToken: "…"}`, `{'csrfToken': '…'}` (the value must be quoted, so a
    # bare `Name: value` in prose is left to the token rule below)
    re.compile(r"((?<![\w$\"'])([A-Za-z_$][\w$]{0,99})\s*:\s*\")" + _JSON_VALUE + r"(\")"),
    re.compile(r"((?<![\w$\"'.\-])'?([A-Za-z_$][\w.$\-]{0,99})'?\s*:\s*')((?:[^'\\\n]|\\.)*)(')"),
    # a cookie export: `{"name":"JSESSIONID","value":"…"}` (the name is the cookie's, the value its value)
    re.compile(r"(\"name\"\s*:\s*\"([^\"\\\n]{1,100})\"\s*,\s*\"value\"\s*:\s*\")" + _JSON_VALUE + r"(\")"),
    # JavaScript template literal: `{token: `…`}`
    re.compile(r"((?<![\w$\"'`.\-])['\"`]?([A-Za-z_$][\w.$\-]{0,99})['\"`]?\s*:\s*`)((?:[^`\\\n]|\\.)*)(`)"),
    re.compile(r"(\\\"([\w.$@:\- ]{1,100})\\\"\s*:\s*\\\")((?:[^\"\\\n]|\\(?!\"))*)(\\\")"),
    re.compile(r"((?P<q>" + _ENT_Q + r")([\w.$@:\- ]{1,100})(?P=q)\s*:\s*(?P=q))((?:(?!(?P=q))[^\n<])*)((?P=q))"),
)
# `window["csrfToken"] = "…"`: a bracketed, quoted property name.
_BRACKET_PAIR = re.compile(r"""(\[\s*(["'])([\w.$\-]{1,100})\2\s*\]\s*=\s*)(["'])((?:(?!\4)[^\\\n]|\\.)*)(\4)""")
# `name: value` in free text (header dumps, logs): the name and separator; the value is read by _colon_pairs.
# The separator is `:` or a full-width `：`, with any non-newline whitespace around it (`inner_text` turns `&nbsp;`
# into `\xa0`; `\u2003`, `\u3000`, … count too). Possessive: each run is followed by something it cannot hold.
_COLON_HEAD = re.compile(r"(?<![\w$.\-])([\"']?)([A-Za-z_$][\w.\-$]{0,99})\1([^\S\r\n]*+[:\uff1a][^\S\r\n]*+)")
# a WEAK name's value: a run of the token alphabet (entities that are not quotes count as part of it)
_WEAK_VALUE = re.compile(r"(?:[A-Za-z0-9+/=_.:~%\-]++|" + _MARK_RE + r"|" + _ENT_VALUE + r")++")
# a STRONG name's value: everything up to whitespace or a tag (`<td>password: x</td>`)
_STRONG_VALUE = re.compile(r"(?:[^\s<]++|<(?![A-Za-z/!?]))++")
_JSON_STRONG_VALUE = re.compile(r"(?:" + _MARK_RE + r"|[^\s,}\]<])++")              # after a quoted name (`"token":123,`): JSON grammar
_COLON_QUOTES = ("\\u0022", "\\u0027", '\\"', '"', "'", "`")
_ENT_QUOTE_AT = re.compile(r"&quot;|&apos;|&#0*3[49];|&#x0*2[27];", re.I)
_MAX_QUOTED = 4096                   # a quoted strong value is searched for its closing quote this far
_CLOSERS = {")": "(", "]": "[", "}": "{"}
_TRAIL_QUOTE = re.compile(r"(?:&quot;|&apos;|&#0?3[49];|&#x0?2[27];|\\u00(?:22|27))\Z", re.I)
# Header lines in a dump: everything after the colon goes (an Authorization scheme word is kept).
_HEADER_LINE = re.compile(
    r"(?im)^([ \t>*<-]*)(set-cookie|cookie|proxy-authorization|authorization|x-li-identity)([^\S\r\n]*[:\uff1a][^\S\r\n]*)([^\r\n]+)"
)
_SCHEME = re.compile(r"[A-Za-z][\w-]*[^\S\r\n]+")
_QUERY_TAIL = re.compile(r"[?#][^=\s?#]*=")

_QUOTES = ("&quot;", "&#x22;", "&#34;", "\\u0022", "&#x27;", "&#39;", "&apos;", '\\"', '"', "'", "`")


def _quote_of(value: str) -> tuple[str, str]:
    """(opening, closing) quote of a quoted value, or ("", "")."""
    low = value.lower()
    for q in _QUOTES:
        if len(value) >= 2 * len(q) and low.startswith(q) and low.endswith(q):
            return value[:len(q)], value[len(value) - len(q):]
    m = re.match(r"(&#x?0*(?:22|34|27|39);)", low)            # leading zeros: `&#034;`
    if m and len(value) >= 2 * len(m.group(1)) and low.endswith(m.group(1)):
        n = len(m.group(1))
        return value[:n], value[len(value) - n:]
    return "", ""


def _pair_sub(m: re.Match, depth: int = 0) -> str:
    name, value = m.group(1), m.group(4)
    if value == MARK:
        return m.group(0)
    qo, qc = _quote_of(value)
    head = m.group(1) + m.group(2) + "=" + m.group(3)
    if not is_secret_name(name):
        # The value of a harmless name may itself hold pairs (`href="/b?x=1&amp;csrf=…"`,
        # `next=/login?csrfToken=…`): scan inside it, at most _MAX_DEPTH levels deep (`q=a=a=a=…`).
        inner = value[len(qo):len(value) - len(qc)] if qo else value
        if "=" not in inner:
            return m.group(0)
        if depth >= _MAX_DEPTH:
            return head + qo + MARK + qc
        new_inner = _PAIR.sub(lambda i: _pair_sub(i, depth + 1), inner)
        if new_inner == inner:
            return m.group(0)
        return head + qo + new_inner + qc
    if qo:
        return head + qo + MARK + qc
    # unquoted: the whole value goes, except a following URL query or fragment (`;jsessionid=X?page=2`), and the
    # `?…`/`#…` after a value the URL rule already replaced (`;jsessionid=[redacted]#frag`)
    if value.startswith(MARK) and value[len(MARK):len(MARK) + 1] in ("?", "#"):
        tail = value[len(MARK):]
    else:
        t = _QUERY_TAIL.search(value)
        tail = value[t.start():] if t is not None else ""
    if tail:
        if "=" in tail and depth < _MAX_DEPTH:
            tail = _pairs(tail, depth + 1)
        elif "=" in tail:
            tail = tail[0] + MARK
        return head + MARK + tail
    return head + MARK


def _enc_pair_sub(m: re.Match) -> str:
    if m.group(3) == MARK or not is_secret_name(m.group(1)):
        return m.group(0)
    return m.group(1) + m.group(2) + MARK


def _json_sub(m: re.Match) -> str:
    g = m.groups()                              # (prefix, name, value, close), or (prefix, quote, name, value, close)
    prefix, name, val, close = (g[0], g[2], g[3], g[4]) if len(g) == 5 else g
    if val == MARK or not is_secret_name(name):
        return m.group(0)
    return prefix + MARK + close


def _bracket_sub(m: re.Match) -> str:
    if m.group(5) == MARK or not is_secret_name(m.group(3)):
        return m.group(0)
    return m.group(1) + m.group(4) + MARK + m.group(6)


_TOKEN_SIGN = re.compile(r"[0-9+/=_~%]")
_CASE_TURN = re.compile(r"[a-z][A-Z]")          # mixed case beyond an initial capital: `abcDef`, not `Machine-Learning`


def _is_token(core: str) -> bool:
    """Token-shaped (the `name: token` rule): 8+ characters of [A-Za-z0-9+/=_.:~%-] (the _COLON_PAIR alphabet)
    AND a digit, or one of `+/=_~%`, or 20+ characters, or mixed case beyond an initial capital (a lower-case
    letter directly followed by an upper-case one). Plain words (`Introduction`, `Unbelievable`, `INTRODUCTION`,
    `Machine-Learning`) are not."""
    if len(core) < 8:
        return False
    if len(core) >= 20 or _TOKEN_SIGN.search(core):
        return True
    return _CASE_TURN.search(core) is not None


# The `name: value` rule (free text) has two strengths. A STRONG name loses any non-empty value; a WEAK name (a
# secret name that is not strong, or a plain-word strong name with another word before it on the line: `My session:`)
# only a token-shaped one (_is_token). Names are compared normalised: `__Secure-`/`__Host-` dropped, camelCase split,
# lower-cased, `-` `.` and space as `_` (`csrfToken` = `csrf_token`, `X-Li-Identity` = `x_li_identity`).
_STRONG_NAMES = frozenset({
    "token", "authorization", "proxy_authorization", "cookie", "set_cookie", "session", "sessionid", "session_id",
    "password", "passwd", "secret", "api_key", "apikey", "access_token", "refresh_token", "id_token", "li_at",
    "jsessionid", "li_rm", "bcookie", "bscookie", "x_li_identity", "secret_key", "secretkey",
})
_STRONG_SUFFIXES = ("_token", "_secret", "_password", "_passwd", "_apikey", "_api_key", "_sessionid", "_session_id")
# Strong names that are also ordinary English words: weak when the label has another word before them.
_PLAIN_WORD_NAMES = frozenset({"token", "session", "password", "passwd", "secret", "cookie", "authorization"})
# The same names compared with every separator dropped (`PassWord` = `pass_word` = `password`).
_STRONG_JOINED_SUFFIXES = ("token", "secret", "password", "passwd", "apikey", "sessionid")
_SEP = re.compile(r"[-. ]+")
# `Authorization: <scheme> <credentials>` anywhere in a line: the scheme word stays, the credentials go.
_AFTER_SCHEME = re.compile(r"[^\S\r\n]+\S")
_AUTH_INLINE = re.compile(
    r"(?i)(?<![\w$.\-])((?:proxy-)?authorization[^\S\r\n]*+[:\uff1a][^\S\r\n]*+[A-Za-z][\w-]*[^\S\r\n]+)(\S+)")


def _auth_inline_sub(m: re.Match) -> str:
    cred = m.group(2)
    core = cred.rstrip(".,;)'\"`")             # a closing quote stays (`-H 'Authorization: Token x'`)
    return m.group(0) if core == MARK else m.group(1) + MARK + cred[len(core):]
# a word (or a MARK that replaced one, so a second pass decides the same) right before the label
_WORD_BEFORE = re.compile(r"(?:[A-Za-z0-9]|" + _MARK_RE + r")[^\S\r\n]+\Z")


@functools.lru_cache(maxsize=4096)
def _norm_name(name: str) -> str:
    return _SEP.sub("_", _CAMEL.sub("_", _PREFIX.sub("", name.strip()))).lower()


_STRONG_NAMES = _STRONG_NAMES | frozenset(_norm_name(n) for n in _EXACT_NAMES)
_STRONG_JOINED = frozenset(_NOT_ALNUM.sub("", n) for n in _STRONG_NAMES)


@functools.lru_cache(maxsize=4096)
def _joined_name(name: str) -> str:
    return _NOT_ALNUM.sub("", _norm_name(name))


@functools.lru_cache(maxsize=4096)
def _is_strong_name(name: str) -> bool:
    """A name whose `name: value` loses any non-empty value (see _STRONG_NAMES)."""
    n = _norm_name(name)
    if not n:
        return False
    if n in _STRONG_NAMES or n.endswith(_STRONG_SUFFIXES) or n.startswith("secret_"):
        return True
    joined = _NOT_ALNUM.sub("", n)
    if joined in _STRONG_JOINED or joined.endswith(_STRONG_JOINED_SUFFIXES) or _NUM_SID.fullmatch(joined):
        return True
    return "csrf" in joined or "xsrf" in joined


def _strong_core(value: str) -> str:
    """An unquoted strong value without what closes its context: a trailing `.` `:` `,` `;`, a closing bracket
    whose opener is not in the value (`(session: x)`), a quote (any spelling) the value did not open with.
    Linear: an index moves left; each step looks at a bounded tail only."""
    openers = {c for c in "([{" if c in value}
    lead = value[:8].lower()
    end = len(value)
    while end:
        last = value[end - 1]
        t = _TRAIL_QUOTE.search(value, max(0, end - 8), end) if last in ";27" else None
        if t is not None:                                   # an entity / `\u0022` quote
            if t.start() == 0 or lead.startswith(t.group().lower()):
                break
            end = t.start()
        elif last in ".:,;":
            end -= 1
        elif last in _CLOSERS and _CLOSERS[last] not in openers:
            end -= 1
        elif last in "\"'`" and value[:1] != last:
            end -= 1
            if end and value[end - 1] == "\\":
                end -= 1
        else:
            break
    return value[:end]


def _open_quote(s: str, i: int) -> str:
    """The quote (any spelling) that opens a value at s[i], or ""."""
    for q in _COLON_QUOTES:
        if s.startswith(q, i):
            return q
    m = _ENT_QUOTE_AT.match(s, i)
    return m.group() if m is not None else ""


def _colon_value(s: str, m: re.Match) -> tuple[str, int] | None:
    """(replacement of m's whole span plus value, end of the value) for a `name: value` to redact, else None."""
    name, i = m.group(2), m.end()
    if i >= len(s) or not is_secret_name(name):
        return None
    strong = _is_strong_name(name)
    if strong and not m.group(1) and _joined_name(name) in _PLAIN_WORD_NAMES:
        # `My session: Introduction to AI`: the label is several words, so the name is a word in prose
        strong = _WORD_BEFORE.search(s, max(0, m.start() - 64), m.start()) is None
    head = s[m.start():i]
    if not strong:
        v = _WEAK_VALUE.match(s, i)
        if v is None:
            return None
        core = v.group().rstrip(".:")
        if not core or core == MARK or (MARK not in core and not _is_token(core)):
            return None
        return head + MARK, i + len(core)
    q = _open_quote(s, i)
    if q:                                       # a quoted value: inside the quotes, when they close on the line
        close = s.lower().find(q.lower(), i + len(q), min(len(s), i + len(q) + _MAX_QUOTED)) if q.startswith("&") \
            else s.find(q, i + len(q), min(len(s), i + len(q) + _MAX_QUOTED))
        if close >= 0 and "\n" not in s[i:close]:
            inner = s[i + len(q):close]
            if not inner.strip() or inner == MARK:
                return None
            return head + q + MARK + s[close:close + len(q)], close + len(q)
    v = (_JSON_STRONG_VALUE if m.group(1) else _STRONG_VALUE).match(s, i)
    if v is None:
        return None
    core = _strong_core(v.group())
    if not core or core == MARK:
        return None
    if _joined_name(name).endswith("authorization") and _AFTER_SCHEME.match(s, i + len(v.group())):
        return None                             # `Authorization: Bearer x`: the scheme word stays, _AUTH_INLINE
    return head + MARK, i + len(core)


def _colon_pairs(s: str) -> str:
    """The `name: value` rule over s, left to right; a value that is kept is searched for further pairs."""
    out: list[str] = []
    pos = i = 0
    while True:
        m = _COLON_HEAD.search(s, i)
        if m is None:
            break
        got = _colon_value(s, m)
        if got is None:
            i = m.end()
            continue
        out.append(s[pos:m.start()])
        out.append(got[0])
        pos = i = got[1]
    if not out:
        return s
    out.append(s[pos:])
    return "".join(out)


def _header_line_sub(m: re.Match) -> str:
    lead, name, sep, rest = m.groups()
    rest_core = rest.rstrip()
    keep = ""
    if "authorization" in name.lower():
        sm = _SCHEME.match(rest_core)
        if sm is not None and sm.end() < len(rest_core):
            keep = rest_core[:sm.end()]
    if rest_core[len(keep):] == MARK:
        return m.group(0)
    return lead + name + sep + keep + MARK + rest[len(rest_core):]


def _pairs(s: str, depth: int = 0) -> str:
    if "=" in s:
        s = _PAIR.sub(lambda m: _pair_sub(m, depth), s)
        if "[" in s:
            s = _BRACKET_PAIR.sub(_bracket_sub, s)
    if "%3" in s:
        s = _ENC_PAIR.sub(_enc_pair_sub, s)
    if ":" in s or "\uff1a" in s:
        for rx in _JSON_PAIRS:
            s = rx.sub(_json_sub, s)
        s = _colon_pairs(s)
        if "uthorization" in s or "UTHORIZATION" in s:
            s = _AUTH_INLINE.sub(_auth_inline_sub, s)
        s = _HEADER_LINE.sub(_header_line_sub, s)
    return s


# ------------------------------------------------------------------ rule 5: URLs

_URL_HEAD = re.compile(r"((?:https?|wss?)://)([^/?#]*)(.*)", re.I | re.S)
# A URL in text ends at whitespace, `<>` `` ` ``, and a quote in any spelling (`"`, `'`, `\"`, `&quot;`, `\u0022`, …).
_URL_IN_TEXT = re.compile(r"(?:https?|wss?)://(?:[^\s\"'<>\\`&]++|" + _AMP_OK + r")++", re.I)
_ESC_URL_IN_TEXT = re.compile(                                           # JSON-escaped: `https:\/\/u:pw@x.com\/a`
    r"(?:https?|wss?):\\/\\/(?:[^\s\"'<>`&\\]++|" + _AMP_OK + r"|" + _BSL_OK + r")++", re.I)
# Userinfo, at every occurrence (a run of URLs, a URL inside a query, an escaped or entity-quoted blob): after
# `scheme://` (slashes JSON-escaped or not) or a protocol-relative `//`, everything up to the last `@` of the
# authority; also `u:p/ss@host` (a password holding `/?#`), unless what follows the colon is a port.
# Possessive (`*+`): each class excludes the delimiter that follows it, so this only removes backtracking.
_UI_NAME = r"(?:[^\s/\\?#@:\"'<>&]++|" + _AMP_OK + r")*+"               # user, or a host before `:port`
_UI_PART = r"(?:[^\s/\\?#@\"'<>&]++|" + _AMP_OK + r")*+"                # user:password, plain
# a password holding `/?#` (no `:`, so a dense run of `scheme://a:` stays linear)
_UI_LOOSE = r"(?:[^\s\"'<>@&\\:]|" + _AMP_OK + r"|" + _BSL_OK + r"){0,256}?"
_USERINFO = re.compile(
    r"((?:https?|wss?|ftps?):(?:\\?/){2}|(?<![\w:/\\])//(?=" + _UI_NAME + r":))"
    r"(?:" + _UI_PART + r"@|" + _UI_NAME + r":(?!\d+(?:[/\\?#]|$))" + _UI_LOOSE + r"@)+",
    re.I)
_PATH_PARAM = re.compile(r";([^;/=?#]+)=([^;/?#]*)")                     # `/p;jsessionid=ABC`


def _params(part: str) -> str:
    """`a=1&csrfToken=x` → `a=1&csrfToken=[redacted]`; everything else byte for byte as it was."""
    if "=" not in part:
        return part
    out = []
    for p in part.split("&"):
        if "=" in p:
            n, v = p.split("=", 1)
            name = unquote_plus(n)
            name = name[4:] if name.startswith("amp;") else name          # `&amp;` in HTML attributes
            if v != MARK and is_secret_name(name):
                p = n + "=" + MARK
            elif "%" in v or "+" in v:
                p = n + "=" + _nested(v)
        out.append(p)
    return "&".join(out)


def _nested(v: str) -> str:
    """A URL-encoded parameter value that is itself a URL or a query (`redirect=https%3A%2F%2F…%3Ftoken%3D…`):
    decoded, cleaned by name, and re-encoded only when something was removed."""
    decoded = unquote_plus(v)
    if decoded == v or "=" not in decoded:
        return v
    red = _url_core(decoded) if _URL_HEAD.match(decoded) else _params(decoded)
    return v if red == decoded else quote(red, safe="[]")


def _url_core(u: str) -> str:
    """Userinfo dropped; query and fragment parameters with a secret name redacted. Not rules 2-4."""
    m = _URL_HEAD.match(u)
    if m is None:
        return u
    scheme, authority, rest = m.groups()
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    rest, hash_, fragment = rest.partition("#")
    path, qmark, query = rest.partition("?")
    if ";" in path:
        path = _PATH_PARAM.sub(
            lambda p: ";" + p.group(1) + "=" + MARK if is_secret_name(unquote_plus(p.group(1))) else p.group(0), path)
    return scheme + authority + path + qmark + _params(query) + hash_ + _params(fragment)


def _esc_url_sub(m: re.Match) -> str:
    u = m.group(0)
    core = u.rstrip("\\")                     # the backslash of a following `\"`
    plain = core.replace("\\/", "/")
    red = _url_core(plain)
    if red == plain:
        return u
    return red.replace("/", "\\/") + u[len(core):]


# ------------------------------------------------------------------ rule 4: exact values in any spelling

_NAMED_ENTITIES = {"&": ("amp",), "<": ("lt",), ">": ("gt",), '"': ("quot",), "'": ("apos",), "/": ("sol",),
                   "=": ("equals",), "+": ("plus",), "_": ("lowbar", "UnderBar"), ".": ("period",), ":": ("colon",),
                   "%": ("percnt",), "-": ("hyphen", "dash"), "~": ("tilde",), "|": ("vert", "verbar"),
                   "*": ("ast", "midast"), "!": ("excl",), "?": ("quest",), "#": ("num",), "$": ("dollar",),
                   "@": ("commat",), ",": ("comma",), ";": ("semi",), "(": ("lpar",), ")": ("rpar",),
                   "[": ("lsqb", "lbrack"), "]": ("rsqb", "rbrack"), "{": ("lcub", "lbrace"), "}": ("rcub", "rbrace"),
                   "\\": ("bsol",), "^": ("Hat",), "`": ("grave",)}


def _char_forms(c: str) -> str:
    """A regex for one non-alphanumeric character of a secret in any spelling a page or URL may use."""
    n = ord(c)
    forms = [re.escape(c)]
    forms.append("".join("%%%02x" % b for b in c.encode("utf-8")))          # percent-encoded, either hex case (re.I)
    forms.append("&#0*%d;" % n)
    forms.append("&#x0*%x;" % n)
    forms.append(re.escape("\\u%04x" % n) if n < 0x10000 else re.escape(c))
    if c in _NAMED_ENTITIES:
        forms.extend("&" + e + ";" for e in _NAMED_ENTITIES[c])
    if c in "/\"\\":
        forms.append(re.escape("\\" + c))                                     # JSON escaping: `\/`, `\"`, `\\`
    if c == "'":
        forms.append("&#39;")
    if c == " ":
        forms.append(r"\+")
    return "(?:" + "|".join(forms) + ")"


def _secret_pattern(secret: str) -> re.Pattern:
    """The secret, its alphanumerics as they are (any case), every other character in any encoding."""
    parts = [re.escape(c) if c.isalnum() and c.isascii() else _char_forms(c) for c in secret]
    return re.compile("".join(parts), re.I)


def _needle(secret: str) -> str:
    """The longest run of ASCII alphanumerics in the secret, lower-cased: present (in that form) in every spelling,
    so a page without it skips the regex. "" (always run) when the secret has no run of 4."""
    runs = re.findall(r"[A-Za-z0-9]+", secret)
    best = max(runs, key=len) if runs else ""
    return best.lower() if len(best) >= 4 else ""


def _fail_closed(fn):
    @functools.wraps(fn)
    def wrapper(self, s, *args, **kwargs):
        if s is None:
            return None
        try:
            if not isinstance(s, str):
                raise TypeError("not a string")
            return fn(self, s, *args, **kwargs)
        except Exception:                     # noqa: BLE001 - never raise; a string we cannot process never leaves
            return MARK
    return wrapper


# ------------------------------------------------------------------ rule 6: HTML

_TAG_START = re.compile(r"<(input|meta|textarea)(?![\w:-])", re.I)
# Inside a tag: its end, or the start of a quoted attribute value (a quote right after `=`; `>` inside it is text).
_TAG_STOP = re.compile(r""">|=[ \t\r\n\f]*["']""")
_TEXTAREA_END = re.compile(r"</textarea[ \t\r\n\f]*>", re.I)
_MAX_TAG = 65536                     # a tag longer than this is MARK through its `>`; one without `>`, MARK to the end
_MAX_ROUNDS = 6                      # html(): tags then text() until stable; still changing after this → MARK
_ATTR = re.compile(r"""([^\s=/>"']+)(?:(\s*=\s*)("[^"]*"|'[^']*'|[^\s>"']+))?""")
_TOKENISH = re.compile(r"[A-Za-z0-9+/=_:.\-]{16,}")


def _attrs(tag: str) -> dict:
    """lower-cased attribute name → (value without quotes, start, end of the value without quotes in `tag`)."""
    out: dict = {}
    head = re.match(r"<\w+", tag)
    for m in _ATTR.finditer(tag, head.end() if head else 0):
        if m.group(3) is None:
            continue
        raw, start = m.group(3), m.start(3)
        if raw[:1] in ("'", '"'):
            raw, start = raw[1:-1], start + 1
        out.setdefault(m.group(1).lower(), (raw, start, start + len(raw)))
    return out


def _replace_attr(tag: str, attr: tuple) -> str:
    value, start, end = attr
    if value == MARK:
        return tag
    return tag[:start] + MARK + tag[end:]


def _tag_end(h: str, start: int) -> int:
    """Index just past the `>` that closes the tag opening at `start` (quote-aware), or -1 when there is none.
    Linear: the scan only moves forward, and the caller resumes after where it stopped."""
    pos = start + 1
    while True:
        m = _TAG_STOP.search(h, pos)
        if m is None:
            return -1
        if m.group() == ">":
            return m.end()
        close = h.find(m.group()[-1], m.end())
        if close < 0:
            return -1
        pos = close + 1


def _secret_named(a: dict) -> bool:
    return is_secret_name(a.get("name", ("",))[0]) or is_secret_name(a.get("id", ("",))[0])


def _tags(h: str) -> str:
    """Hidden inputs, meta tags and textareas, read quote-aware; an unterminated or over-long tag becomes MARK."""
    out: list[str] = []
    pos = 0
    while True:
        m = _TAG_START.search(h, pos)
        if m is None:
            break
        start = m.start()
        out.append(h[pos:start])
        end = _tag_end(h, start)
        if end < 0 or end - start > _MAX_TAG:          # no `>` (MARK to the end), or over-long: fail closed
            out.append(MARK)
            pos = len(h) if end < 0 else end
            continue
        tag = h[start:end]
        kind = m.group(1).lower()
        pos = end
        if kind == "input":
            out.append(_input_tag(tag))
        elif kind == "meta":
            out.append(_meta_tag(tag))
        else:
            out.append(tag)
            if _secret_named(_attrs(tag)):
                close = _TEXTAREA_END.search(h, end)
                content_end = close.start() if close is not None else len(h)
                if h[end:content_end] not in ("", MARK):
                    out.append(MARK)
                    pos = content_end
    out.append(h[pos:])
    return "".join(out)


def _input_tag(tag: str) -> str:
    a = _attrs(tag)
    if "value" not in a or a.get("type", ("",))[0].strip().lower() != "hidden":
        return tag
    value = a["value"][0]
    if _secret_named(a) or _has_shape(value) or _TOKENISH.fullmatch(value):
        return _replace_attr(tag, a["value"])
    return tag


def _meta_tag(tag: str) -> str:
    a = _attrs(tag)
    if "content" not in a:
        return tag
    if any(is_secret_name(a.get(k, ("",))[0]) for k in ("name", "property", "http-equiv")):
        return _replace_attr(tag, a["content"])
    return tag


# ------------------------------------------------------------------ the redactor


def _settle(step, s: str) -> str:
    """step() repeated until it changes nothing, so a second pass never finds more (idempotence): one rule's MARK
    can open a context for another (a removed tag start, a URL after a replaced value). Text with nothing to remove
    takes one round; text still changing after _MAX_ROUNDS becomes MARK (fail closed)."""
    for _ in range(_MAX_ROUNDS):
        out = step(s)
        if out == s:
            return out
        s = out
    return MARK


class Redactor:
    """Removes secrets from what a job sends. `secrets` are exact values to remove anywhere (cookie values,
    raw_secret_values); they are kept in memory only."""

    def __init__(self, secrets: Iterable[str] = ()):
        found: set[str] = set()
        try:
            items = list(secrets or ())
        except TypeError:
            items = []
        for s in items:
            if not isinstance(s, str) or len(s) < MIN_SECRET_CHARS or s.lower() in MARK:
                continue
            found.add(s)
        # longest first: no half-replaced value. Each: (lower-cased needle for a cheap pre-check, pattern).
        self._secrets = [(_needle(s), _secret_pattern(s)) for s in sorted(found, key=len, reverse=True)]

    # rules 2-4 on a string
    def _plain(self, s: str) -> str:
        if self._secrets:
            low = s.lower()
            for needle, rx in self._secrets:
                if needle in low:
                    s = rx.sub(MARK, s)
                    low = s.lower()
        return _pairs(_shapes(s))

    def _text_once(self, s: str) -> str:
        if "@" in s and "/" in s:
            s = _USERINFO.sub(r"\1", s)
        if "://" in s:
            s = _URL_IN_TEXT.sub(lambda m: _url_core(m.group(0)), s)
        if ":\\/\\/" in s:
            s = _ESC_URL_IN_TEXT.sub(_esc_url_sub, s)
        return self._plain(s)

    @_fail_closed
    def text(self, s: str | None) -> str | None:
        """Free text: exact values, value shapes, name=value pairs, and the URLs inside it."""
        return _settle(self._text_once, s)

    @_fail_closed
    def url(self, u: str | None) -> str | None:
        """Userinfo dropped; query/fragment parameters by name; then text()."""
        return _settle(lambda x: self._text_once(_url_core(x)), u)

    @_fail_closed
    def html(self, h: str | None) -> str | None:
        """Hidden inputs, meta tags and textareas; then text() (covers inline JSON and <code> blobs)."""
        if "<" not in h:
            return self.text(h)
        # text() can remove the start of a broken tag that hid a later one (`"csrf":"x<input …` swallowing a
        # `<textarea name=csrf>`): _settle repeats both until nothing changes.
        return _settle(lambda x: self._text_once(_tags(x)), h)

    @_fail_closed
    def body(self, s: str | None, content_type: str = "") -> str | None:
        """JSON → value(); form-urlencoded → by name; anything else → text()."""
        ct = (content_type or "").lower()
        stripped = s.lstrip()
        if "json" in ct or stripped[:1] in ("{", "["):
            try:
                data = json.loads(s)
            except ValueError:
                data = None
            else:
                red = self.value(data)
                if red == data:
                    return s                       # nothing to remove: the body as it was, byte for byte
                return json.dumps(red, ensure_ascii=False)
        if "x-www-form-urlencoded" in ct:
            return _settle(lambda x: self._plain(_params(x)), s)
        return self.text(s)

    def headers(self, h: dict) -> dict:
        """Headers with a secret name dropped; other values through value(). Never raises: anything that is not a
        mapping gives {}."""
        try:
            if not isinstance(h, Mapping):
                return {}
            out = {}
            for k, v in h.items():
                if not isinstance(k, str) or is_secret_name(k):
                    continue
                out[k] = self.value(v)
            return out
        except Exception:                     # noqa: BLE001 - fail closed
            return {}

    def value(self, v):
        """JSON-like data, recursively: a secret key → MARK whatever its value; strings → url() or text(); bytes
        through text() as UTF-8."""
        try:
            if isinstance(v, dict):
                return {k: (MARK if isinstance(k, str) and is_secret_name(k) else self.value(x)) for k, x in v.items()}
            if isinstance(v, (list, tuple)):
                return [self.value(x) for x in v]
            if isinstance(v, str):
                return self.url(v) if v[:8].lower().startswith(("http://", "https://")) else self.text(v)
            if isinstance(v, (bytes, bytearray)):
                t = bytes(v).decode("utf-8", "surrogateescape")
                red = self.text(t)
                return v if red == t else red.encode("utf-8", "surrogateescape")
            return v
        except Exception:                     # noqa: BLE001 - fail closed
            return MARK

    def output(self, v):
        """A plan's output (P3.9): as value(), except that a string under a key named `outer_html` or ending in
        `_html` (a card's capped HTML) goes through html()."""
        try:
            if isinstance(v, dict):
                out = {}
                for k, x in v.items():
                    if isinstance(k, str) and is_secret_name(k):
                        out[k] = MARK
                    elif isinstance(k, str) and isinstance(x, str) and _is_html_key(k):
                        out[k] = self.html(x)
                    else:
                        out[k] = self.output(x)
                return out
            if isinstance(v, (list, tuple)):
                return [self.output(x) for x in v]
            return self.value(v)
        except Exception:                     # noqa: BLE001 - fail closed
            return MARK


def _is_html_key(k: str) -> bool:
    low = k.lower()
    return low == "outer_html" or low.endswith("_html")


GENERIC = Redactor()                 # no exact values: the second pass at the client's door, and the logs
