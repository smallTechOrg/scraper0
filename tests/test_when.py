"""core/when.py (spec/local-runner.md P5.2, P5.3): every pattern token both ways, [literal] text, English names under
a non-English locale, the year rule across New Year, and the scheduler window (check_window). Offline."""
import locale
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from scraper0.core import when

IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")
UTC = timezone.utc
# 2027-01-05 04:30 UTC = Tuesday 10:00 in Kolkata, Monday 23:30 in New York
INSTANT = datetime(2027, 1, 5, 4, 30, tzinfo=UTC)
WINDOW = {"min_ahead_s": 3600, "max_ahead_s": 7776000, "step_minutes": 15}


# ------------------------------------------------------------------ tokens, both ways

@pytest.mark.parametrize("token,ist,ny", [
    ("YYYY", "2027", "2027"),
    ("MM", "01", "01"),
    ("M", "1", "1"),
    ("DD", "05", "04"),
    ("D", "5", "4"),
    ("HH", "10", "23"),
    ("H", "10", "23"),
    ("hh", "10", "11"),
    ("h", "10", "11"),
    ("mm", "00", "30"),
    ("A", "AM", "PM"),
    ("a", "am", "pm"),
    ("MMM", "Jan", "Jan"),
    ("MMMM", "January", "January"),
    ("ddd", "Tue", "Mon"),
    ("dddd", "Tuesday", "Monday"),
])
def test_format_each_token(token, ist, ny):
    assert when.format_local(INSTANT, token, IST) == ist
    assert when.format_local(INSTANT, token, NY) == ny


def test_format_single_digit_and_midnight_noon():
    t = datetime(2027, 3, 7, 0, 5, tzinfo=IST)
    assert when.format_local(t, "M/D H:mm h A", IST) == "3/7 0:05 12 AM"
    noon = datetime(2027, 3, 7, 12, 0, tzinfo=IST)
    assert when.format_local(noon, "hh:mm A", IST) == "12:00 PM"
    assert when.format_local(datetime(2027, 3, 7, 21, 9, tzinfo=IST), "HH:mm hh a", IST) == "21:09 09 pm"


@pytest.mark.parametrize("pattern", [
    "MM/DD/YYYY", "h:mm A", "ddd, MMM D, YYYY [at] h:mm A", "MMM D, YYYY, h:mm A", "dddd, MMMM D YYYY HH:mm",
    "YYYY-MM-DD HH:mm", "D MMM YYYY, hh:mm a",
])
@pytest.mark.parametrize("tz", [IST, NY])
def test_format_then_parse_is_the_same_instant(pattern, tz):
    shown = when.format_local(INSTANT, pattern, tz)
    if "D" not in pattern:                       # a time alone has no date to parse back
        assert shown == INSTANT.astimezone(tz).strftime("%-I:%M ") + ("AM" if INSTANT.astimezone(tz).hour < 12
                                                                      else "PM")
        return
    if "h" not in pattern.lower():               # a date alone parses back to midnight of that day
        back = when.parse_local(shown, [pattern], tz, INSTANT - timedelta(days=3))
        assert back == datetime.combine(INSTANT.astimezone(tz).date(), datetime.min.time(), tzinfo=tz)
        return
    back = when.parse_local(shown, [pattern], tz, INSTANT - timedelta(days=3))
    assert back is not None and back == INSTANT
    assert back.utcoffset() == INSTANT.astimezone(tz).utcoffset()


def test_parse_each_token_kind():
    now = datetime(2026, 12, 20, tzinfo=UTC)
    got = when.parse_local("Tue, Jan 5, 2027 at 10:00 AM", ["ddd, MMM D, YYYY [at] h:mm A"], IST, now)
    assert got == datetime(2027, 1, 5, 10, 0, tzinfo=IST)
    assert when.parse_local("01/05/2027 23:30", ["MM/DD/YYYY HH:mm"], NY, now) == datetime(2027, 1, 5, 23, 30,
                                                                                           tzinfo=NY)
    assert when.parse_local("Tuesday, January 5 2027 9:05 pm", ["dddd, MMMM D YYYY h:mm a"], IST, now) == \
        datetime(2027, 1, 5, 21, 5, tzinfo=IST)
    assert when.parse_local("5 Jan 2027, 12:15 AM", ["D MMM YYYY, hh:mm A"], IST, now) == \
        datetime(2027, 1, 5, 0, 15, tzinfo=IST)


def test_literal_text_in_brackets_and_words_must_be_bracketed():
    assert when.format_local(INSTANT, "[Scheduled for] MMM D [at] h:mm A", IST) == "Scheduled for Jan 5 at 10:00 AM"
    with pytest.raises(ValueError, match="unknown token"):
        when.check_pattern("MMM D at h:mm A")    # "at": 'a' is a token, 't' is not
    with pytest.raises(ValueError, match="unclosed"):
        when.check_pattern("MMM D [at h:mm")
    with pytest.raises(ValueError):
        when.check_pattern("")
    when.check_pattern("ddd, MMM D, YYYY [at] h:mm A")


