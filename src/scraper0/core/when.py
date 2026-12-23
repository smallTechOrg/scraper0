"""Scheduling times: formatting, parsing and the scheduler window (spec/local-runner.md P5.2, P5.3).

Standard library only (P5.15). Patterns use the tokens of the plan language's `datetime` step and extract field:

    YYYY  2027        MM  01 (month)   M  1        DD  05   D  5
    HH    09 (24 h)   H   9            hh 09 (12 h) h  9    mm 05 (minutes)
    A     AM / PM     a   am / pm
    MMM   Jan         MMMM January     ddd Mon     dddd Monday
    [at]  literal text (anything inside square brackets)

Names are English whatever the machine's locale (no strftime is used). Any other letter outside square brackets is
an error, so a word in a pattern must be bracketed (`ddd, MMM D [at] h:mm A`); spaces and punctuation are literal
(a space matches any run of whitespace when parsing, including LinkedIn's narrow no-break space).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo

MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
# longest first, so MMMM wins over MMM over MM over M
TOKENS = ("YYYY", "MMMM", "MMM", "MM", "M", "DD", "D", "dddd", "ddd", "HH", "H", "hh", "h", "mm", "A", "a")
MAX_PATTERN_CHARS = 100
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2})(?::(\d{2})(\.\d{1,6})?)?(Z|z|[+-]\d{2}:\d{2})?")


def local_zone() -> tzinfo:
    """The machine's zone (the zone the runner's Chrome shows sites in)."""
    return datetime.now().astimezone().tzinfo


def zone(tz=None) -> tzinfo:
    """None → the machine's zone; an IANA name → that zone; a tzinfo → itself. ValueError for an unknown name."""
    if tz is None:
        return local_zone()
    if isinstance(tz, tzinfo):
        return tz
    if isinstance(tz, str) and tz.strip():
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            return ZoneInfo(tz.strip())
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown time zone {tz!r}") from None
    raise ValueError("a time zone is an IANA name such as Asia/Kolkata")


def offset_text(dt: datetime) -> str:
    """"+05:30" for an aware datetime (its UTC offset)."""
    off = dt.utcoffset() or timedelta(0)
    sign = "-" if off < timedelta(0) else "+"
    minutes = abs(int(off.total_seconds())) // 60
    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def iso_local(dt: datetime) -> str:
    """ISO 8601 with the offset, to the second: 2026-12-28T10:00:00+05:30."""
    return dt.replace(microsecond=0).isoformat(timespec="seconds")


def utc_text(dt: datetime, seconds: bool = True) -> str:
    """Canonical UTC: 2027-01-05T04:30:00Z."""
    u = dt.astimezone(timezone.utc)
    return u.strftime("%Y-%m-%dT%H:%M:%SZ") if seconds else u.strftime("%Y-%m-%dT%H:%M:00Z")


# ------------------------------------------------------------------ patterns

def _tokens(pattern: str) -> list[tuple[str, str]]:
    """A pattern → [("tok", "YYYY") | ("lit", "text")]. ValueError for an unknown letter or an unclosed [."""
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("a pattern is a non-empty string")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise ValueError(f"a pattern has at most {MAX_PATTERN_CHARS} characters")
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "[":
            j = pattern.find("]", i + 1)
            if j < 0:
                raise ValueError(f"pattern {pattern!r}: an unclosed [")
            out.append(("lit", pattern[i + 1:j]))
            i = j + 1
            continue
        tok = next((t for t in TOKENS if pattern.startswith(t, i)), None)
        if tok is not None:
            out.append(("tok", tok))
            i += len(tok)
            continue
        if c.isalpha():
            raise ValueError(f"pattern {pattern!r}: unknown token at {pattern[i:i + 4]!r} (put words in [brackets])")
        out.append(("lit", c))
        i += 1
    return out


def literal_chars(pattern: str) -> int:
    """How many literal characters a pattern adds to what it formats: bracketed text, spaces and punctuation.
    ValueError for a bad pattern."""
    return sum(len(v) for k, v in _tokens(pattern) if k == "lit")


def check_pattern(pattern: str) -> None:
    """ValueError unless the pattern is valid."""
    _tokens(pattern)


