"""Weekend two-hour booking: pair ranking, weekend policy, the two-leg engine, and the
2nd-account plumbing (cancel routing, config, reports, CLI, Slack `2h`)."""

from datetime import date, timedelta

import pytest
import requests

from lifetime_reserve import cli, modes
from lifetime_reserve.config import Config, ConfigError, validate_config
from lifetime_reserve.reports import build_auto_report, fmt_leg
from lifetime_reserve.slackbot.parsing import parse_command_text
from lifetime_reserve.slots import (
    complement_candidates, leg_key, rank_pairs, window_combos)
from tests.conftest import FakeClient, FakeResponse, make_slot, search_envelope

SECOND = {"username": "b@x", "password": "pw", "member_id": 222}
COMBOS = window_combos("7:00 AM", 120, [[60, 60], [90, 30], [30, 90]])


def cfg(**over):
    base = {"preferred_times": ["7:00 AM", "6:30 AM"],
            "preferred_courts": ["Court 3", "Court 2", "Court 1"],
            "retry_count": 4, "retry_delay_seconds": 0, "days_ahead": 8,
            "duration": 60, "member_ids": [111, 222], "second_account": SECOND}
    base.update(over)
    return Config.from_dict(base)


def http_error(status):
    return requests.HTTPError(str(status), response=FakeResponse(status_code=status))


def next_weekday(wd, after=None):
    """Next date (strictly after `after`, default today) whose weekday() == wd."""
    d = (after or date.today()) + timedelta(days=1)
    while d.weekday() != wd:
        d += timedelta(days=1)
    return d


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    sleeps = []
    monkeypatch.setattr(modes.time, "sleep", lambda s: sleeps.append(s))
    return sleeps


class DurClient(FakeClient):
    """FakeClient whose searches are keyed by duration: {minutes: [envelope, ...]}.
    A duration's last envelope repeats once its queue is down to one."""

    def __init__(self, by_duration=None, book_results=None, name="A", **kw):
        super().__init__(book_results=book_results, **kw)
        self.by_duration = {d: list(v) for d, v in (by_duration or {}).items()}
        self.name = name
        self.searched = []           # durations, in call order
        self.booked = []             # (time, court, minutes)

    def search_courts(self, club_id, sport, target_date, duration):
        self.searched.append(duration)
        q = self.by_duration.get(duration, [])
        env = (q.pop(0) if len(q) > 1 else q[0]) if q else search_envelope([])
        if isinstance(env, Exception):
            raise env
        return env

    def book_court(self, resource_id, start, duration):
        t, court = resource_id.split("|")          # env() ids are "time|court"
        self.booked.append((t, court, int(duration)))
        return super().book_court(resource_id, start, duration)


def env(*slots):
    return search_envelope([make_slot(t, c, f"{t}|{c}") for t, c in slots])


def slot(t, c):
    return make_slot(t, c, f"{t}|{c}")


# ── pure ranking ──────────────────────────────────────────────────────────────

def test_window_combos_lay_legs_end_to_end():
    assert COMBOS == [[("7:00 AM", 60), ("8:00 AM", 60)],
                      [("7:00 AM", 90), ("8:30 AM", 30)],
                      [("7:00 AM", 30), ("7:30 AM", 90)]]


def test_window_combos_skips_splits_that_miss_the_window():
    assert window_combos("7:00 AM", 120, [[60, 30]]) == []


def _names(pair):
    return [(s["time"], s["resourceName"], m) for s, m in pair["legs"]]


def test_rank_pairs_same_court_then_court_then_split():
    courts = ["Court 3", "Court 2", "Court 1"]
    by_d = {
        60: [slot("7:00 AM", "Court 2"), slot("8:00 AM", "Court 2"),
             slot("7:00 AM", "Court 3"), slot("8:00 AM", "Court 1")],
        90: [slot("7:00 AM", "Court 3"), slot("7:30 AM", "Court 3")],
        30: [slot("8:30 AM", "Court 3"), slot("7:00 AM", "Court 3")],
    }
    ranked = [_names(p) for p in rank_pairs(by_d, COMBOS, courts)]
    # Court 3 same-court pairs first, split order 90+30 before 30+90 (no 60+60 on C3)
    assert ranked[0] == [("7:00 AM", "Court 3", 90), ("8:30 AM", "Court 3", 30)]
    assert ranked[1] == [("7:00 AM", "Court 3", 30), ("7:30 AM", "Court 3", 90)]
    # then Court 2 same-court 60+60 — beats every mixed pair, even ones using Court 3
    assert ranked[2] == [("7:00 AM", "Court 2", 60), ("8:00 AM", "Court 2", 60)]
    assert all(p[0][1] != p[1][1] for p in ranked[3:])


