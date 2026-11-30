"""Mode handlers — the reservation engine's per-command logic.

Each handler takes a logged-in `LifetimeClient` and the config dict, and returns
structured results (dict or tuple) that the CLI turns into a report. Input-validation
failures raise `ValueError` / `ConfigError` — the library never calls `sys.exit`; the
CLI decides process exit. (`run_interactive` still exits on "nothing to do" because it
is inherently tty-bound.)
"""

import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import requests

from lifetime_reserve.config import ConfigError
from lifetime_reserve.daterange import split_range_text
from lifetime_reserve.slots import (
    collect_slots, to_api_time, auto_pick, pick_by_time, fmt_slots, rank_slots,
    window_combos, rank_pairs, complement_candidates, leg_key)

log = logging.getLogger(__name__)

# How many preferred slots to attempt on a single date before reporting failure.
# Bounds the damage if every candidate is rejected for an account-level reason
# (each rejected attempt leaves a pending registration behind).
MAX_BOOKING_ATTEMPTS = 5


def _slot_key(slot):
    """Identity of a slot across re-searches (resourceId changes per search response)."""
    return (slot["time"], slot.get("resourceName", ""))


def _next_candidate(slots, preferred_times, preferred_courts, tried):
    """Best preference-ranked slot we have not already failed on. None when exhausted."""
    for candidate in rank_slots(slots, preferred_times, preferred_courts):
        if _slot_key(candidate) not in tried:
            return candidate
    return None


def _book_best_available(client, config, target_date, slots, preferred_times=None):
    """Try preferred slots best-first until one is actually booked. Returns (slot, reason).

    A lost race on the best slot no longer sinks the whole date — the next preferred
    slot is attempted, up to MAX_BOOKING_ATTEMPTS. `reason` is None on success and
    carries the last failure otherwise. `preferred_times` narrows the search to specific
    times (a caller that asked for one exact time still gets every court at that time).
    """
    if preferred_times is None:
        preferred_times = config.preferred_times
    candidates = rank_slots(slots, preferred_times, config.preferred_courts)
    if not candidates:
        log.warning("No slots available at preferred times — skipping booking")
        return None, "no preferred time available"

    reason = None
    for slot in candidates[:MAX_BOOKING_ATTEMPTS]:
        log.info("Booking %s %s ...", slot["time"], slot["resourceName"])
        try:
            booking = client.book_court(slot["resourceId"], slot["start"], config.duration)
        except Exception as e:
            log.error("Booking failed: %s", e)
            reason = f"booking failed: {e}"
            continue
        log.info("Confirmed: regId=%s, status=%s, location=%s",
                 booking["regId"], booking["regStatus"], booking.get("location", ""))
        return slot, None
    return None, reason


def fetch_upcoming(client, config):
    """Fetch upcoming reservation labels for the horizon. Empty list on error / no member_ids."""
    member_ids = config.member_ids
    if not member_ids:
        return []
    days_ahead = config.days_ahead
    today = date.today()
    try:
        _, labels = client.reserved_dates_and_labels(
            member_ids,
            today + timedelta(days=1),
            today + timedelta(days=days_ahead),
        )
        return labels
    except Exception as e:
        log.warning("Could not fetch upcoming reservations: %s", e)
        return []


# ── Interactive prompts ────────────────────────────────────────────────────────

def prompt_date(days_ahead):
    print("\nWhich date would you like to book?")
    today = date.today()
    options = [today + timedelta(days=i) for i in range(1, 15)]
    for i, d in enumerate(options, 1):
        marker = " (default)" if (d - today).days == days_ahead else ""
        print(f"  {i}) {d.strftime('%A %Y-%m-%d')}{marker}")
    print(f"  or press Enter for default (+{days_ahead} days = {today + timedelta(days=days_ahead)})")

    while True:
        raw = input("Choice: ").strip()
        if raw == "":
            return today + timedelta(days=days_ahead)
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1]
        print("  Invalid — enter a number or press Enter.")