def format_local(instant: datetime, pattern: str, tz) -> str:
    """`instant` (an aware datetime) shown in zone `tz` with `pattern`."""
    if not isinstance(instant, datetime) or instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("the instant must be an aware datetime (with an offset)")
    d = instant.astimezone(zone(tz))
    h12 = d.hour % 12 or 12
    values = {"YYYY": f"{d.year:04d}", "MM": f"{d.month:02d}", "M": str(d.month), "DD": f"{d.day:02d}",
              "D": str(d.day), "HH": f"{d.hour:02d}", "H": str(d.hour), "hh": f"{h12:02d}", "h": str(h12),
              "mm": f"{d.minute:02d}", "A": "AM" if d.hour < 12 else "PM", "a": "am" if d.hour < 12 else "pm",
              "MMM": MONTHS[d.month - 1][:3], "MMMM": MONTHS[d.month - 1], "ddd": DAYS[d.weekday()][:3],
              "dddd": DAYS[d.weekday()]}
    return "".join(values[v] if k == "tok" else v for k, v in _tokens(pattern))


_GROUP = {"YYYY": r"(\d{4})", "MM": r"(\d{2})", "M": r"(\d{1,2})", "DD": r"(\d{2})", "D": r"(\d{1,2})",
          "HH": r"(\d{2})", "H": r"(\d{1,2})", "hh": r"(\d{2})", "h": r"(\d{1,2})", "mm": r"(\d{2})",
          "A": r"(am|pm|a\.m\.|p\.m\.)", "a": r"(am|pm|a\.m\.|p\.m\.)",
          "MMM": "(" + "|".join(m[:3] for m in MONTHS) + r")\.?",
          "MMMM": "(" + "|".join(MONTHS) + ")", "ddd": "(" + "|".join(d[:3] for d in DAYS) + r")\.?",
          "dddd": "(" + "|".join(DAYS) + ")"}


def _regex(pattern: str) -> tuple[re.Pattern, list[str]]:
    parts, names = [], []
    for kind, v in _tokens(pattern):
        if kind == "tok":
            parts.append(_GROUP[v])
            names.append(v)
            continue
        for ch in v:
            parts.append(r"\s+" if ch.isspace() else re.escape(ch))
    return re.compile("".join(parts), re.IGNORECASE), names


def _fields(m: re.Match, names: list[str]) -> dict | None:
    got: dict[str, int | str] = {}
    for name, val in zip(names, m.groups()):
        v = val.lower()
        if name in ("MMM", "MMMM"):
            n = next(i for i, mo in enumerate(MONTHS, 1) if mo.lower().startswith(v.rstrip(".")[:3]))
            key = "month"
        elif name in ("ddd", "dddd"):
            continue                              # the weekday is read, not checked
        elif name in ("A", "a"):
            got["ampm"] = "pm" if v.startswith("p") else "am"
            continue
        else:
            n = int(v)
            key = {"YYYY": "year", "MM": "month", "M": "month", "DD": "day", "D": "day", "HH": "hour24",
                   "H": "hour24", "hh": "hour12", "h": "hour12", "mm": "minute"}[name]
        if key in got and got[key] != n:
            return None
        got[key] = n
    return got


def parse_local(text: str, patterns: list[str], tz, now: datetime) -> datetime | None:
    """The first pattern that matches the whole (trimmed) text → an aware datetime in zone `tz`; None when none
    matches or the date does not exist. A text without a year takes the first year that puts it at or after
    `now` minus one day (P5.2)."""
    if not isinstance(text, str) or not text.strip():
        return None
    tzi = zone(tz)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    s = " ".join(text.split())
    for pattern in patterns:
        rx, names = _regex(pattern)
        m = rx.fullmatch(s)
        if m is None:
            continue
        f = _fields(m, names)
        if f is None or "month" not in f or "day" not in f:
            continue
        if "hour12" in f:
            h = int(f["hour12"])
            if not 1 <= h <= 12:
                continue
            hour = (h % 12) + (12 if f.get("ampm") == "pm" else 0)
        elif "hour24" in f:
            hour = int(f["hour24"])
            if "ampm" in f and 1 <= hour <= 12:  # "9:30 PM" written with H
                hour = (hour % 12) + (12 if f["ampm"] == "pm" else 0)
        else:
            hour = 0
        minute = int(f.get("minute", 0))
        if "year" in f:
            try:
                return datetime(int(f["year"]), int(f["month"]), int(f["day"]), hour, minute, tzinfo=tzi)
            except ValueError:
                continue
        floor = now - timedelta(days=1)
        local_year = now.astimezone(tzi).year
        for year in range(local_year - 1, local_year + 9):
            try:
                cand = datetime(year, int(f["month"]), int(f["day"]), hour, minute, tzinfo=tzi)
            except ValueError:                    # Feb 29 in a common year, or no such day
                continue
            if cand >= floor:
                return cand
    return None


