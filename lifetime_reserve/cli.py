"""Command-line entry point for the reservation engine.

Owns argument parsing, file logging, the login-retry loop, the --wait-until spin-wait,
and dispatch to the mode handlers. This is the only layer that calls sys.exit.
"""

import argparse
import logging
import sys
import time
from datetime import date, datetime, timedelta

from lifetime_reserve.config import load_config, ConfigError, LOG_DIR
from lifetime_reserve.api.client import LifetimeClient
from lifetime_reserve.notify import notify
from lifetime_reserve.reports import (
    emit_report, build_auto_report, build_slot_report, build_date_report,
    build_list_report, build_cancel_report)
from lifetime_reserve import modes

LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, handlers=[logging.StreamHandler()])
log = logging.getLogger(__name__)


def setup_file_logging():
    """Add a FileHandler that writes to logs/YYYY-MM-DD.log (append mode)."""
    LOG_DIR.mkdir(exist_ok=True)
    log_file = LOG_DIR / f"{date.today().strftime('%Y-%m-%d')}.log"
    fh = logging.FileHandler(log_file, mode="a")
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter(LOG_FORMAT))
    logging.getLogger().addHandler(fh)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Lifetime Fitness Pickleball Court Reservation")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--auto", action="store_true",
                       help="Auto-book best available slot from preferred_times config (day 8 only by default)")
    parser.add_argument("--fallback", action="store_true",
                        help="With --auto: if day 8 has no preferred slot, also scan days 1–(N-1)")
    group.add_argument("--dry-run", action="store_true",
                       help="Show available slots without booking")
    group.add_argument("--slot", metavar="DATETIME",
                       help="Book a specific slot: 'YYYY-MM-DD HH:MM' (24h, e.g. '2026-03-16 04:30')")
    group.add_argument("--date", metavar="YYYY-MM-DD",
                       help="Book best preferred slot on a specific date")
    group.add_argument("--cancel", metavar="DATE[ to DATE]",
                       help="Cancel reservation(s): a date (YYYY-MM-DD), or a range "
                            "('2026-08-03 to 2026-08-10' or '2026-08-03..2026-08-10')")
    group.add_argument("--list", action="store_true", dest="list_reservations",
                       help="List current upcoming reservations")
    parser.add_argument("--two-hour", action="store_true",
                        help="With --date: book the two-hour window across both accounts "
                             "(needs second_account in config.json), else one hour")
    parser.add_argument("--no-notify", action="store_true",
                        help="Skip Slack notification (used when called from the Slack server)")
    parser.add_argument("--wait-until", metavar="HH:MM:SS",
                        help="Login immediately, then wait until this time before booking (e.g. 09:00:00)")
    return parser.parse_args(argv)


def login_with_retry(client, config, attempts=3, creds=None):
    """Log in, retrying transient failures. Raises RuntimeError if all attempts fail.
    `creds` = (username, password) overrides the main account's."""
    username, password = creds or (config.username, config.password)
    last = None
    for attempt in range(1, attempts + 1):
        try:
            client.login(username, password)
            return
        except Exception as e:
            last = e
            log.error("Login attempt %d/%d failed: %s", attempt, attempts, e)
            if attempt < attempts:
                time.sleep(2)
    raise RuntimeError(f"All {attempts} login attempts failed: {last}")


WARM_LEAD_SECONDS = 5.0  # fire the connection warm-up this long before --wait-until
# (2.0 s was too short: on 2026-12-01 the warm-up took 2.69 s and delayed the 9 AM search)


def _sleep_until(mono_target):
    """Sleep in short chunks, then spin the last ~20 ms, until the monotonic target."""
    while True:
        remaining = mono_target - time.monotonic()
        if remaining <= 0.020:
            break  # hand off to spin for final 20 ms
        time.sleep(min(remaining - 0.020, 0.5))
    # Spin for the last ~20 ms to avoid scheduler overshoot
    while time.monotonic() < mono_target:
        pass