def test_rank_pairs_split_breaks_ties_on_same_court():
    by_d = {60: [slot("7:00 AM", "Court 3"), slot("8:00 AM", "Court 3")],
            90: [slot("7:00 AM", "Court 3")], 30: [slot("8:30 AM", "Court 3")]}
    first = rank_pairs(by_d, COMBOS, ["Court 3"])[0]
    assert first["combo"] == 0                       # 60+60 over 90+30


def test_rank_pairs_court_beats_split():
    by_d = {60: [slot("7:00 AM", "Court 2"), slot("8:00 AM", "Court 2")],
            30: [slot("7:00 AM", "Court 3")], 90: [slot("7:30 AM", "Court 3")]}
    first = rank_pairs(by_d, COMBOS, ["Court 3", "Court 2"])[0]
    assert _names(first) == [("7:00 AM", "Court 3", 30), ("7:30 AM", "Court 3", 90)]


def test_rank_pairs_excludes_lost_legs():
    by_d = {60: [slot("7:00 AM", "Court 3"), slot("8:00 AM", "Court 3"),
                 slot("7:00 AM", "Court 2"), slot("8:00 AM", "Court 2")]}
    lost = {leg_key(slot("8:00 AM", "Court 3"), 60)}
    first = rank_pairs(by_d, COMBOS, ["Court 3", "Court 2"], exclude=lost)[0]
    assert _names(first) == [("7:00 AM", "Court 2", 60), ("8:00 AM", "Court 2", 60)]


def test_rank_pairs_none_when_window_not_coverable():
    assert rank_pairs({60: [slot("7:00 AM", "Court 3")]}, COMBOS, ["Court 3"]) == []


def test_complement_prefers_held_court():
    slots = [slot("8:00 AM", "Court 3"), slot("8:00 AM", "Court 1"), slot("9:00 AM", "Court 1")]
    out = complement_candidates(slots, "8:00 AM", 60, "Court 1", ["Court 3", "Court 1"])
    assert [s["resourceName"] for s in out] == ["Court 1", "Court 3"]


# ── weekend policy ────────────────────────────────────────────────────────────

SAT = next_weekday(5)
SUN = SAT + timedelta(days=1)
FRI = SAT - timedelta(days=1)


def res(d, minutes, member=111):
    return {"date_str": d.strftime("%Y-%m-%d"), "minutes": minutes, "member_id": member,
            "label": str(d)}


def mode(day, reservations=(), config=None):
    rs = list(reservations)
    return modes.decide_mode(config or cfg(), day, rs, {r["date_str"] for r in rs})


def test_saturday_is_a_two_hour_day():
    assert mode(SAT) == "two_hour"


def test_weekday_is_one_hour():
    assert mode(FRI) == "one_hour"


def test_sunday_one_hour_when_saturday_has_two_hours():
    assert mode(SUN, [res(SAT, 60), res(SAT, 60, 222)]) == "one_hour"
    assert mode(SUN, [res(SAT, 90), res(SAT, 30, 222)]) == "one_hour"


def test_sunday_two_hours_when_saturday_has_one_or_none():
    assert mode(SUN, [res(SAT, 60)]) == "two_hour"
    assert mode(SUN, [res(SAT, 30), res(SAT, 60, 222)]) == "two_hour"   # 90 < 120
    assert mode(SUN) == "two_hour"


def test_no_second_account_is_always_one_hour():
    assert mode(SAT, config=cfg(second_account=None)) == "one_hour"


def test_already_reserved_wins():
    assert mode(SAT, [res(SAT, 60)]) == "already_reserved"


