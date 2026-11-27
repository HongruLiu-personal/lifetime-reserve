from lifetime_reserve.daterange import split_range_text


def test_split_word_to():
    assert split_range_text("2026-08-03 to 2026-08-10") == ("2026-08-03", "2026-08-10")


def test_split_word_to_case_insensitive():
    assert split_range_text("2026-08-03 TO 2026-08-10") == ("2026-08-03", "2026-08-10")


def test_split_dotdot():
    assert split_range_text("2026-08-03..2026-08-10") == ("2026-08-03", "2026-08-10")


def test_split_strips_whitespace():
    assert split_range_text("  2026-08-03   to   2026-08-10  ") == ("2026-08-03", "2026-08-10")


def test_split_no_separator_returns_none():
    assert split_range_text("2026-08-03") is None


def test_split_dangling_left_returns_none():
    assert split_range_text("to 2026-08-10") is None


def test_split_dangling_right_returns_none():
    assert split_range_text("2026-08-03 to") is None


def test_split_month_day_dash_not_mistaken_for_range():
    # "-" alone is never a range separator (it's load-bearing inside dates themselves).
    assert split_range_text("11-27") is None