def wait_until(hhmmss, warm=None, warm_lead=WARM_LEAD_SECONDS):
    """Sleep (then briefly spin) until the given HH:MM:SS today. No-op if in the past.

    If `warm` is given, it is called once `warm_lead` seconds before the target to
    re-open the idle HTTPS connection, so the first request at the target is warm.
    """
    if not hhmmss:
        return
    try:
        target_time = datetime.strptime(hhmmss, "%H:%M:%S").time()
    except ValueError:
        log.error("Invalid --wait-until format. Use HH:MM:SS (e.g. 09:00:00)")
        sys.exit(1)
    now = datetime.now()
    target_dt = datetime.combine(now.date(), target_time)
    wait_seconds = (target_dt - now).total_seconds()
    if wait_seconds <= 0:
        log.warning("--wait-until time %s is in the past, proceeding immediately", hhmmss)
        return
    log.info("Logged in early — waiting %.2fs until %s", wait_seconds, hhmmss)
    # Use monotonic clock for drift-free polling; datetime.now() only for initial gap.
    mono_target = time.monotonic() + wait_seconds
    if warm is not None and wait_seconds > warm_lead:
        _sleep_until(mono_target - warm_lead)
        t0 = time.monotonic()
        warm()
        log.info("Connection warm-up took %.0f ms", (time.monotonic() - t0) * 1000)
    _sleep_until(mono_target)
    log.info("Reached target time %s (overshoot: %.1f ms)",
             hhmmss, (time.monotonic() - mono_target) * 1000)


class Accounts:
    """The main login plus the optional 2nd household login (logged in on demand, once).

    `second()` returns the logged-in 2nd client, or None when it isn't configured or its
    login failed — callers degrade to one hour / the main login rather than abort.
    """

    def __init__(self, main_client, config, client_factory=None):
        self.main = main_client
        self.config = config
        self._factory = client_factory or LifetimeClient
        self._second = None
        self._second_tried = False
        self.search_pool = None     # extra cloned session(s) for parallel searches

    def second(self):
        if self._second_tried:
            return self._second
        self._second_tried = True
        if not self.config.has_second_account:
            return None
        acct = self.config.second_account
        client = self._factory()
        try:
            login_with_retry(client, self.config, creds=(acct["username"], acct["password"]))
            self._second = client
        except Exception as e:
            log.error("2nd account login failed: %s", e)
        return self._second

    def sessions(self):
        """Every logged-in client, for the pre-target warm-up."""
        out = [self.main]
        if self._second is not None:
            out.append(self._second)
        out += list(self.search_pool or [])
        return out