def test_two_hour_days_are_configurable():
    assert mode(FRI, config=cfg(two_hour={"days": ["friday"]})) == "two_hour"
    assert mode(SAT, config=cfg(two_hour={"days": ["Sun"]})) == "one_hour"


def test_prepare_auto_decides_sunday_from_saturday_pre_9am():
    today = SUN - timedelta(days=8)
    c = FakeClient(reservations=[res(SAT, 60), res(SAT, 60, 222)])
    plan = modes.prepare_auto(c, cfg(), today=today)
    assert plan.mode == "one_hour"
    assert c.reservation_calls == [(today + timedelta(days=1), SUN)]   # one lookup


# ── engine ────────────────────────────────────────────────────────────────────

FULL = {60: [env(("7:00 AM", "Court 3"), ("8:00 AM", "Court 3"),
                 ("7:00 AM", "Court 2"), ("8:00 AM", "Court 2"))],
        90: [env()], 30: [env()]}


def run2(a, b, config=None, day=SAT):
    return modes.run_two_hour_day(a, b, config or cfg(), day)


def test_both_legs_book_on_the_same_court_one_per_account():
    a, b = DurClient(FULL), DurClient(FULL, name="B")
    r = run2(a, b)
    assert r["status"] == "both"
    assert a.booked == [("7:00 AM", "Court 3", 60)]
    assert b.booked == [("8:00 AM", "Court 3", 60)]
    assert [l["account"] for l in r["legs"]] == ["main", "2nd"]


def test_initial_searches_cover_every_split_duration_once():
    a, b = DurClient(FULL), DurClient(FULL, name="B")
    run2(a, b)
    assert sorted(a.searched + b.searched) == [30, 60, 90]
    assert a.searched[0] == 60                      # the 1 h list is fetched first


def test_no_pair_books_nothing():
    only7 = {60: [env(("7:00 AM", "Court 3"))]}
    a, b = DurClient(only7), DurClient(only7)
    r = run2(a, b)
    assert r["status"] == "no_pair"
    assert a.booked == [] and b.booked == []


def test_lost_leg_retries_complement_on_held_court_first():
    a = DurClient(FULL)
    b = DurClient({**FULL, 60: [env(("7:00 AM", "Court 3"), ("8:00 AM", "Court 3"),
                                    ("8:00 AM", "Court 2"))]},
                  book_results=[http_error(409)], name="B")
    # after B loses 8:00 C3, the re-search shows 8:00 on C2 and C1; held court is C3
    b.by_duration[60] = [b.by_duration[60][0],
                         env(("8:00 AM", "Court 1"), ("8:00 AM", "Court 2"))]
    r = run2(a, b)
    assert r["status"] == "both"
    assert a.booked == [("7:00 AM", "Court 3", 60)]            # never re-booked
    assert b.booked == [("8:00 AM", "Court 3", 60), ("8:00 AM", "Court 2", 60)]


def test_one_leg_lost_for_good_keeps_the_other_and_books_nothing_else():
    a = DurClient(FULL)
    b = DurClient(FULL, book_results=[http_error(409)] * 5, name="B")
    r = run2(a, b, cfg(retry_count=3))
    assert r["status"] == "one"
    assert r["legs"][0]["slot"]["time"] == "7:00 AM" and r["legs"][1] is None
    assert a.booked == [("7:00 AM", "Court 3", 60)]
    assert r["topup"] is None                                     # 60-min leg is enough


def test_both_lost_moves_to_next_pair_without_backoff(_no_sleep):
    a = DurClient(FULL, book_results=[http_error(409)])
    b = DurClient(FULL, book_results=[http_error(409)], name="B")
    r = run2(a, b)
    assert r["status"] == "both"
    assert a.booked[-1] == ("7:00 AM", "Court 2", 60)
    assert b.booked[-1] == ("8:00 AM", "Court 2", 60)
    assert _no_sleep == []


def test_server_error_retries_same_leg_after_delay(_no_sleep):
    a = DurClient(FULL)
    b = DurClient(FULL, book_results=[http_error(503)], name="B")
    r = run2(a, b, cfg(retry_delay_seconds=2))
    assert r["status"] == "both"
    assert b.booked == [("8:00 AM", "Court 3", 60)] * 2
    assert _no_sleep == [2]


