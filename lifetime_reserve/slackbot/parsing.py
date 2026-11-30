"""Pure command/date parsing for the Slack layer — no network, no I/O.

Turns Slack command text into `reserve.py` CLI args, used by the Events API dispatcher
(`@mention` in channel + DM).
"""

import re
from datetime import date, datetime, timedelta

WEEKDAY_MAP = {
    "mon": 0, "monday": 0,
    "tue": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}
WEEKDAY_PATTERN = re.compile(
    r"\b(monday|mon|tuesday|tue|wednesday|wed|thursday|thu|friday|fri|saturday|sat|sunday|sun)\b",
    re.IGNORECASE,
)

MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
# Longest-first so alternation prefers the full name over an abbreviation that happens
# to be a prefix of it (the trailing \b would reject the partial match anyway, but this
# keeps the pattern's intent obvious).
_MONTH_PATTERN = "|".join(sorted(MONTH_MAP, key=len, reverse=True))
MONTH_DAY_RE = re.compile(
    r"\b(" + _MONTH_PATTERN + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s*(\d{4}))?",
    re.IGNORECASE,
)
DAY_MONTH_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + _MONTH_PATTERN + r")\b(?:,?\s*(\d{4}))?",
    re.IGNORECASE,
)
# US-style MM/DD or MM-DD, optional 2- or 4-digit year. Tried only after ISO and
# month-name formats, so it can never re-consume a YYYY-MM-DD date.
NUMERIC_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b")


# Signature some Slack clients append on its own line, e.g. "*Sent using* Claude".
SIGNATURE_RE = re.compile(r"\s*[*_]?Sent using[*_]?\s.*$", re.IGNORECASE | re.DOTALL)


def strip_mention(text: str) -> str:
    """Remove a leading <@USERID> mention (with optional |label) and any client-appended
    signature line from app_mention text."""
    text = SIGNATURE_RE.sub("", text)
    return re.sub(r"^\s*<@[A-Z0-9]+(?:\|[^>]*)?>\s*", "", text)


def _infer_year(month, day, today):
    """First valid (month, day) strictly after `today`, trying this year and then up
    to 8 years forward. The forward search (rather than a flat +1) is what makes
    Feb 29 work when neither this year nor next year is a leap year."""
    for candidate_year in range(today.year, today.year + 9):
        try:
            d = date(candidate_year, month, day)
        except ValueError:
            continue  # e.g. Feb 29 in a non-leap year
        if d > today:
            return d
    return None


def parse_date_token(text):
    """Return a date parsed from `text`. Accepts, in order of preference:
    YYYY-MM-DD, `today`/`tomorrow`, a month name + day (`Nov 27`, `27 November`,
    optionally with an explicit year), a numeric MM/DD or MM/DD/YYYY date, or a
    weekday name. Numeric dates are always MM/DD (US-style) — never DD/MM.

    When no year is given, the result rolls forward to the next year it would be
    strictly in the future (same rule the weekday case already applied for a
    same-weekday-as-today match, since same-day booking isn't allowed)."""
    today = date.today()

    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", text)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass

    if re.search(r"\btoday\b", text, re.IGNORECASE):
        return today
    if re.search(r"\btomorrow\b", text, re.IGNORECASE):
        return today + timedelta(days=1)

    for rx, order in ((MONTH_DAY_RE, "month_day"), (DAY_MONTH_RE, "day_month")):
        m = rx.search(text)
        if not m:
            continue
        if order == "month_day":
            month_s, day_s, year_s = m.group(1), m.group(2), m.group(3)
        else:
            day_s, month_s, year_s = m.group(1), m.group(2), m.group(3)
        month = MONTH_MAP[month_s.lower()]
        day = int(day_s)
        if year_s:
            try:
                return date(int(year_s), month, day)  # explicit year: take literally
            except ValueError:
                return None  # e.g. "nov 31 2026"
        inferred = _infer_year(month, day, today)
        if inferred:
            return inferred

    m = NUMERIC_DATE_RE.search(text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        if m.group(3):
            year = int(m.group(3))
            if year < 100:
                year += 2000
            try:
                return date(year, month, day)
            except ValueError:
                return None
        inferred = _infer_year(month, day, today)
        if inferred:
            return inferred

    m = WEEKDAY_PATTERN.search(text)
    if m:
        target_wd = WEEKDAY_MAP[m.group(1).lower()]
        delta = (target_wd - today.weekday()) % 7
        if delta == 0:
            delta = 7
        return today + timedelta(days=delta)
    return None


def parse_command_text(text):
    """Parse Slack command text into (args, label, verbose).

    Append 'verbose' to the command to see full log output, or '2h' (with a date) to
    book the two-hour window across both accounts instead of one hour.
    Date can be YYYY-MM-DD, a weekday name, a month/day (`Nov 27`, `11/27`), or
    `today`/`tomorrow` — see `parse_date_token`.
    Returns (None, error_message, False) on parse failure.
    """
    text = text.strip()
    verbose = bool(re.search(r"\bverbose\b", text, re.IGNORECASE))
    text = re.sub(r"\bverbose\b", "", text, flags=re.IGNORECASE).strip()
    two_hour = bool(re.search(r"\b2h\b", text, re.IGNORECASE))
    text = re.sub(r"\b2h\b", "", text, flags=re.IGNORECASE).strip()

    if not text:
        if two_hour:
            return None, ("`2h` needs a date — e.g. `reserve sat 2h` or "
                          "`reserve 2026-12-06 2h`"), False
        return ["--auto"], "Auto-reserve (day 8)", verbose

    target_date = parse_date_token(text)
    date_str = target_date.strftime("%Y-%m-%d") if target_date else None
    date_label = target_date.strftime("%a %b %-d") if target_date else None

    time_m = re.search(r"\b(\d{1,2}:\d{2}(?:\s*[AaPp][Mm])?)\b", text)
    time_str = None
    if time_m:
        raw = time_m.group(1).strip()
        try:
            fmt = "%I:%M%p" if re.search(r"[AaPp][Mm]", raw) else "%H:%M"
            time_str = datetime.strptime(raw.upper().replace(" ", ""), fmt).strftime("%H:%M")
        except ValueError:
            pass

    if two_hour and date_str and time_str:
        return None, ("`2h` books the fixed two-hour window — give just the date, e.g. "
                      f"`reserve {date_label.split()[0].lower()} 2h`"), False
    if two_hour and date_str:
        return ["--date", date_str, "--two-hour"], f"Book 2 h on {date_label}", verbose
    if date_str and time_str:
        return ["--slot", f"{date_str} {time_str}"], f"Book {date_label} at {time_str}", verbose
    if date_str:
        return ["--date", date_str], f"Book best slot on {date_label}", verbose
    return None, (
        f'Could not parse: `{text}`\n'
        "Usage (@mention me or DM me): `reserve`, `reserve <date>`, "
        "`reserve <date> HH:MM`, or `reserve <date> 2h` (two hours, both accounts)\n"
        "Date can be `YYYY-MM-DD`, a weekday name (`Mon`, `Tuesday`, ...), a month/day "
        "(`Nov 27`, `11/27`), or `today`/`tomorrow`"
    ), False