def dispatch(args, client, config, plan=None, accounts=None):
    """Run the selected mode and return a report string (or None for modes that print
    their own output, e.g. dry-run / interactive). `plan` is the pre-9 AM
    `modes.AutoPlan` for --auto (built by `main` before --wait-until)."""
    accounts = accounts or Accounts(client, config)
    if args.cancel:
        start_date, end_date, cancelled, found_count = modes.run_cancel(
            client, config, args.cancel, get_client_b=accounts.second)
        upcoming = modes.fetch_upcoming(client, config)
        return build_cancel_report(start_date, end_date, cancelled, found_count, upcoming)
    if args.date and args.two_hour:
        result = modes.run_date_two_hour(client, accounts.second(), config, args.date)
        upcoming = modes.fetch_upcoming(client, config)
        if result["status"] in ("booked_two_hour", "booked_partial", "booked"):
            return build_auto_report(
                result["status"], result["target_date"], result.get("booked_slot"),
                result.get("day8_slots", []), upcoming, two_hour=result.get("two_hour"),
                title=f"Book 2 h {result['target_date'].strftime('%a %b %-d')}")
        return build_date_report(result["target_date"], None, result["reason"],
                                 result.get("day8_slots", []), upcoming)
    if args.date:
        target_date, booked_slot, reason, slots = modes.run_date(client, config, args.date)
        upcoming = modes.fetch_upcoming(client, config)
        return build_date_report(target_date, booked_slot, reason, slots, upcoming)
    if args.slot:
        dt, booked_slot, reason = modes.run_slot(client, config, args.slot)
        upcoming = modes.fetch_upcoming(client, config)
        return build_slot_report(dt, booked_slot, reason, upcoming)
    if args.auto:
        two_hour_day = plan is not None and plan.mode == "two_hour"
        result = modes.run_auto(
            client, config, fallback=args.fallback, plan=plan,
            client_b=accounts.second() if two_hour_day else None,
            search_clients=([client, accounts.second()] + list(accounts.search_pool or [])
                            if two_hour_day and accounts.second() else None))
        labels = result.get("reservation_labels", [])
        if result["status"] in ("booked_two_hour", "booked_partial"):
            # The pre-9 list can't show the new legs, and a partial result is easier to
            # judge next to what's actually held — refresh (after booking, off the clock).
            labels = modes.fetch_upcoming(client, config) or labels
        return build_auto_report(
            result["status"], result["target_date"], result.get("booked_slot"),
            result.get("day8_slots", []), labels, two_hour=result.get("two_hour"),
        )
    if args.list_reservations:
        upcoming = modes.fetch_upcoming(client, config)
        return build_list_report(upcoming)
    if args.dry_run:
        modes.run_dry_run(client, config)
        return None
    modes.run_interactive(client, config)
    return None


def _mode_label(args):
    return ("auto" if args.auto else "dry-run" if args.dry_run
            else f"slot({args.slot})" if args.slot
            else f"date({args.date}, 2h)" if args.date and args.two_hour
            else f"date({args.date})" if args.date
            else f"cancel({args.cancel})" if args.cancel
            else "list" if args.list_reservations
            else "interactive")


def main(argv=None):
    setup_file_logging()
    args = parse_args(argv)
    log.info("=" * 60)
    log.info("Run started — mode: %s", _mode_label(args))
    try:
        config = load_config()   # validates required keys, returns a typed Config
    except ConfigError as e:
        log.error("%s", e)
        sys.exit(1)

    client = LifetimeClient()
    accounts = Accounts(client, config)
    try:
        if args.two_hour and not args.date:
            raise ValueError("--two-hour only works with --date")
        if args.two_hour:
            # Manual two-hour run: both logins at once (the user is waiting on it).
            logins = modes._parallel({"main": lambda: login_with_retry(client, config),
                                      "2nd": accounts.second})
            main_err = logins["main"][1]
            if main_err is not None:
                raise main_err
        else:
            login_with_retry(client, config)
        # Everything knowable before the target time happens now, not after it: the
        # reservation lookup, the weekend decision, the 2nd login, the extra session.
        plan = modes.prepare_auto(client, config) if args.auto else None
        if plan is not None and plan.mode == "two_hour" and accounts.second() is not None:
            accounts.search_pool = [client.clone()]
        warm_day = date.today() + timedelta(days=config.days_ahead)
        wait_until(args.wait_until, warm=lambda: modes._parallel({
            i: (lambda c=c: c.warm(config.club_id, config.sport, warm_day, config.duration))
            for i, c in enumerate(accounts.sessions())}))
        report = dispatch(args, client, config, plan=plan, accounts=accounts)
    except (ValueError, ConfigError) as e:
        # Input-validation failures (bad --slot/--date, missing member_ids) — no booking
        # attempted; log and exit without alerting.
        log.error("%s", e)
        sys.exit(1)
    except Exception as e:
        # Hard failure (login exhausted, unexpected error) — alert so a failed scheduled
        # run isn't silent.
        log.exception("Run failed: %s", e)
        if not args.no_notify:
            notify(config, f"*{_mode_label(args)} run failed*\n```{e}```")
        sys.exit(1)

    if report is not None:
        emit_report(report)
        if not args.no_notify:
            notify(config, report)