def test_held_30_min_leg_tops_up_with_the_other_account():
    # Only a 90+30 pair exists on Court 3; the 90-min leg (main) is lost for good.
    by_d = {60: [env(("6:30 AM", "Court 1"), ("7:00 AM", "Court 1"))],
            90: [env(("7:00 AM", "Court 3"))], 30: [env(("8:30 AM", "Court 3"))]}
    a = DurClient(by_d, book_results=[http_error(409)])
    b = DurClient(by_d, name="B")
    r = run2(a, b, cfg(retry_count=2))
    assert r["status"] == "one" and r["legs"][1]["minutes"] == 30
    assert r["topup"]["account"] == "main"
    assert a.booked[-1] == ("7:00 AM", "Court 1", 60)            # main's normal hour


# ── run_auto integration ──────────────────────────────────────────────────────

def plan(m):
    return modes.AutoPlan(today=date.today(), mode=m)


def test_run_auto_two_hour_day_books_both():
    a, b = DurClient(FULL), DurClient(FULL, name="B")
    r = modes.run_auto(a, cfg(), plan=plan("two_hour"), client_b=b)
    assert r["status"] == "booked_two_hour"
    assert r["two_hour"]["status"] == "both"


def test_run_auto_no_pair_falls_back_to_one_hour_without_researching():
    only7 = {60: [env(("7:00 AM", "Court 3"))]}
    a, b = DurClient(only7), DurClient(only7, name="B")
    r = modes.run_auto(a, cfg(), plan=plan("two_hour"), client_b=b)
    assert r["status"] == "booked"
    assert r["two_hour"]["status"] == "no_pair"
    assert a.booked == [("7:00 AM", "Court 3", 60)] and b.booked == []
    assert a.searched.count(60) + b.searched.count(60) == 1        # reused the 1 h list


def test_run_auto_two_hour_without_second_login_books_one_hour():
    a = DurClient(FULL)
    r = modes.run_auto(a, cfg(), plan=plan("two_hour"), client_b=None)
    assert r["status"] == "booked" and r["two_hour"] is None


def test_run_auto_one_hour_day_never_touches_second_account():
    a, b = DurClient(FULL), DurClient(FULL, name="B")
    r = modes.run_auto(a, cfg(), plan=plan("one_hour"), client_b=b)
    assert r["status"] == "booked"
    assert b.searched == [] and b.booked == []


def test_run_date_two_hour_requires_second_account():
    with pytest.raises(ConfigError):
        modes.run_date_two_hour(DurClient(), None, cfg(second_account=None), "2026-12-05")


# ── cancel routing ────────────────────────────────────────────────────────────

def test_cancel_routes_second_member_to_second_login():
    a = FakeClient(reservations=[
        {"attendee_id": "MINE", "label": "mine", "member_id": 111},
        {"attendee_id": "HERS", "label": "hers", "member_id": 222}])
    b = FakeClient()
    _, _, cancelled, found = modes.run_cancel(a, cfg(), "2026-12-05", get_client_b=lambda: b)
    assert cancelled == ["mine", "hers"] and found == 2
    assert a.cancelled == ["MINE"] and b.cancelled == ["HERS"]


def test_cancel_takes_attendee_id_from_second_logins_own_view():
    """Live finding: the main login lists the 2nd member's booking WITHOUT a cancel id
    (empty registeredMembers); only the 2nd login's own view carries it."""
    a = FakeClient(reservations=[
        {"attendee_id": None, "reg_id": "REG9", "label": "hers", "member_id": 222}])
    b = FakeClient(reservations=[
        {"attendee_id": "HERS-ID", "reg_id": "REG9", "label": "hers", "member_id": 222}])
    _, _, cancelled, found = modes.run_cancel(a, cfg(), "2026-12-08", get_client_b=lambda: b)
    assert cancelled == ["hers"] and found == 1
    assert b.cancelled == ["HERS-ID"] and a.cancelled == []


