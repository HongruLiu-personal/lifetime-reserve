"""Configuration — a typed, frozen dataclass with defaults in one place.

`load_config()` validates the required keys against the raw JSON (preserving the
original required set + error) and returns a `Config`. Every default that used to be
scattered as `config.get(key, default)` across the handlers now lives here, once.
Paths are absolute (resolved from this file), so behavior no longer depends on the
process working directory.
"""

import json
import logging
from dataclasses import dataclass, field, fields
from pathlib import Path

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent  # repo root
CONFIG_FILE = BASE_DIR / "config.json"
LOG_DIR = BASE_DIR / "logs"

REQUIRED = ["username", "password", "club_id", "sport", "duration", "days_ahead"]
SECOND_ACCOUNT_REQUIRED = ["username", "password", "member_id"]

# Weekend two-hour booking defaults (`two_hour` in config.json overrides any key).
# `splits` is ordered by preference: it is the last tiebreak after same-court and court
# preference, and 60+60 comes first so a lone surviving leg is still a full hour.
TWO_HOUR_DEFAULTS = {
    "days": ["Sat", "Sun"],
    "window_start": "7:00 AM",
    "window_minutes": 120,
    "splits": [[60, 60], [90, 30], [30, 90]],
}


class ConfigError(RuntimeError):
    """Raised for missing/invalid configuration. The CLI catches it and exits."""


@dataclass(frozen=True)
class Config:
    # Required in config.json (defaults here are belt-and-suspenders; load_config
    # enforces their presence). Defaults for the optional keys match the values the
    # old code passed to config.get(...).
    username: str = ""
    password: str = ""
    club_id: str = "36"
    sport: str = "Pickleball: Indoor"
    duration: int = 60
    days_ahead: int = 8
    preferred_times: list = field(default_factory=list)
    preferred_courts: list = field(default_factory=list)
    member_ids: list = field(default_factory=list)
    retry_count: int = 3
    retry_delay_seconds: int = 10
    slack_bot_token: str = ""
    slack_channel: str = ""
    slack_signing_secret: str = ""
    # Optional household profile with its own login, used for the weekend two-hour
    # booking: {"username", "password", "member_id"}. Feature is off when absent.
    second_account: dict = None
    two_hour: dict = field(default_factory=dict)

    @property
    def has_second_account(self) -> bool:
        return bool(self.second_account)

    @property
    def second_member_id(self):
        return self.second_account.get("member_id") if self.second_account else None

    def two_hour_settings(self) -> dict:
        return {**TWO_HOUR_DEFAULTS, **(self.two_hour or {})}

    @classmethod
    def from_dict(cls, d: dict) -> "Config":
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            # A typo like "preferred_time" (missing s) would otherwise be silently
            # ignored and fall back to a default — warn so it's noticed.
            log.warning("Ignoring unknown config keys: %s", ", ".join(sorted(unknown)))
        return cls(**{k: v for k, v in d.items() if k in known})


def validate_config(data: dict) -> None:
    """Raise ConfigError if any required key is absent from the raw config dict."""
    missing = [k for k in REQUIRED if k not in data]
    if missing:
        raise ConfigError(f"Missing required config keys: {', '.join(missing)}")
    second = data.get("second_account")
    if second is not None:
        if not isinstance(second, dict):
            raise ConfigError("second_account must be an object")
        missing = [k for k in SECOND_ACCOUNT_REQUIRED if not second.get(k)]
        if missing:
            raise ConfigError(f"Missing second_account keys: {', '.join(missing)}")
    two_hour = data.get("two_hour")
    if two_hour is not None:
        if not isinstance(two_hour, dict):
            raise ConfigError("two_hour must be an object")
        total = two_hour.get("window_minutes", TWO_HOUR_DEFAULTS["window_minutes"])
        for split in two_hour.get("splits", TWO_HOUR_DEFAULTS["splits"]):
            if len(split) != 2 or sum(split) != total or max(split) > 90:
                raise ConfigError(
                    f"two_hour split {split} must be two legs summing to {total} min, "
                    "each at most 90 (Lifetime's per-booking limit)")


def load_config(path=CONFIG_FILE) -> Config:
    with open(path) as f:
        data = json.load(f)
    validate_config(data)
    return Config.from_dict(data)
