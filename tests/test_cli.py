"""B1: hard failures of a direct run post a Slack alert (unless --no-notify)."""

import pytest

from lifetime_reserve.config import Config
from lifetime_reserve import cli

CFG = Config.from_dict({"username": "u", "password": "p",
                        "slack_bot_token": "tok", "slack_channel": "C"})


@pytest.fixture(autouse=True)
def _no_side_effects(monkeypatch):
    monkeypatch.setattr(cli, "setup_file_logging", lambda: None)
    monkeypatch.setattr(cli, "load_config", lambda: CFG)
    monkeypatch.setattr(cli.time, "sleep", lambda *_: None)  # skip login-retry backoff
    monkeypatch.setattr(cli, "emit_report", lambda text: None)


class BoomClient:
    def login(self, u, p):
        raise RuntimeError("api down")


class OkClient:
    def login(self, u, p):
        return ("t", "s")


def test_hard_failure_notifies_and_exits(monkeypatch):
    monkeypatch.setattr(cli, "LifetimeClient", lambda: BoomClient())
    notified = {}
    monkeypatch.setattr(cli, "notify", lambda config, text, **k: notified.update(text=text))
    with pytest.raises(SystemExit) as ei:
        cli.main(["--auto"])
    assert ei.value.code == 1
    assert "failed" in notified["text"]


def test_hard_failure_with_no_notify_is_silent(monkeypatch):
    monkeypatch.setattr(cli, "LifetimeClient", lambda: BoomClient())
    called = []
    monkeypatch.setattr(cli, "notify", lambda *a, **k: called.append(1))
    with pytest.raises(SystemExit) as ei:
        cli.main(["--auto", "--no-notify"])
    assert ei.value.code == 1
    assert called == []                       # server owns the reply; no double-post


def test_success_notifies_report(monkeypatch):
    monkeypatch.setattr(cli, "LifetimeClient", lambda: OkClient())
    monkeypatch.setattr(cli.modes, "prepare_auto", lambda client, config: None)
    monkeypatch.setattr(cli, "dispatch", lambda args, client, config, plan=None, **k: "THE REPORT")
    notified = {}
    monkeypatch.setattr(cli, "notify", lambda config, text, **k: notified.update(text=text))
    cli.main(["--auto"])                       # no SystemExit
    assert notified["text"] == "THE REPORT"


# ── pre-9 AM work: plan before waiting, warm-up just before the target ───────

class _Clock:
    """Fake monotonic clock that advances only when sleep() is called."""
    def __init__(self):
        self.now = 1000.0
    def monotonic(self):
        self.now += 0.0005        # time passes while spinning, or the spin never ends
        return self.now
    def sleep(self, s):
        self.now += max(s, 0.001)


def _freeze_wall(monkeypatch, seconds_before_target):
    from datetime import datetime as real_dt, timedelta as td
    target = real_dt(2026, 12, 4, 9, 0, 0)
    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return target - td(seconds=seconds_before_target)
    monkeypatch.setattr(cli, "datetime", FakeDT)


def test_wait_until_warms_before_target(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cli.time, "sleep", clock.sleep)
    _freeze_wall(monkeypatch, 300)
    start = clock.now
    warmed_at = []
    cli.wait_until("09:00:00", warm=lambda: warmed_at.append(clock.now))
    assert len(warmed_at) == 1
    assert abs((warmed_at[0] - start) - (300 - cli.WARM_LEAD_SECONDS)) < 0.05
    assert clock.now - start >= 300


def test_wait_until_skips_warm_when_target_too_close(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(cli.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(cli.time, "sleep", clock.sleep)
    _freeze_wall(monkeypatch, 1.0)
    called = []
    cli.wait_until("09:00:00", warm=lambda: called.append(1))
    assert called == []


PLAN = cli.modes.AutoPlan(today=None)


def test_main_prepares_plan_before_waiting(monkeypatch):
    order = []
    monkeypatch.setattr(cli, "LifetimeClient", lambda: OkClient())
    monkeypatch.setattr(cli.modes, "prepare_auto",
                        lambda client, config: order.append("prepare") or PLAN)
    monkeypatch.setattr(cli, "wait_until", lambda hhmmss, warm=None: order.append("wait"))
    seen = {}
    monkeypatch.setattr(cli, "dispatch",
                        lambda args, client, config, plan=None, **k: seen.update(plan=plan) or "R")
    monkeypatch.setattr(cli, "notify", lambda *a, **k: None)
    cli.main(["--auto", "--wait-until", "09:00:00"])
    assert order == ["prepare", "wait"]
    assert seen["plan"] is PLAN


def test_main_non_auto_builds_no_plan(monkeypatch):
    monkeypatch.setattr(cli, "LifetimeClient", lambda: OkClient())
    called = []
    monkeypatch.setattr(cli.modes, "prepare_auto", lambda *a: called.append(1))
    monkeypatch.setattr(cli, "dispatch", lambda args, client, config, plan=None, **k: None)
    cli.main(["--list"])
    assert called == []