def prompt_slot(slots):
    if not slots:
        return None
    print("\nAvailable slots:")
    for i, s in enumerate(slots, 1):
        print(f"  {i}) {s['time']:>10}  {s['resourceName']}")
    while True:
        raw = input("Choose a slot (number): ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(slots):
            return slots[int(raw) - 1]
        print("  Invalid — enter a number from the list.")


# ── Mode handlers ──────────────────────────────────────────────────────────────

def run_interactive(client, config):
    club_id = config.club_id
    sport = config.sport
    duration = config.duration
    days_ahead = config.days_ahead

    target_date = prompt_date(days_ahead)
    log.info("Searching courts for %s ...", target_date.strftime("%A %Y-%m-%d"))
    result = client.search_courts(club_id, sport, target_date, duration)
    slots = collect_slots(result)
    if not slots:
        log.info("No courts available for %s", target_date)
        sys.exit(0)

    slot = prompt_slot(slots)
    if slot is None:
        print("No slot selected.")
        sys.exit(0)

    print(f"\nSelected: {slot['time']} — {slot['resourceName']}")
    if input("Confirm booking? [y/N] ").strip().lower() != "y":
        print("Cancelled.")
        return

    log.info("Booking %s %s ...", slot["time"], slot["resourceName"])
    booking = client.book_court(slot["resourceId"], slot["start"], duration)
    log.info("Confirmed: regId=%s, status=%s, location=%s",
             booking["regId"], booking["regStatus"], booking.get("location", ""))


def run_slot(client, config, slot_datetime_str):
    """Book a specific date/time directly. Returns (dt, booked_slot_or_None, reason_or_None).

    Raises ValueError on a malformed --slot string.
    """
    try:
        dt = datetime.strptime(slot_datetime_str, "%Y-%m-%d %H:%M")
    except ValueError:
        raise ValueError(
            "Invalid --slot format. Use: YYYY-MM-DD HH:MM (e.g. '2026-03-16 04:30')")

    target_date = dt.date()
    api_time = to_api_time(dt.strftime("%H:%M"))
    club_id = config.club_id
    sport = config.sport
    duration = config.duration

    log.info("Searching courts for %s at %s ...", target_date.strftime("%A %Y-%m-%d"), api_time)
    try:
        result = client.search_courts(club_id, sport, target_date, duration)
        slots = collect_slots(result)
    except Exception as e:
        log.error("Search failed: %s", e)
        return dt, None, f"search failed: {e}"

    slot = pick_by_time(slots, api_time)
    if slot is None:
        available = fmt_slots(slots) if slots else "none"
        log.error("No slot available at %s. Available: %s", api_time, available)
        return dt, None, f"slot not available (options: {available})"

    # Every court at the requested time, in court-preference order — losing one court
    # to a competitor should not fail the request while another court is still open.
    booked, reason = _book_best_available(
        client, config, target_date, slots, preferred_times=[api_time])
    return dt, booked, reason


# ── Weekend two-hour booking ───────────────────────────────────────────────────

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
ACCOUNTS = ("main", "2nd")      # leg 1 books on the main login, leg 2 on the second


def is_two_hour_day(config, day):
    """True when `day`'s weekday is one of `two_hour.days` (and a 2nd account exists)."""
    if not config.has_second_account:
        return False
    days = {d.strip().lower()[:3] for d in config.two_hour_settings()["days"]}
    return WEEKDAYS[day.weekday()] in days


def decide_mode(config, day8, reservations, reserved_dates):
    """Pick the day-8 mode before 9 AM: already_reserved | one_hour | two_hour.

    Only one day per weekend gets two hours, earliest first: walking back over the
    consecutive two-hour days before day 8 (Sat when day 8 is Sun), if any already
    holds the full window, day 8 only needs its usual hour. Every day keeps ≥ 1 hour.
    """
    if day8.strftime("%Y-%m-%d") in reserved_dates:
        return "already_reserved"
    if not is_two_hour_day(config, day8):
        return "one_hour"
    window = config.two_hour_settings()["window_minutes"]
    prev = day8 - timedelta(days=1)
    while is_two_hour_day(config, prev):
        prev_str = prev.strftime("%Y-%m-%d")
        minutes = sum(r.get("minutes") or 0 for r in reservations if r["date_str"] == prev_str)
        if minutes >= window:
            log.info("%s already has %d min — %s gets the usual hour",
                     prev.strftime("%a %Y-%m-%d"), minutes, day8.strftime("%a %Y-%m-%d"))
            return "one_hour"
        prev -= timedelta(days=1)
    return "two_hour"


@dataclass
class AutoPlan:
    """Everything `run_auto` needs that is knowable before 9 AM.

    Built by `prepare_auto` while the CLI is still waiting for --wait-until, so the
    reservation lookup (~0.6–1.4 s) and the weekend decision are off the 9 AM critical
    path.
    """
    today: date
    reserved_dates: set = field(default_factory=set)
    reservation_labels: list = field(default_factory=list)
    reservations: list = field(default_factory=list)
    mode: str = "one_hour"      # already_reserved | one_hour | two_hour


def prepare_auto(client, config, today=None):
    """Pre-9 AM work for --auto: look up existing reservations and decide the mode."""
    today = today or date.today()
    day8 = today + timedelta(days=config.days_ahead)
    member_ids = config.member_ids
    reservations = []
    if member_ids:
        reservations = client.get_reservations(
            member_ids, today + timedelta(days=1), day8)
    else:
        log.warning("member_ids not in config — skipping reservation check")
    reserved_dates = {r["date_str"] for r in reservations}
    if member_ids:
        log.info("Already reserved dates: %s", sorted(reserved_dates) or "none")
    mode = decide_mode(config, day8, reservations, reserved_dates)
    log.info("Plan for %s: %s", day8.strftime("%A %Y-%m-%d"), mode)
    return AutoPlan(today=today, reserved_dates=reserved_dates,
                    reservation_labels=[r["label"] for r in reservations],
                    reservations=reservations, mode=mode)


def _call(fn):
    try:
        return fn(), None
    except Exception as e:      # noqa: BLE001 — every failure is reported per-task
        return None, e


def _parallel(fns):
    """Run {key: zero-arg callable} concurrently → {key: (result, exception)}.

    Each LifetimeClient (and its requests.Session) is used by exactly one task at a
    time — callers must not hand the same client to two tasks.
    """
    if len(fns) == 1:
        (k, fn), = fns.items()
        return {k: _call(fn)}
    with ThreadPoolExecutor(max_workers=len(fns)) as ex:
        futures = {k: ex.submit(_call, fn) for k, fn in fns.items()}
        return {k: f.result() for k, f in futures.items()}


def search_durations(clients, config, target_date, durations):
    """Search several booking durations at once → {minutes: slots}. A failed search
    yields [] for that duration. Durations are spread across the clients; when there
    are more durations than clients, a client runs its share back to back."""
    durations = list(durations)
    by_client = {}
    for i, d in enumerate(durations):
        by_client.setdefault(i % len(clients), []).append(d)

    def run(ci):
        out = {}
        for d in by_client[ci]:
            try:
                out[d] = collect_slots(
                    clients[ci].search_courts(config.club_id, config.sport, target_date, d))
            except Exception as e:
                log.error("Search (%d min) failed: %s", d, e)
                out[d] = []
        return out

    merged = {}
    for result, _ in _parallel({ci: (lambda ci=ci: run(ci)) for ci in by_client}).values():
        merged.update(result or {})
    return merged


def _is_lost(err):
    """A 4xx means the slot is gone for good (or this booking is refused) — never retry it."""
    resp = getattr(err, "response", None)
    status = getattr(resp, "status_code", None)
    return isinstance(err, requests.HTTPError) and status is not None and status < 500


def _fmt_leg(slot, minutes):
    return f"{slot['time']} {slot.get('resourceName', '')} ({minutes} min)"


def _next_target(held, target, slots_by_duration, combos, courts, lost):
    """The legs to book next after a lost race, or None when nothing is left."""
    if held[0] or held[1]:
        h = 0 if held[0] else 1
        o = 1 - h
        slot, minutes = target[o]
        cands = complement_candidates(slots_by_duration.get(minutes, []), slot["time"],
                                      minutes, held[h]["slot"].get("resourceName"),
                                      courts, lost)
        if not cands:
            return None
        nxt = list(target)
        nxt[o] = (cands[0], minutes)
        return nxt
    pairs = rank_pairs(slots_by_duration, combos, courts, exclude=lost)
    return pairs[0]["legs"] if pairs else None


def book_two_hour(client_a, client_b, config, target_date, slots_by_duration,
                  search_clients=None):
    """Book the two-hour window as two legs, one per account, concurrently.

    Returns {"status": both | one | none | no_pair, "legs": [leg|None, leg|None],
    "slots_by_duration": freshest search results}. A leg is {"slot", "minutes",
    "account"}. Per-leg retry rules match run_auto: 4xx → that leg is lost, re-search
    and take the next option with no backoff; 5xx/network → same legs after
    retry_delay_seconds. Once one leg is held, only its complement (fixed time, any
    court — the held court first) is retried, so a held leg is never released.
    """
    th = config.two_hour_settings()
    combos = window_combos(th["window_start"], th["window_minutes"], th["splits"])
    courts = config.preferred_courts
    clients = (client_a, client_b)
    search_clients = search_clients or clients
    pairs = rank_pairs(slots_by_duration, combos, courts)
    if not pairs:
        log.info("No two-hour pair available on %s", target_date)
        return {"status": "no_pair", "legs": [None, None],
                "slots_by_duration": slots_by_duration}

    target = pairs[0]["legs"]
    held = [None, None]
    lost = set()
    for attempt in range(1, config.retry_count + 1):
        todo = [i for i in (0, 1) if held[i] is None]
        for i in todo:
            log.info("Two-hour leg %d (%s): booking %s (attempt %d/%d) ...",
                     i + 1, ACCOUNTS[i], _fmt_leg(*target[i]), attempt, config.retry_count)
        outcomes = _parallel({
            i: (lambda i=i: clients[i].book_court(
                target[i][0]["resourceId"], target[i][0]["start"], target[i][1]))
            for i in todo})
        any_lost = False
        for i in todo:
            booking, err = outcomes[i]
            slot, minutes = target[i]
            if err is None:
                held[i] = {"slot": slot, "minutes": minutes, "account": ACCOUNTS[i]}
                log.info("Leg %d confirmed: regId=%s, %s", i + 1,
                         booking.get("regId"), _fmt_leg(slot, minutes))
            else:
                log.error("Leg %d (%s) failed: %s", i + 1, ACCOUNTS[i], err)
                if _is_lost(err):
                    lost.add(leg_key(slot, minutes))
                    any_lost = True
        if held[0] and held[1]:
            break
        if attempt == config.retry_count:
            break
        if any_lost:
            if held[0] or held[1]:
                needed = {target[0 if held[1] else 1][1]}
            else:
                needed = {m for combo in combos for _, m in combo}
            log.info("Leg lost — re-searching %s ...", sorted(needed))
            slots_by_duration = {**slots_by_duration,
                                 **search_durations(search_clients, config, target_date,
                                                    needed)}
            target = _next_target(held, target, slots_by_duration, combos, courts, lost)
            if target is None:
                log.info("No two-hour option left after re-search")
                break
        else:
            log.info("Server error — retrying the same leg(s) in %ds ...",
                     config.retry_delay_seconds)
            time.sleep(config.retry_delay_seconds)

    status = "both" if held[0] and held[1] else "one" if held[0] or held[1] else "none"
    return {"status": status, "legs": held, "slots_by_duration": slots_by_duration}


def run_two_hour_day(client_a, client_b, config, target_date, slots_by_duration=None,
                     search_clients=None):
    """Search (all needed durations at once) and book the two-hour window on one day.

    Adds the ≥ 1 h rule: if only a sub-hour leg landed, the account without a booking
    books a normal hour ("topup"). Returns book_two_hour's dict plus "topup".
    """
    th = config.two_hour_settings()
    combos = window_combos(th["window_start"], th["window_minutes"], th["splits"])
    # One session per duration so every search runs at once (the CLI passes a third,
    # cloned session for the 30-min search); falls back to the two booking clients.
    search_clients = search_clients or (client_a, client_b)
    if slots_by_duration is None:
        durations = sorted({m for combo in combos for _, m in combo} | {config.duration},
                           key=lambda m: m != config.duration)   # 1 h search first
        log.info("Searching %s for two hours (%s min) ...",
                 target_date.strftime("%A %Y-%m-%d"), "/".join(map(str, durations)))
        slots_by_duration = search_durations(search_clients, config, target_date,
                                             durations)
        if slots_by_duration.get(config.duration):
            log.info("Available (%d min): %s", config.duration,
                     fmt_slots(slots_by_duration[config.duration]))

    result = book_two_hour(client_a, client_b, config, target_date, slots_by_duration,
                           search_clients=search_clients)
    result["topup"] = None
    if result["status"] == "one":
        h = 0 if result["legs"][0] else 1
        if result["legs"][h]["minutes"] < 60:
            o = 1 - h
            other = (client_a, client_b)[o]
            log.info("Only a %d-min leg held — %s account books a normal hour ...",
                     result["legs"][h]["minutes"], ACCOUNTS[o])
            try:
                slots = collect_slots(other.search_courts(
                    config.club_id, config.sport, target_date, config.duration))
            except Exception as e:
                log.error("Top-up search failed: %s", e)
                slots = []
            slot, reason = _book_best_available(other, config, target_date, slots)
            if slot is not None:
                result["topup"] = {"slot": slot, "minutes": config.duration,
                                   "account": ACCOUNTS[o]}
            else:
                log.info("Top-up failed — %s", reason)
    return result


def run_auto(client, config, fallback=False, plan=None, client_b=None, search_clients=None):
    """Book day 8 (then optionally days 1–7). `plan` comes from `prepare_auto`; the CLI
    builds it before --wait-until so 9 AM starts straight at the search. Built here when
    omitted (direct callers / tests).

    On a two-hour day (`plan.mode == "two_hour"`, needs the logged-in `client_b`) the
    window is booked across both accounts first; if no leg lands, the usual one-hour
    booking runs on `client` from the same search results."""
    club_id = config.club_id
    sport = config.sport
    duration = config.duration
    days_ahead = config.days_ahead
    preferred_times = config.preferred_times
    preferred_courts = config.preferred_courts
    retry_count = config.retry_count
    retry_delay = config.retry_delay_seconds

    if plan is None:
        plan = prepare_auto(client, config)
    today = plan.today
    reserved_dates = plan.reserved_dates
    reservation_labels = plan.reservation_labels
    two_hour = None

    def try_date(target_date):
        """Search and book a single date. Returns the booked slot dict, or None if skipped/no slot."""
        date_str = target_date.strftime("%Y-%m-%d")
        if date_str in reserved_dates:
            log.info("Skipping %s — already have a reservation", date_str)
            return None

        log.info("Searching %s ...", target_date.strftime("%A %Y-%m-%d"))
        result = client.search_courts(club_id, sport, target_date, duration)
        slots = collect_slots(result)

        if not slots:
            log.info("No courts available on %s", date_str)
            return None

        log.info("Available: %s", fmt_slots(slots))

        booked, reason = _book_best_available(client, config, target_date, slots)
        if booked is None:
            log.info("No booking on %s — %s", date_str, reason)
        return booked

    # Priority 1: day 8 — search once, then retry only the booking step
    # Retrying book (not search) on 5xx means we keep the slot locked across attempts
    # rather than re-competing after each server error.
    day8 = today + timedelta(days=days_ahead)
    day8_str = day8.strftime("%Y-%m-%d")

    if day8_str in reserved_dates:
        log.info("Day %d (%s) already reserved — skipping booking attempt", days_ahead, day8_str)
        return {"status": "already_reserved", "target_date": day8, "booked_slot": None,
                "day8_slots": [], "reservation_labels": reservation_labels,
                "two_hour": two_hour}

    prefetched = None
    if plan.mode == "two_hour":
        if client_b is None:
            log.warning("Two-hour day but the 2nd account is not logged in — booking one hour")
        else:
            two_hour = run_two_hour_day(client, client_b, config, day8,
                                        search_clients=search_clients)
            if two_hour["status"] in ("both", "one"):
                return {"status": "booked_two_hour" if two_hour["status"] == "both"
                        else "booked_partial",
                        "target_date": day8, "booked_slot": None,
                        "day8_slots": two_hour["slots_by_duration"].get(duration, []),
                        "reservation_labels": reservation_labels, "two_hour": two_hour}
            prefetched = two_hour["slots_by_duration"].get(duration, [])
            log.info("No two-hour leg booked (%s) — falling back to one hour",
                     two_hour["status"])

    if prefetched is not None:
        day8_slots = prefetched        # already searched — no second round trip
    else:
        log.info("Searching %s ...", day8.strftime("%A %Y-%m-%d"))
        try:
            result = client.search_courts(club_id, sport, day8, duration)
            day8_slots = collect_slots(result)
        except Exception as e:
            log.error("Search failed for %s: %s", day8_str, e)
            day8_slots = []

    slot = None
    slot_picked_initially = False
    tried = set()          # slots already lost — never re-picked after a re-search
    if day8_slots:
        log.info("Available: %s", fmt_slots(day8_slots))
        slot = auto_pick(day8_slots, preferred_times, preferred_courts)
        if slot is None:
            log.info("No preferred slot on %s", day8_str)
        else:
            slot_picked_initially = True
    else:
        log.info("No courts available on %s", day8_str)

    booked_slot = None
    booked_date = None

    if slot is not None:
        # Back off only when the server told us to (5xx). After a 4xx we already hold a
        # freshly-searched slot, and the 9 AM list drains in seconds — sleeping there
        # just hands the slot to someone else.
        backoff_before_retry = False
        for attempt in range(1, retry_count + 1):
            if attempt > 1 and backoff_before_retry:
                log.info("Day %d booking retry %d/%d in %ds ...",
                         days_ahead, attempt, retry_count, retry_delay)
                time.sleep(retry_delay)
            elif attempt > 1:
                log.info("Day %d booking retry %d/%d (no backoff — fresh slot) ...",
                         days_ahead, attempt, retry_count)
            try:
                log.info("Booking %s %s (attempt %d/%d) ...",
                         slot["time"], slot["resourceName"], attempt, retry_count)
                booking = client.book_court(slot["resourceId"], slot["start"], duration)
                log.info("Confirmed: regId=%s, status=%s, location=%s",
                         booking["regId"], booking["regStatus"], booking.get("location", ""))
                booked_slot = slot
                booked_date = day8
                break
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                log.error("Day %d booking attempt %d/%d failed: %s",
                          days_ahead, attempt, retry_count, e)
                if status is not None and status < 500:
                    # 4xx: this slot is gone for good — never retry it, take the next best
                    backoff_before_retry = False
                    tried.add(_slot_key(slot))
                    log.info("Slot lost — re-searching %s for another preferred slot ...", day8_str)
                    try:
                        result = client.search_courts(club_id, sport, day8, duration)
                        new_slots = collect_slots(result)
                        if new_slots:
                            log.info("Available: %s", fmt_slots(new_slots))
                    except Exception as search_e:
                        log.error("Re-search failed: %s", search_e)
                        new_slots = []
                    slot = _next_candidate(new_slots, preferred_times, preferred_courts, tried)
                    if slot is None:
                        log.info("No preferred slot left after re-search — done with day %d",
                                 days_ahead)
                        break
                else:
                    # 5xx (or no response at all): server trouble — keep the same slot
                    # and give it a moment before trying again
                    backoff_before_retry = True
            except Exception as e:
                log.error("Day %d booking attempt %d/%d failed: %s",
                          days_ahead, attempt, retry_count, e)
                backoff_before_retry = True

    if booked_slot is not None:
        return {"status": "booked", "target_date": booked_date, "booked_slot": booked_slot,
                "day8_slots": day8_slots, "reservation_labels": reservation_labels,
                "two_hour": two_hour}

    # Determine day-8 failure reason (used in report if no fallback booking either)
    if not day8_slots:
        day8_status = "no_courts"
    elif not slot_picked_initially:
        day8_status = "no_preferred"
    else:
        day8_status = "booking_failed"  # slot was picked but all retries failed

    if not fallback:
        log.info("No booking on day %d — fallback scan disabled (use --fallback to scan days 1–%d)",
                 days_ahead, days_ahead - 1)
        return {"status": day8_status, "target_date": day8, "booked_slot": None,
                "day8_slots": day8_slots, "reservation_labels": reservation_labels,
                "two_hour": two_hour}

    # Priority 2: scan days 1–7 once (no retry)
    log.info("No booking on day %d — scanning days 1–%d ...", days_ahead, days_ahead - 1)
    for i in range(1, days_ahead):
        target = today + timedelta(days=i)
        try:
            booked = try_date(target)
            if booked is not None:
                return {"status": "booked", "target_date": target, "booked_slot": booked,
                        "day8_slots": day8_slots, "reservation_labels": reservation_labels,
                "two_hour": two_hour}
        except Exception as e:
            log.error("Error trying %s: %s — skipping", target.strftime("%Y-%m-%d"), e)

    log.info("No preferred slots found on any day (1–%d).", days_ahead)
    return {"status": day8_status, "target_date": day8, "booked_slot": None,
            "day8_slots": day8_slots, "reservation_labels": reservation_labels,
                "two_hour": two_hour}


def run_dry_run(client, config):
    club_id = config.club_id
    sport = config.sport
    duration = config.duration
    days_ahead = config.days_ahead
    preferred_times = config.preferred_times
    preferred_courts = config.preferred_courts

    today = date.today()

    member_ids = config.member_ids
    if member_ids:
        reserved_dates, _ = client.reserved_dates_and_labels(
            member_ids,
            today + timedelta(days=1),
            today + timedelta(days=days_ahead),
        )
        log.info("Already reserved dates: %s", sorted(reserved_dates) or "none")
    else:
        reserved_dates = set()

    for i in range(1, days_ahead + 1):
        target_date = today + timedelta(days=i)
        date_str = target_date.strftime("%Y-%m-%d")
        label = target_date.strftime("%A %Y-%m-%d")

        if date_str in reserved_dates:
            log.info("%s: already reserved", label)
            continue

        result = client.search_courts(club_id, sport, target_date, duration)
        slots = collect_slots(result)

        if not slots:
            log.info("%s: no slots available", label)
            continue

        slot = auto_pick(slots, preferred_times, preferred_courts)
        all_times = fmt_slots(slots)
        if slot:
            log.info("%s: would book %s %s", label, slot["time"], slot["resourceName"])
            log.info("  All available: %s", all_times)
        else:
            log.info("%s: no preferred time available", label)
            log.info("  All available: %s", all_times)

        if is_two_hour_day(config, target_date):
            th = config.two_hour_settings()
            combos = window_combos(th["window_start"], th["window_minutes"], th["splits"])
            others = {m for combo in combos for _, m in combo} - {duration}
            by_duration = {duration: slots,
                           **search_durations((client,), config, target_date, others)}
            pairs = rank_pairs(by_duration, combos, preferred_courts)
            if pairs:
                legs = pairs[0]["legs"]
                log.info("%s: two-hour day — would book %s (main) + %s (2nd)", label,
                         _fmt_leg(*legs[0]), _fmt_leg(*legs[1]))
            else:
                log.info("%s: two-hour day — no two-hour pair available", label)


def run_date(client, config, date_str):
    """Search a specific date and book best preferred slot.
    Returns (target_date, booked_slot_or_None, reason_or_None, slots). Raises ValueError
    on a malformed date."""
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"Invalid date: {date_str}. Use YYYY-MM-DD.")
    club_id = config.club_id
    sport = config.sport
    duration = config.duration

    log.info("Searching %s ...", target_date.strftime("%A %Y-%m-%d"))
    try:
        result = client.search_courts(club_id, sport, target_date, duration)
        slots = collect_slots(result)
    except Exception as e:
        log.error("Search failed: %s", e)
        return target_date, None, f"search failed: {e}", []

    if not slots:
        log.info("No courts available on %s", date_str)
        return target_date, None, "no courts available", []
    log.info("Available: %s", fmt_slots(slots))
    booked, reason = _book_best_available(client, config, target_date, slots)
    if booked is None:
        log.info("No booking on %s — %s", date_str, reason)
    return target_date, booked, reason, slots


