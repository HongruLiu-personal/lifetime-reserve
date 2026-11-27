from datetime import date, timedelta

import pytest

import lifetime_reserve.slackbot.parsing as parsing
from lifetime_reserve.slackbot.parsing import (
    parse_date_token, parse_command_text, strip_mention)

# Freeze "today" to Monday 2026-08-03 so weekday resolution is deterministic.
FROZEN_TODAY = date(2026, 8, 3)  # Monday


class _FrozenDate(date):
    @classmethod
    def today(cls):
        return FROZEN_TODAY


@pytest.fixture(autouse=True)
def freeze_today(monkeypatch):
    monkeypatch.setattr(parsing, "date", _FrozenDate)


# ── parse_date_token ─────────────────────────────────────────────────────────

def test_parse_iso_date():
    assert parse_date_token("2026-08-15") == date(2026, 8, 15)


def test_parse_weekday_forward():
    # Tue is the day after Monday 2026-08-03.
    assert parse_date_token("tue") == date(2026, 8, 4)
    assert parse_date_token("sunday") == date(2026, 8, 9)


def test_parse_same_weekday_rolls_forward_7():
    # "mon" on a Monday must roll to next Monday, not today (same-day booking disallowed).
    assert parse_date_token("mon") == date(2026, 8, 10)
    assert parse_date_token("monday") == date(2026, 8, 10)


def test_parse_junk_returns_none():
    assert parse_date_token("hello there") is None


def test_parse_next_weekday_same_as_bare_weekday():
    assert parse_date_token("next mon") == parse_date_token("mon")
    assert parse_date_token("next tuesday") == parse_date_token("tuesday")


# ── parse_date_token: month name + day ───────────────────────────────────────

def test_parse_month_name_day_no_year_future_this_year():
    # Frozen today is Aug 3 2026 — Nov 27 hasn't happened yet this year.
    assert parse_date_token("nov 27") == date(2026, 11, 27)
    assert parse_date_token("november 27") == date(2026, 11, 27)


def test_parse_month_name_day_ordinal_suffix():
    assert parse_date_token("november 27th") == date(2026, 11, 27)


def test_parse_day_then_month_name():
    assert parse_date_token("27 nov") == date(2026, 11, 27)


def test_parse_month_name_day_past_this_year_rolls_to_next_year():
    # Frozen today is Aug 3 2026 — Mar 16 already happened this year.
    assert parse_date_token("mar 16") == date(2027, 3, 16)


def test_parse_month_name_day_explicit_year_taken_literally():
    # Explicit year is never rolled forward, even if it's in the past.
    assert parse_date_token("nov 27 2025") == date(2025, 11, 27)
    assert parse_date_token("nov 27, 2026") == date(2026, 11, 27)


def test_parse_month_name_day_invalid_day_returns_none():
    assert parse_date_token("nov 31 2026") is None


# ── parse_date_token: numeric MM/DD ──────────────────────────────────────────

def test_parse_numeric_slash_no_year():
    assert parse_date_token("11/27") == date(2026, 11, 27)


def test_parse_numeric_dash_no_year():
    assert parse_date_token("11-27") == date(2026, 11, 27)


def test_parse_numeric_slash_with_4digit_year():
    assert parse_date_token("11/27/2026") == date(2026, 11, 27)


def test_parse_numeric_slash_with_2digit_year():
    assert parse_date_token("11/27/26") == date(2026, 11, 27)


def test_parse_numeric_is_month_slash_day_not_day_slash_month():
    # Always MM/DD (US-style) — never DD/MM.
    assert parse_date_token("3/16") == date(2027, 3, 16)


def test_parse_numeric_past_this_year_rolls_to_next_year():
    assert parse_date_token("3/16") == date(2027, 3, 16)


# ── parse_date_token: relative words ─────────────────────────────────────────

def test_parse_today():
    assert parse_date_token("today") == FROZEN_TODAY


def test_parse_tomorrow():
    assert parse_date_token("tomorrow") == FROZEN_TODAY + timedelta(days=1)


# ── parse_date_token: Feb 29 edge case ───────────────────────────────────────

def test_parse_feb29_no_year_rolls_to_next_leap_year():
    # Frozen today is 2026 (not leap); 2027 isn't leap either — next valid Feb 29 is 2028.
    assert parse_date_token("feb 29") == date(2028, 2, 29)


# ── parse_command_text ───────────────────────────────────────────────────────

def test_empty_is_auto():
    args, label, verbose = parse_command_text("")
    assert args == ["--auto"] and verbose is False


def test_date_only():
    args, label, verbose = parse_command_text("2026-08-15")
    assert args == ["--date", "2026-08-15"]


def test_date_and_time_24h():
    args, _, _ = parse_command_text("2026-08-15 07:00")
    assert args == ["--slot", "2026-08-15 07:00"]


def test_date_and_time_ampm():
    args, _, _ = parse_command_text("2026-08-15 7:00 AM")
    assert args == ["--slot", "2026-08-15 07:00"]


def test_verbose_detected_and_stripped():
    args, label, verbose = parse_command_text("2026-08-15 verbose")
    assert verbose is True
    assert args == ["--date", "2026-08-15"]


def test_weekday_command():
    args, _, _ = parse_command_text("tue")
    assert args == ["--date", "2026-08-04"]


def test_unparseable_returns_error():
    args, err, verbose = parse_command_text("zzzz")
    assert args is None
    assert "Could not parse" in err
    assert verbose is False


# ── strip_mention ────────────────────────────────────────────────────────────

def test_strip_leading_mention():
    assert strip_mention("<@U12345> reserve tue") == "reserve tue"


def test_strip_mention_no_mention_unchanged():
    assert strip_mention("reserve tue") == "reserve tue"


def test_strip_mention_only_leading():
    # A mention mid-string is left alone.
    assert strip_mention("hi <@U1> there") == "hi <@U1> there"