def test_cancel_second_member_without_second_login_reports_missing_id():
    a = FakeClient(reservations=[
        {"attendee_id": None, "reg_id": "REG9", "label": "hers", "member_id": 222}])
    _, _, cancelled, found = modes.run_cancel(a, cfg(), "2026-12-08", get_client_b=lambda: None)
    assert cancelled == [] and found == 1


def test_cancel_falls_back_to_main_login_when_second_rejects():
    a = FakeClient(reservations=[{"attendee_id": "HERS", "label": "hers", "member_id": 222}])

    class Rejects(FakeClient):
        def cancel_attendee(self, attendee_id):
            raise http_error(403)

    _, _, cancelled, _ = modes.run_cancel(a, cfg(), "2026-12-05",
                                          get_client_b=lambda: Rejects())
    assert cancelled == ["hers"] and a.cancelled == ["HERS"]


def test_cancel_uses_main_login_when_second_login_unavailable():
    a = FakeClient(reservations=[{"attendee_id": "HERS", "label": "hers", "member_id": 222}])
    _, _, cancelled, _ = modes.run_cancel(a, cfg(), "2026-12-05", get_client_b=lambda: None)
    assert cancelled == ["hers"] and a.cancelled == ["HERS"]


def test_cancel_does_not_log_in_second_account_for_main_reservations():
    a = FakeClient(reservations=[{"attendee_id": "MINE", "label": "mine", "member_id": 111}])
    calls = []
    modes.run_cancel(a, cfg(), "2026-12-05", get_client_b=lambda: calls.append(1))
    assert calls == []


# ── config ────────────────────────────────────────────────────────────────────

BASE = {"username": "u", "password": "p", "club_id": "36", "sport": "x",
        "duration": 60, "days_ahead": 8}


def test_config_second_account_needs_its_own_login():
    with pytest.raises(ConfigError, match="password"):
        validate_config({**BASE, "second_account": {"username": "b", "member_id": 2}})


def test_config_rejects_split_over_90_or_not_summing():
    with pytest.raises(ConfigError):
        validate_config({**BASE, "two_hour": {"splits": [[120, 0]]}})
    with pytest.raises(ConfigError):
        validate_config({**BASE, "two_hour": {"splits": [[60, 30]]}})


def test_config_two_hour_defaults_merge():
    c = Config.from_dict({"two_hour": {"days": ["Sun"]}})
    th = c.two_hour_settings()
    assert th["days"] == ["Sun"] and th["window_start"] == "7:00 AM"
    assert not c.has_second_account


# ── reservations parsing ──────────────────────────────────────────────────────

def test_get_reservations_adds_member_minutes_and_name_for_households():
    from lifetime_reserve.api.client import LifetimeClient
    from tests.conftest import FakeSession
    s = FakeSession().queue("GET", FakeResponse({"results": [{
        "start": "2026-12-05T07:00:00-05:00", "end": "2026-12-05T08:30:00-05:00",
        "memberId": 222, "memberName": "Wife", "location": "Indoor Pickleball Court 3, Fairfax",
        "registration": {"registeredMembers": [{"attendeeId": "X"}]}}]}))
    c = LifetimeClient(session=s)
    (r,) = c.get_reservations([111, 222], date(2026, 12, 1), date(2026, 12, 8))
    assert r["minutes"] == 90 and r["member_id"] == 222
    assert r["label"].endswith("(Wife)")


# ── reports ───────────────────────────────────────────────────────────────────

LEG1 = {"slot": slot("7:00 AM", "Court 3"), "minutes": 60, "account": "main"}
LEG2 = {"slot": slot("8:00 AM", "Court 3"), "minutes": 60, "account": "2nd"}


def test_fmt_leg_spans():
    assert fmt_leg(LEG1) == "7:00–8:00 AM Court 3 (main)"
    assert fmt_leg({**LEG1, "minutes": 90}) == "7:00–8:30 AM Court 3 (main)"
    late = {"slot": slot("11:30 AM", "Court 1"), "minutes": 60, "account": "2nd"}
    assert fmt_leg(late) == "11:30 AM–12:30 PM Court 1 (2nd)"