def test_parse_is_lenient_on_case_and_whitespace_and_strict_on_the_rest():
    now = datetime(2026, 12, 20, tzinfo=UTC)
    pat = ["MMM D, YYYY, h:mm A"]
    want = datetime(2027, 1, 5, 10, 0, tzinfo=IST)
    assert when.parse_local("  jan 5,  2027,\u202f10:00 am ", pat, IST, now) == want
    assert when.parse_local("Jan 5, 2027, 10:00\u202fAM", pat, IST, now) == want     # narrow no-break space
    assert when.parse_local("Jan 5, 2027, 13:00 AM", pat, IST, now) is None          # no 13 o'clock
    assert when.parse_local("Feb 30, 2027, 10:00 AM", pat, IST, now) is None         # no such day
    assert when.parse_local("Scheduled Jan 5", pat, IST, now) is None
    assert when.parse_local("", pat, IST, now) is None


def test_first_matching_pattern_wins():
    now = datetime(2026, 12, 20, tzinfo=UTC)
    pats = ["ddd, MMM D, YYYY [at] h:mm A", "MMM D, YYYY, h:mm A", "ddd, MMM D [at] h:mm A", "MMM D [at] h:mm A"]
    assert when.parse_local("Jan 5, 2027, 10:00 AM", pats, IST, now) == datetime(2027, 1, 5, 10, tzinfo=IST)
    assert when.parse_local("Jan 5 at 10:00 AM", pats, IST, now) == datetime(2027, 1, 5, 10, tzinfo=IST)


def test_english_names_under_a_non_english_locale():
    old = locale.setlocale(locale.LC_TIME)
    changed = False
    for name in ("de_DE.UTF-8", "fr_FR.UTF-8", "es_ES.UTF-8", "de_DE", "fr_FR"):
        try:
            locale.setlocale(locale.LC_TIME, name)
            changed = True
            break
        except locale.Error:
            continue
    try:
        if changed:                              # strftime itself now answers in another language
            assert datetime(2027, 3, 1).strftime("%B") != "March" or locale.setlocale(locale.LC_TIME) == "C"
        assert when.format_local(INSTANT, "dddd MMMM ddd MMM A", IST) == "Tuesday January Tue Jan AM"
        assert when.parse_local("Tuesday January 5 2027 10:00", ["dddd MMMM D YYYY HH:mm"], IST,
                                datetime(2026, 12, 1, tzinfo=UTC)) == datetime(2027, 1, 5, 10, tzinfo=IST)
    finally:
        locale.setlocale(locale.LC_TIME, old)


# ------------------------------------------------------------------ the year rule (P5.2)

def test_year_rule_across_new_year():
    pats = ["MMM D [at] h:mm A"]
    late_dec = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    assert when.parse_local("Jan 3 at 10:00 AM", pats, IST, late_dec) == datetime(2027, 1, 3, 10, tzinfo=IST)
    assert when.parse_local("Dec 31 at 9:00 AM", pats, IST, late_dec) == datetime(2026, 12, 31, 9, tzinfo=IST)
    # just after New Year: a time shown for Dec 31 (within the last day) is last year's, not next year's
    new_year = datetime(2027, 1, 1, 0, 30, tzinfo=IST)
    assert when.parse_local("Dec 31 at 11:00 PM", pats, IST, new_year) == datetime(2026, 12, 31, 23, tzinfo=IST)
    # more than a day in the past: next year
    assert when.parse_local("Dec 29 at 11:00 PM", pats, IST, new_year) == datetime(2027, 12, 29, 23, tzinfo=IST)


def test_year_rule_feb_29_takes_the_next_leap_year():
    now = datetime(2027, 3, 1, tzinfo=UTC)
    assert when.parse_local("Feb 29 at 10:00 AM", ["MMM D [at] h:mm A"], IST, now) == \
        datetime(2028, 2, 29, 10, tzinfo=IST)


# ------------------------------------------------------------------ check_window (P5.2)

NOW = datetime(2027, 1, 5, 10, 1, tzinfo=UTC)


def test_window_59_minutes_refused_60_accepted():
    with pytest.raises(ValueError, match="at least 60 minutes ahead"):
        when.check_window("2027-01-05T11:00:00Z", WINDOW, NOW)                    # 59 minutes
    exact = datetime(2027, 1, 5, 10, 0, tzinfo=UTC)
    assert when.check_window("2027-01-05T11:00:00Z", WINDOW, exact) == "2027-01-05T11:00:00Z"   # 60 minutes


def test_window_90_days_and_a_minute_refused():
    now = datetime(2027, 1, 5, 10, 14, tzinfo=UTC)
    assert when.check_window("2027-04-05T10:00:00Z", WINDOW, now)                 # inside
    with pytest.raises(ValueError, match="at most 90 days ahead"):
        when.check_window("2027-04-05T10:15:00Z", WINDOW, now)                    # 90 days + 1 minute
    edge = datetime(2027, 1, 5, 10, 15, tzinfo=UTC)
    assert when.check_window("2027-04-05T10:15:00Z", WINDOW, edge) == "2027-04-05T10:15:00Z"    # exactly 90 days