# ------------------------------------------------------------------ ISO input and the scheduler window

def parse_iso(value) -> datetime:
    """An ISO 8601 date-time WITH an offset (Z or ±HH:MM) → an aware datetime. ValueError naming the problem."""
    if not isinstance(value, str):
        raise ValueError("invalid value: not an ISO 8601 date-time")
    m = _ISO.fullmatch(value.strip())
    if m is None:
        raise ValueError("invalid value: not an ISO 8601 date-time (e.g. 2027-01-05T10:00:00+05:30)")
    if m.group(8) is None:
        raise ValueError("invalid value: give an offset")
    try:
        dt = datetime.fromisoformat(value.strip().replace("t", "T").replace("z", "Z"))
    except ValueError:
        raise ValueError("invalid value: not a valid date-time") from None
    if dt.tzinfo is None:                         # cannot happen with the regex; kept for safety
        raise ValueError("invalid value: give an offset")
    return dt


def _span(seconds: int) -> str:
    if seconds >= 86400 and seconds % 86400 == 0:
        n, unit = seconds // 86400, "day"
    elif seconds % 60 == 0:
        n, unit = seconds // 60, "minute"
    else:
        n, unit = seconds, "second"
    return f"{n} {unit}{'' if n == 1 else 's'}"


def check_window_spec(window) -> None:
    """ValueError unless `window` is {min_ahead_s, max_ahead_s, step_minutes?} with sane values."""
    if not isinstance(window, dict) or set(window) - {"min_ahead_s", "max_ahead_s", "step_minutes"} \
            or not {"min_ahead_s", "max_ahead_s"} <= set(window):
        raise ValueError("datetime_window must be {min_ahead_s, max_ahead_s, step_minutes?}")
    lo, hi = window["min_ahead_s"], window["max_ahead_s"]
    for k, v in (("min_ahead_s", lo), ("max_ahead_s", hi)):
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10 * 365 * 86400:
            raise ValueError(f"datetime_window.{k} must be a whole number of seconds from 0 to ten years")
    if lo > hi:
        raise ValueError("datetime_window: min_ahead_s is above max_ahead_s")
    if "step_minutes" in window:
        st = window["step_minutes"]
        if isinstance(st, bool) or not isinstance(st, int) or not 1 <= st <= 60 or 60 % st:
            raise ValueError("datetime_window.step_minutes must divide 60 (1, 5, 10, 15, 30, 60 …)")


def check_window(value: str, window: dict, now: datetime, grace_s: int = 0) -> str:
    """P5.2: `value` must be an ISO 8601 date-time with an offset, seconds 0, on the window's step and inside
    [now + min_ahead_s - grace_s, now + max_ahead_s] → canonical UTC `YYYY-MM-DDTHH:MM:00Z`. ValueError with the
    rule otherwise ("invalid value: …" or "must …")."""
    check_window_spec(window)
    dt = parse_iso(value)
    if dt.second or dt.microsecond:
        raise ValueError("invalid value: seconds must be 0")
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    step = window.get("step_minutes")
    if step and step > 1:
        # every real offset is a multiple of 15 minutes, so the step is the same in UTC and in local time
        if dt.astimezone(timezone.utc).minute % step:
            if step == 15:
                raise ValueError("must be on a quarter hour (:00, :15, :30, :45)")
            marks = ", ".join(f":{m:02d}" for m in range(0, 60, step))
            raise ValueError(f"must be on a multiple of {step} minutes ({marks})")
    ahead = (dt - now).total_seconds()
    lo = max(0, int(window["min_ahead_s"]) - max(0, int(grace_s or 0)))
    if ahead < lo:
        raise ValueError(f"must be at least {_span(lo)} ahead")
    if ahead > int(window["max_ahead_s"]):
        raise ValueError(f"must be at most {_span(int(window['max_ahead_s']))} ahead")
    return utc_text(dt, seconds=False)