def test_report_two_hours_booked():
    text = build_auto_report("booked_two_hour", SAT, None, [], ["x"],
                             two_hour={"status": "both", "legs": [LEG1, LEG2], "topup": None})
    assert "Booked 2 hours" in text and "8:00–9:00 AM Court 3 (2nd)" in text


def test_report_partial_and_fallback():
    part = build_auto_report("booked_partial", SAT, None, [], [],
                             two_hour={"status": "one", "legs": [LEG1, None], "topup": None})
    assert "part of the 2 hours" in part and "7:00–8:00 AM" in part
    fb = build_auto_report("booked", SAT, slot("7:00 AM", "Court 3"), [], [],
                           two_hour={"status": "no_pair", "legs": [None, None]})
    assert "no two-hour pair" in fb and "*Booked:* 7:00 AM Court 3" in fb


# ── CLI ───────────────────────────────────────────────────────────────────────

class _LoginClient:
    def __init__(self, fail=False):
        self.fail, self.token, self.logins = fail, None, []

    def login(self, u, p):
        self.logins.append(u)
        if self.fail:
            raise RuntimeError("bad creds")
        self.token = "T"


def test_accounts_second_logs_in_once_with_its_own_credentials(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)
    made = []
    acc = cli.Accounts(object(), cfg(), client_factory=lambda: made.append(_LoginClient())
                       or made[-1])
    assert acc.second() is made[0] and acc.second() is made[0]
    assert made[0].logins == ["b@x"]                 # never the main username


def test_accounts_second_login_failure_degrades_to_none(monkeypatch):
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)
    acc = cli.Accounts(object(), cfg(), client_factory=lambda: _LoginClient(fail=True))
    assert acc.second() is None


def test_accounts_without_second_account_never_logs_in():
    acc = cli.Accounts(object(), cfg(second_account=None),
                       client_factory=lambda: pytest.fail("should not build a client"))
    assert acc.second() is None


def test_two_hour_flag_requires_date(monkeypatch):
    monkeypatch.setattr(cli, "setup_file_logging", lambda: None)
    monkeypatch.setattr(cli, "load_config", lambda: cfg())
    with pytest.raises(SystemExit) as ei:
        cli.main(["--list", "--two-hour", "--no-notify"])
    assert ei.value.code == 1


# ── Slack `2h` ────────────────────────────────────────────────────────────────

def test_slack_2h_with_date():
    args, label, _ = parse_command_text("2026-12-05 2h")
    assert args == ["--date", "2026-12-05", "--two-hour"]
    assert label == "Book 2 h on Sat Dec 5"


def test_slack_without_2h_stays_one_hour():
    args, _, _ = parse_command_text("2026-12-05")
    assert args == ["--date", "2026-12-05"]


def test_slack_2h_needs_a_date_and_no_time():
    assert parse_command_text("2h")[0] is None
    assert parse_command_text("2026-12-05 07:00 2h")[0] is None


def test_slack_2h_through_mention_and_cli_parser():
    from lifetime_reserve.slackbot.events import build_command
    args, _, _ = build_command("<@U1> reserve 2026-12-06 2h verbose")
    ns = cli.parse_args(args + ["--no-notify"])
    assert ns.date == "2026-12-06" and ns.two_hour


def test_slack_signature_line_is_ignored():
    """Live finding: messages sent via the Claude Slack integration end with a
    '*Sent using* Claude' line, which used to break parsing."""
    from lifetime_reserve.slackbot.events import build_command
    assert build_command("<@U1> reserve 2h\n*Sent using* Claude")[1].startswith("`2h` needs a date")
    args, _, _ = build_command("<@U1> reserve 2026-12-06 2h\n*Sent using* Claude")
    assert args == ["--date", "2026-12-06", "--two-hour"]
    assert build_command("<@U1> list\n*Sent using* Claude")[0] == ["--list"]


def test_slack_signature_without_newline_or_with_underscores():
    from lifetime_reserve.slackbot.events import build_command
    assert build_command("<@U1> reserve 2h *Sent using* Claude")[1].startswith("`2h` needs a date")
    assert build_command("<@U1> list\n\n_Sent using_ Claude")[0] == ["--list"]