def run_date_two_hour(client, client_b, config, date_str):
    """`--date D --two-hour`: book the two-hour window on D across both accounts,
    falling back to one hour on the main account. Returns a run_auto-shaped dict
    (status, target_date, booked_slot, day8_slots, two_hour) plus "reason"."""
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"Invalid date: {date_str}. Use YYYY-MM-DD.")
    if not config.has_second_account:
        raise ConfigError("--two-hour needs second_account in config.json")
    if client_b is None:
        raise RuntimeError("2nd account login failed — cannot book two hours")

    two_hour = run_two_hour_day(client, client_b, config, target_date)
    slots = two_hour["slots_by_duration"].get(config.duration, [])
    if two_hour["status"] in ("both", "one"):
        status = "booked_two_hour" if two_hour["status"] == "both" else "booked_partial"
        return {"status": status, "target_date": target_date, "booked_slot": None,
                "reason": None, "day8_slots": slots, "two_hour": two_hour}

    log.info("No two-hour leg booked (%s) — booking one hour", two_hour["status"])
    if not slots:
        return {"status": "no_courts", "target_date": target_date, "booked_slot": None,
                "reason": "no courts available", "day8_slots": [], "two_hour": two_hour}
    booked, reason = _book_best_available(client, config, target_date, slots)
    return {"status": "booked" if booked else "booking_failed", "target_date": target_date,
            "booked_slot": booked, "reason": reason, "day8_slots": slots,
            "two_hour": two_hour}