def test_window_quarter_hour_and_seconds():
    with pytest.raises(ValueError, match=r"quarter hour \(:00, :15, :30, :45\)"):
        when.check_window("2027-01-06T10:07:00Z", WINDOW, NOW)
    with pytest.raises(ValueError, match="seconds must be 0"):
        when.check_window("2027-01-06T10:15:30Z", WINDOW, NOW)
    with pytest.raises(ValueError, match="multiple of 30 minutes"):
        when.check_window("2027-01-06T10:15:00Z", {**WINDOW, "step_minutes": 30}, NOW)
    assert when.check_window("2027-01-06T10:15:00.000Z", WINDOW, NOW) == "2027-01-06T10:15:00Z"


def test_window_naive_time_refused_and_garbage_refused():
    with pytest.raises(ValueError, match="give an offset"):
        when.check_window("2027-01-06T10:15:00", WINDOW, NOW)
    with pytest.raises(ValueError, match="give an offset"):
        when.check_window("2027-01-06T10:15", WINDOW, NOW)
    for bad in ("tomorrow", "2027-01-06 10:15:00Z", "2027-13-06T10:15:00Z", "", None, 12):
        with pytest.raises(ValueError, match="invalid value"):
            when.check_window(bad, WINDOW, NOW)


def test_window_offset_input_becomes_canonical_utc():
    assert when.check_window("2027-01-06T10:00:00+05:30", WINDOW, NOW) == "2027-01-06T04:30:00Z"
    assert when.check_window("2027-01-06T10:00-05:00", WINDOW, NOW) == "2027-01-06T15:00:00Z"
    # canonical output passes again unchanged
    assert when.check_window("2027-01-06T04:30:00Z", WINDOW, NOW) == "2027-01-06T04:30:00Z"


def test_window_grace_lowers_only_the_lower_bound():
    now = datetime(2027, 1, 5, 10, 14, tzinfo=UTC)
    with pytest.raises(ValueError, match="at least 60 minutes"):
        when.check_window("2027-01-05T11:00:00Z", WINDOW, now)                    # 46 minutes, no grace
    assert when.check_window("2027-01-05T11:00:00Z", WINDOW, now, grace_s=900) == "2027-01-05T11:00:00Z"
    with pytest.raises(ValueError, match="at least 45 minutes"):
        when.check_window("2027-01-05T10:45:00Z", WINDOW, now, grace_s=900)       # 31 minutes
    with pytest.raises(ValueError, match="at most 90 days"):
        when.check_window("2027-04-05T10:30:00Z", WINDOW, now, grace_s=900)       # the upper bound is unchanged


def test_window_spec_checked():
    for bad in ({}, {"min_ahead_s": 10}, {"min_ahead_s": 10, "max_ahead_s": 5},
                {"min_ahead_s": 0, "max_ahead_s": 5, "step_minutes": 7}, {"min_ahead_s": -1, "max_ahead_s": 5},
                {"min_ahead_s": 0, "max_ahead_s": 5, "extra": 1}, {"min_ahead_s": True, "max_ahead_s": 5}):
        with pytest.raises(ValueError):
            when.check_window_spec(bad)
    when.check_window_spec(WINDOW)


def test_naive_now_is_read_as_utc():
    assert when.check_window("2027-01-05T11:00:00Z", WINDOW, datetime(2027, 1, 5, 10, 0)) == "2027-01-05T11:00:00Z"


# ------------------------------------------------------------------ helpers

def test_zone_offset_and_local_zone():
    assert when.zone("Asia/Kolkata") == IST
    assert when.zone(IST) is IST
    assert when.zone(None) is not None
    assert when.local_zone() == datetime.now().astimezone().tzinfo
    with pytest.raises(ValueError):
        when.zone("Mars/Olympus")
    assert when.offset_text(INSTANT.astimezone(IST)) == "+05:30"
    assert when.offset_text(INSTANT.astimezone(NY)) == "-05:00"
    assert when.iso_local(INSTANT.astimezone(IST)) == "2027-01-05T10:00:00+05:30"
    assert when.utc_text(INSTANT.astimezone(IST)) == "2027-01-05T04:30:00Z"
    with pytest.raises(ValueError):
        when.format_local(datetime(2027, 1, 5), "YYYY", IST)        # a naive instant


def test_when_is_standard_library_only():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(when))
    mods = {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    mods |= {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert mods <= {"__future__", "re", "datetime", "zoneinfo"}


def test_literal_chars_counts_bracketed_text_spaces_and_punctuation():
    assert when.literal_chars("MM/DD/YYYY") == 2
    assert when.literal_chars("h:mm A") == 2
    assert when.literal_chars("ddd, MMM D [at] h:mm A") == 9
    assert when.literal_chars("[" + "x" * 50 + "]YYYY") == 50
    with pytest.raises(ValueError):
        when.literal_chars("YYYY [open")
