# Lifetime Fitness Pickleball Court Auto-Reservation

Automatically books pickleball courts at Lifetime Fitness. Supports interactive selection, fully automated booking, and dry-run mode.

## Setup

**Prerequisites:** Python 3.12+

```bash
python3 -m venv .venv
.venv/bin/pip install requests
```

Copy `config.json` and fill in your credentials (see [Configuration](#configuration)).

## Usage

```bash
.venv/bin/python reserve.py                                        # interactive: pick date, time, court
.venv/bin/python reserve.py --auto                                 # auto-book day 8 only (default)
.venv/bin/python reserve.py --auto --fallback                      # auto-book day 8, then scan days 1–7
.venv/bin/python reserve.py --auto --wait-until 09:00:00           # login early, book at 9 AM sharp
.venv/bin/python reserve.py --dry-run                              # show available slots, no booking
.venv/bin/python reserve.py --slot "2026-03-16 04:30"              # book a specific slot directly (24h format)
.venv/bin/python reserve.py --cancel 2026-08-03                    # cancel the reservation on a date
.venv/bin/python reserve.py --cancel "2026-08-03 to 2026-08-10"     # cancel reservations across a date range (or "..")
.venv/bin/python reserve.py --list                                # list current upcoming reservations
.venv/bin/python reserve.py --date 2026-12-05 --two-hour           # book 7–9 AM across both accounts
```

On Slack: `reserve sat 2h` books the two-hour window; without `2h` it books one hour.

## Configuration

Edit `config.json`:

| Key | Description |
|-----|-------------|
| `username` / `password` | Lifetime Fitness login credentials |
| `club_id` | Club ID (`"36"` = Fairfax, VA) |
| `sport` | `"Pickleball: Indoor"` |
| `duration` | Session length in minutes (`60` or `90`) |
| `days_ahead` | How far ahead to book (max `8`) |
| `preferred_times` | Ordered list of preferred times, e.g. `["8:00 AM", "7:30 AM"]` — only these times will be booked in auto mode |
| `preferred_courts` | Court preference order, e.g. `["Court 3", "Court 2", "Court 1"]` |
| `member_ids` | Household member IDs for reservation lookup (find via DevTools on the Lifetime reservations page) |
| `retry_count` | Number of retry attempts for day-8 booking (default: `15`) |
| `retry_delay_seconds` | Seconds to wait between retries (default: `1`) |
| `second_account` | Optional 2nd household login for the weekend two-hour booking: `{"username", "password", "member_id"}` — its own login, never the main one |
| `two_hour` | Optional overrides: `days` (default `["Sat", "Sun"]`), `window_start` (`"7:00 AM"`), `window_minutes` (`120`), `splits` (`[[60,60],[90,30],[30,90]]`, each leg ≤ 90) |

## Auto-booking logic

In `--auto` mode:

1. Tries to book day 8 (furthest out), retrying up to `retry_count` times with `retry_delay_seconds` between attempts — handles slots not yet released at exactly 9 AM.
2. If day 8 fails all retries, exits. Add `--fallback` to also scan days 1–(N-1) in order, skipping already-reserved dates.
3. Picks the first slot matching `preferred_times` and `preferred_courts` order. Never falls back to non-preferred times.

**Weekend two hours** (needs `second_account`): when day 8 is a `two_hour.days` day, the
window (7–9 AM) is booked as two legs — one per account — at the same time. Pairs rank
same court first, then court preference, then split (60+60 > 90+30 > 30+90). Only one day
per weekend gets two hours: Sunday books its usual hour when Saturday already has two.
If one leg is lost for good the other is kept (plus a normal hour on the other account
if the kept leg is only 30 min); if neither lands, the normal one-hour booking runs.

Use `--wait-until 09:00:00` to log in early (eliminating the ~5s login delay) and fire the first booking attempt right at 9 AM. Everything else that can happen early does:
the reservation lookup, the weekend decision, the 2nd login, and a connection warm-up 2 s
before the target, so 9 AM starts straight at the search. Schedule the job at **8:55 AM** instead of 9 AM when using this flag.

## Scheduling

GitHub Actions has unpredictable queue delays and is **not suitable** for this time-critical task. Use one of the options below.

### Option 1: macOS launchd (requires Mac on and awake at 9 AM)

A plist is provided at `com.user.lifetime-reserve.plist`. Copy it to `~/Library/LaunchAgents/` and update the paths to match your machine, then:

```bash
launchctl load ~/Library/LaunchAgents/com.user.lifetime-reserve.plist

# Trigger manually
launchctl start com.user.lifetime-reserve

# Watch logs
tail -f reserve.log
```

### Option 2: VPS with cron (~$4/month, most reliable)

Any cheap VPS works (e.g. Hetzner CAX11 ~$4/mo). Cron fires within seconds of schedule.

```bash
timedatectl set-timezone America/New_York
apt update && apt install -y python3 python3-pip git
git clone https://github.com/HongruLiu-personal/lifetime-reserve.git
cd lifetime-reserve && pip3 install requests
nano config.json   # paste your config

crontab -e
# Add:
55 8 * * * cd /root/lifetime-reserve && python3 reserve.py --auto --wait-until 09:00:00 >> reserve.log 2>&1

# Verify it saved
crontab -l

# Check cron daemon is running
systemctl status cron

# Watch logs
tail -f reserve.log
```

### Option 3: GitHub Actions (manual trigger only)

The schedule is disabled in `.github/workflows/reserve.yml` due to queue delays, but the workflow supports manual runs:

```bash
gh workflow run reserve.yml
gh run list --limit 1
```

The `CONFIG_JSON` secret in the repo contains your `config.json` contents.