def run_cancel(client, config, date_str, get_client_b=None):
    """Cancel reservation(s) on a date, or across a range ("YYYY-MM-DD to YYYY-MM-DD" /
    "YYYY-MM-DD..YYYY-MM-DD"). Returns (start_date, end_date, cancelled_labels, found_count)
    — start_date == end_date for an ordinary single-date cancel.

    A reservation held by the 2nd account's member is cancelled with that account's
    login (`get_client_b()` — lazily logs in, may return None), falling back to the main
    login if that fails; everything else uses the main login.

    Raises ValueError on a malformed date/range, ConfigError if member_ids is missing.
    """
    rng = split_range_text(date_str)
    start_s, end_s = rng if rng else (date_str, date_str)
    try:
        start_date = datetime.strptime(start_s, "%Y-%m-%d").date()
        end_date = datetime.strptime(end_s, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(
            f"Invalid date: {date_str}. Use YYYY-MM-DD, or a range like "
            "'YYYY-MM-DD to YYYY-MM-DD'.")
    if start_date > end_date:
        raise ValueError(f"Invalid range: {start_s} is after {end_s}")

    member_ids = config.member_ids
    if not member_ids:
        raise ConfigError("member_ids not configured — cannot look up reservation")
    reservations = client.get_reservations(member_ids, start_date, end_date)
    if not reservations:
        log.info("No reservation found for %s", date_str)
        return start_date, end_date, [], 0
    cancelled = []
    second_view = None     # the 2nd login's own listing, fetched once if needed
    for res in reservations:
        attendee_id = res.get("attendee_id")
        owners = [client]
        if (get_client_b is not None and res.get("member_id") is not None
                and str(res.get("member_id")) == str(config.second_member_id)):
            # Each login only gets cancel links for its OWN reservations (the main
            # login sees the 2nd member's booking with empty registeredMembers), so
            # take the attendee id from the 2nd login's view, matched by reg_id.
            client_b = get_client_b()
            if client_b is not None:
                if second_view is None:
                    try:
                        second_view = {r.get("reg_id"): r for r in
                                       client_b.get_reservations(member_ids, start_date, end_date)}
                    except Exception as e:
                        log.error("2nd account reservation lookup failed: %s", e)
                        second_view = {}
                own = second_view.get(res.get("reg_id")) or {}
                attendee_id = own.get("attendee_id") or attendee_id
                owners = [client_b, client]
        if not attendee_id:
            log.error("Cannot cancel %s: attendee ID missing from API response", res["label"])
            continue
        log.info("Cancelling %s (attendeeId=%s) ...", res["label"], attendee_id)
        for i, owner in enumerate(owners):
            try:
                owner.cancel_attendee(attendee_id)
                log.info("Cancelled successfully")
                cancelled.append(res["label"])
                break
            except Exception as e:
                more = " — retrying with the main login" if i + 1 < len(owners) else ""
                log.error("Cancel failed for %s: %s%s", res["label"], e, more)
    return start_date, end_date, cancelled, len(reservations)
