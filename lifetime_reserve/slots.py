"""Pure slot utilities — no network, no I/O.

Flatten the search API's response into a flat list of slot dicts, convert time
formats, and pick slots by preference. `auto_pick` logs a warning when no preferred
time is available (behavior preserved from the original monolith).
"""

import logging
from datetime import datetime

log = logging.getLogger(__name__)


def collect_slots(search_result):
    slots = []
    for part in search_result.get("results", {}).get("dayParts", []):
        for slot in part.get("availableTimes", []):
            slot["_part"] = part["name"]
            slots.append(slot)
    return slots


def to_api_time(hhmm_24h):
    """Convert '04:30' (24h) to '4:30 AM' (API time format)."""
    return datetime.strptime(hhmm_24h, "%H:%M").strftime("%-I:%M %p")


def rank_slots(slots, preferred_times, preferred_courts):
    """All slots at a preferred time, best first (time preference, then court preference).

    Callers that lose a slot to a competitor walk this list for the next-best option
    instead of giving up on the first failure.
    """
    def court_rank(slot):
        name = slot.get("resourceName", "")
        try:
            return preferred_courts.index(name)
        except ValueError:
            return len(preferred_courts)

    ranked = []
    for pref_time in preferred_times:
        candidates = [s for s in slots if s["time"] == pref_time]
        ranked.extend(sorted(candidates, key=court_rank))
    return ranked


def auto_pick(slots, preferred_times, preferred_courts):
    """Pick best slot by preferred time then preferred court. Returns None if no match."""
    ranked = rank_slots(slots, preferred_times, preferred_courts)
    if not ranked:
        log.warning("No slots available at preferred times — skipping booking")
        return None
    return ranked[0]


def pick_by_time(slots, api_time):
    """Return first available slot matching api_time (e.g. '4:30 AM')."""
    return next((s for s in slots if s["time"] == api_time), None)


def fmt_slots(slots):
    return ", ".join(f"{s['time']} {s['resourceName']}" for s in slots)


# ── Two-hour (two-leg) pairing ────────────────────────────────────────────────

def _to_minutes(api_time):
    """'7:30 AM' → 450 (minutes since midnight)."""
    t = datetime.strptime(api_time, "%I:%M %p")
    return t.hour * 60 + t.minute


def _from_minutes(m):
    """450 → '7:30 AM' (the search API's time format)."""
    return datetime.strptime(f"{m // 60:02d}:{m % 60:02d}", "%H:%M").strftime("%-I:%M %p")


def window_combos(window_start, window_minutes, splits):
    """Leg layouts covering the window, in `splits` (preference) order.

    Each combo is [(leg1_time, leg1_minutes), (leg2_time, leg2_minutes)], leg 2 starting
    where leg 1 ends, e.g. ('7:00 AM', 90) + ('8:30 AM', 30). Splits that don't add up
    to the window are skipped.
    """
    start = _to_minutes(window_start)
    combos = []
    for d1, d2 in splits:
        if d1 + d2 != window_minutes:
            continue
        combos.append([(_from_minutes(start), d1), (_from_minutes(start + d1), d2)])
    return combos


def court_rank(court, preferred_courts):
    try:
        return preferred_courts.index(court)
    except ValueError:
        return len(preferred_courts)


def rank_pairs(slots_by_duration, combos, preferred_courts, exclude=()):
    """Every bookable two-leg pair, best first.

    Order (user-chosen): same court before mixed courts → court preference (for a mixed
    pair, its better court then its other court) → split order (`combos` order).
    Returns dicts {"combo": i, "legs": [(slot, minutes), (slot, minutes)]}. Legs whose
    `leg_key` is in `exclude` (already lost to a competitor) are never paired.
    """
    pairs = []
    for i, ((t1, d1), (t2, d2)) in enumerate(combos):
        firsts = [s for s in slots_by_duration.get(d1, [])
                  if s["time"] == t1 and leg_key(s, d1) not in exclude]
        seconds = [s for s in slots_by_duration.get(d2, [])
                   if s["time"] == t2 and leg_key(s, d2) not in exclude]
        for a in firsts:
            for b in seconds:
                ra = court_rank(a.get("resourceName", ""), preferred_courts)
                rb = court_rank(b.get("resourceName", ""), preferred_courts)
                same = a.get("resourceName") == b.get("resourceName")
                sort_key = (0 if same else 1, min(ra, rb), max(ra, rb), i)
                pairs.append((sort_key, {"combo": i, "legs": [(a, d1), (b, d2)]}))
    pairs.sort(key=lambda p: p[0])
    return [p for _, p in pairs]


def complement_candidates(slots, leg_time, minutes, held_court, preferred_courts,
                          exclude=()):
    """Slots for the missing leg once the other is held: the leg's time is fixed by the
    held leg, so only the court varies — the held leg's court first, then preference."""
    out = [s for s in slots
           if s["time"] == leg_time and leg_key(s, minutes) not in exclude]
    return sorted(out, key=lambda s: (s.get("resourceName") != held_court,
                                      court_rank(s.get("resourceName", ""), preferred_courts)))


def leg_key(slot, minutes):
    """Identity of a leg across re-searches (resourceId changes per search response)."""
    return (slot["time"], slot.get("resourceName", ""), minutes)
