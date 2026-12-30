"""Unit tests for Scheduler, snooze helpers, NotificationManager, and PomodoroEngine."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from peektabdo.api.schema import EVENT_POMODORO_CHANGED, EVENT_REMINDER_TRIGGERED
from peektabdo.db import Database
from peektabdo.notifications import (
    ACTION_COMPLETE,
    ACTION_OPEN,
    ACTION_SNOOZE_15M,
    ACTION_SNOOZE_1H,
    ACTION_SNOOZE_TOMORROW,
    NotificationManager,
    build_task_actions,
)
from peektabdo.pomodoro import (
    PHASE_IDLE,
    PHASE_LONG_BREAK,
    PHASE_SHORT_BREAK,
    PHASE_WORK,
    PomodoroEngine,
)
from peektabdo.scheduler import Scheduler, compute_snooze_until


class FakeDateTimeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


class FakeMonoClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setenv("PEEKTABDO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PEEKTABDO_CONFIG_DIR", str(tmp_path / "config"))
    database = Database(tmp_path / "data" / "test.db")
    yield database
    database.close()


def _base_config() -> dict:
    return {
        "trash_retention_days": 30,
        "backup_keep_count": 3,
        "nag_default_interval_min": 10,
        "pomodoro": {
            "work_min": 25,
            "short_break_min": 5,
            "long_break_min": 15,
            "cycles_before_long": 2,
        },
    }


def test_compute_snooze_until() -> None:
    now = datetime(2026, 12, 26, 14, 30, 0, tzinfo=timezone.utc)
    assert compute_snooze_until("snooze_15m", now) == now + timedelta(minutes=15)
    assert compute_snooze_until("15m", now) == now + timedelta(minutes=15)
    assert compute_snooze_until("snooze_1h", now) == now + timedelta(hours=1)
    assert compute_snooze_until("1h", now) == now + timedelta(hours=1)

    tmr = compute_snooze_until("snooze_tomorrow", now)
    assert tmr.date() == (now.date() + timedelta(days=1))
    assert (tmr.hour, tmr.minute, tmr.second) == (9, 0, 0)
    assert compute_snooze_until("tomorrow", now) == tmr

    iso = compute_snooze_until("2026-12-28T10:00:00Z", now)
    assert iso == datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)

    with pytest.raises(ValueError):
        compute_snooze_until("not-a-valid-snooze", now)


def test_scheduler_due_offset_and_single_notification(db: Database) -> None:
    start = datetime(2026, 12, 26, 10, 0, 0, tzinfo=timezone.utc)
    clock = FakeDateTimeClock(start)
    notifier = MagicMock()
    events: list[tuple[str, dict]] = []

    due = (start + timedelta(minutes=30)).isoformat()
    task = db.create_task("Standup", due_at=due, remind_offset_min=10)
    db.create_task("No due date")
    done_task = db.create_task("Already done", due_at=due)
    db.complete_task(done_task.id, trash_completed_mode=False)

    sched = Scheduler(
        db=db,
        config_getter=_base_config,
        notifier=notifier,
        on_event=lambda et, p: events.append((et, p)),
        clock=clock,
    )

    # 19 minutes before due (offset is 10) -> no notification, but maintenance runs.
    clock.advance(minutes=11)
    res1 = sched.tick()
    assert res1["notified"] == []
    assert res1["maintenance_ran"] is True
    assert res1["backup_path"] is not None
    notifier.notify_task.assert_not_called()

    # 10 minutes before due -> notify once! Maintenance does not re-run same day.
    clock.advance(minutes=9)
    res2 = sched.tick()
    assert res2["notified"] == [task.id]
    assert res2["maintenance_ran"] is False
    notifier.notify_task.assert_called_once()
    call_args = notifier.notify_task.call_args
    assert call_args.args[0].id == task.id
    assert call_args.kwargs["urgent"] is False
    assert call_args.kwargs["reason"] == "due"
    assert events[-1][0] == EVENT_REMINDER_TRIGGERED

    # Next tick -> does not re-notify (nag is disabled).
    clock.advance(minutes=20)
    res3 = sched.tick()
    assert res3["notified"] == []
    assert res3["nagged"] == []
    notifier.notify_task.assert_called_once()


def test_scheduler_snooze_and_nag_mode(db: Database) -> None:
    start = datetime(2026, 12, 26, 9, 0, 0, tzinfo=timezone.utc)
    clock = FakeDateTimeClock(start)
    notifier = MagicMock()
    events: list[tuple[str, dict]] = []

    task = db.create_task(
        "Take medicine",
        due_at=start.isoformat(),
        nag_enabled=True,
        nag_interval_min=10,
    )
    sched = Scheduler(
        db=db,
        config_getter=_base_config,
        notifier=notifier,
        on_event=lambda et, p: events.append((et, p)),
        clock=clock,
    )

    # Initial due notification (urgent because nag_enabled=True).
    res1 = sched.tick()
    assert res1["notified"] == [task.id]
    assert notifier.notify_task.call_args.kwargs["urgent"] is True
    assert notifier.notify_task.call_args.kwargs["reason"] == "nag"

    # 5 minutes later -> too early for next nag.
    clock.advance(minutes=5)
    assert sched.tick()["nagged"] == []

    # 10 minutes after first notify -> nag fires!
    clock.advance(minutes=5)
    res2 = sched.tick()
    assert res2["nagged"] == [task.id]
    assert notifier.notify_task.call_count == 2

    # Snooze for 15 minutes -> silenced until expiry.
    snooze_target = compute_snooze_until("snooze_15m", clock.now)
    db.update_task(task.id, snoozed_until=snooze_target.isoformat())
    clock.advance(minutes=12)
    res3 = sched.tick()
    assert res3["notified"] == []
    assert res3["nagged"] == []

    # Snooze expires -> notifies and clears snoozed_until.
    clock.advance(minutes=3)
    res4 = sched.tick()
    assert res4["notified"] == [task.id]
    assert db.get_task(task.id).snoozed_until is None
    assert notifier.notify_task.call_count == 3


def test_scheduler_daily_maintenance_purges_and_backs_up(db: Database) -> None:
    start = datetime(2026, 12, 26, 8, 0, 0, tzinfo=timezone.utc)
    clock = FakeDateTimeClock(start)
    notifier = MagicMock()

    old_trashed = db.create_task("Old trashed")
    db.soft_delete_task(old_trashed.id)
    db.update_task(old_trashed.id, trashed_at=(start - timedelta(days=45)).isoformat())

    sched = Scheduler(db=db, config_getter=_base_config, notifier=notifier, clock=clock)
    res1 = sched.tick()
    assert res1["maintenance_ran"] is True
    assert res1["purged_count"] == 1
    assert db.get_task(old_trashed.id) is None

    # Same day: skipped.
    clock.advance(hours=5)
    assert sched.tick()["maintenance_ran"] is False

    # Next day: runs again.
    clock.advance(hours=20)
    res2 = sched.tick()
    assert res2["maintenance_ran"] is True
    assert Path(res2["backup_path"]).exists()


def test_scheduler_async_run_stops_cleanly(db: Database) -> None:
    clock = FakeDateTimeClock(datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc))
    notifier = MagicMock()
    sched = Scheduler(db=db, config_getter=_base_config, notifier=notifier, clock=clock)

    async def _run():
        stop = asyncio.Event()
        task = asyncio.create_task(sched.run(stop, interval_sec=0.1))
        await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=1.0)

    asyncio.run(_run())
    assert sched._last_maintenance_date == clock.now.date()


def test_pomodoro_full_cycle_pause_resume_and_persistence(db: Database) -> None:
    clock = FakeMonoClock(0.0)
    notifier = MagicMock()
    events: list[tuple[str, dict]] = []
    task = db.create_task("Write tests")

    engine = PomodoroEngine(
        db=db,
        config_getter=_base_config,
        on_event=lambda et, p: events.append((et, p)),
        notifier=notifier,
        clock=clock,
    )

    assert engine.status()["phase"] == PHASE_IDLE

    st = engine.start(task_id=task.id)
    assert st["phase"] == PHASE_WORK
    assert st["duration_sec"] == 25 * 60
    assert st["remaining_sec"] == 25 * 60
    assert st["running"] is True
    assert events[-1][0] == EVENT_POMODORO_CHANGED

    # Advance 10 minutes and pause.
    clock.advance(600)
    assert engine.status()["remaining_sec"] == 900
    paused = engine.pause()
    assert paused["paused"] is True
    assert paused["running"] is False
    assert paused["remaining_sec"] == 900

    # Time passing while paused must not consume remaining time.
    clock.advance(500)
    assert engine.tick()["remaining_sec"] == 900

    # Resume and finish work phase #1 -> short_break.
    resumed = engine.resume()
    assert resumed["paused"] is False
    clock.advance(900)
    after_w1 = engine.tick()
    assert after_w1["phase"] == PHASE_SHORT_BREAK
    assert after_w1["cycle"] == 1
    assert after_w1["duration_sec"] == 5 * 60
    notifier.notify_simple.assert_called_once()

    sessions = db.list_pomodoro_sessions(task_id=task.id)
    assert len(sessions) == 1
    assert sessions[0].completed is True
    assert sessions[0].phase == PHASE_WORK
    assert sessions[0].duration_sec == 25 * 60

    # Finish short break -> work #2.
    clock.advance(5 * 60)
    after_sb = engine.tick()
    assert after_sb["phase"] == PHASE_WORK

    # Finish work #2 -> cycles_before_long=2 => long_break!
    clock.advance(25 * 60)
    after_w2 = engine.tick()
    assert after_w2["phase"] == PHASE_LONG_BREAK
    assert after_w2["cycle"] == 2
    assert after_w2["duration_sec"] == 15 * 60
    assert len(db.list_pomodoro_sessions(task_id=task.id)) == 2

    # Finish long break -> back to work, cycle reset to 0.
    clock.advance(15 * 60)
    after_lb = engine.tick()
    assert after_lb["phase"] == PHASE_WORK
    assert after_lb["cycle"] == 0


def test_pomodoro_skip_and_stop(db: Database) -> None:
    clock = FakeMonoClock(0.0)
    engine = PomodoroEngine(db=db, config_getter=_base_config, clock=clock)

    t = db.create_task("Deep work")
    engine.start(task_id=t.id)
    clock.advance(300)

    # Skipping work goes to short_break without recording a completed session.
    st = engine.skip_phase()
    assert st["phase"] == PHASE_SHORT_BREAK
    assert db.list_pomodoro_sessions() == []

    # Skipping short_break returns to work.
    assert engine.skip_phase()["phase"] == PHASE_WORK

    # Stop with record_partial=True persists elapsed incomplete work session.
    clock.advance(120)
    stopped = engine.stop(record_partial=True)
    assert stopped["phase"] == PHASE_IDLE
    assert stopped["task_id"] is None
    assert stopped["cycle"] == 0

    sessions = db.list_pomodoro_sessions(task_id=t.id)
    assert len(sessions) == 1
    assert sessions[0].completed is False
    assert sessions[0].duration_sec == 120


def test_notifications_actions_and_headless_fallback() -> None:
    actions = build_task_actions()
    keys = actions[0::2]
    assert keys == [
        ACTION_COMPLETE,
        ACTION_SNOOZE_15M,
        ACTION_SNOOZE_1H,
        ACTION_SNOOZE_TOMORROW,
        ACTION_OPEN,
    ]
    assert len(actions) == 10

    received: list[tuple[str, str]] = []
    with (
        patch.object(NotificationManager, "_init_gio", return_value=False),
        patch.object(NotificationManager, "_init_dbus_python", return_value=False),
    ):
        mgr = NotificationManager(on_action=lambda tid, act: received.append((tid, act)))
        assert mgr.available is False
        assert mgr.notify_simple("Hi", "Body") is None
        mgr.close(42)
        mgr.shutdown()

    # Verify action dispatch and close cleanup without needing a real daemon.
    mgr._notif_to_task[7] = "task-123"
    mgr._task_to_notif["task-123"] = 7
    mgr._dispatch_action(7, ACTION_SNOOZE_15M)
    mgr._dispatch_action(7, "default")
    assert received == [("task-123", ACTION_SNOOZE_15M), ("task-123", ACTION_OPEN)]

    mgr._forget_notification(7)
    mgr._dispatch_action(7, ACTION_COMPLETE)
    assert len(received) == 2


def test_custom_snooze_presets_and_feedback(db: Database) -> None:
    from peektabdo.config import normalize_snooze_spec, validate_config

    assert normalize_snooze_spec("+5 min") == "5m"
    assert normalize_snooze_spec("snooze_2h") == "2h"
    assert normalize_snooze_spec("3 days") == "3d"
    assert normalize_snooze_spec("tonight") == "tonight"
    assert normalize_snooze_spec("invalid") is None

    cfg = validate_config(
        {
            "notifications": {
                "snooze_presets": ["5m", "+30m", "2h", "tonight", "tomorrow", "bad"],
                "nag_resume_after_snooze": False,
                "confirm_actions": True,
            }
        }
    )
    assert cfg["notifications"]["snooze_presets"] == ["5m", "30m", "2h", "tonight"]
    assert cfg["notifications"]["nag_resume_after_snooze"] is False
    assert cfg["notifications"]["confirm_actions"] is True

    actions = build_task_actions(cfg["notifications"]["snooze_presets"])
    assert actions[0::2] == [
        ACTION_COMPLETE,
        "snooze_5m",
        "snooze_30m",
        "snooze_2h",
        "snooze_tonight",
        ACTION_OPEN,
    ]
    assert actions[1::2] == ["Complete", "+5 min", "+30 min", "+2 hours", "Tonight", "Open"]

    now = datetime(2026, 12, 26, 14, 0, 0, tzinfo=timezone.utc)
    assert compute_snooze_until("snooze_30m", now) == now + timedelta(minutes=30)
    assert compute_snooze_until("snooze_2h", now) == now + timedelta(hours=2)
    assert compute_snooze_until("snooze_2d", now) == now + timedelta(days=2)
    tonight = compute_snooze_until("snooze_tonight", now)
    assert (tonight.hour, tonight.minute, tonight.date()) == (18, 0, now.date())

    # After 18:00, tonight rolls over to next day 18:00
    late = datetime(2026, 12, 26, 19, 30, 0, tzinfo=timezone.utc)
    tonight_late = compute_snooze_until("tonight", late)
    assert (tonight_late.hour, tonight_late.minute, tonight_late.date()) == (18, 0, late.date() + timedelta(days=1))

    # Scheduler respects nag_resume_after_snooze=True vs False
    clock = FakeDateTimeClock(now)
    notifier = MagicMock()
    task_resume = db.create_task("Nag resume", due_at=now.isoformat(), nag_enabled=True, nag_interval_min=5)
    db.update_task(
        task_resume.id,
        last_notified_at=now.isoformat(),
        snoozed_until=(now + timedelta(minutes=10)).isoformat(),
    )
    sched_on = Scheduler(
        db=db,
        config_getter=lambda: {**_base_config(), "notifications": {"nag_resume_after_snooze": True, "snooze_presets": ["5m", "30m"]}},
        notifier=notifier,
        clock=clock,
    )
    clock.advance(minutes=10)
    sched_on.tick()
    assert db.get_task(task_resume.id).nag_enabled is True
    assert notifier.notify_task.call_args.kwargs["urgent"] is True
    assert notifier.notify_task.call_args.kwargs["reason"] == "nag"
    assert notifier.notify_task.call_args.kwargs["snooze_presets"] == ["5m", "30m"]

    task_stop = db.create_task("Nag stop", due_at=clock.now.isoformat(), nag_enabled=True, nag_interval_min=5)
    db.update_task(
        task_stop.id,
        last_notified_at=clock.now.isoformat(),
        snoozed_until=(clock.now + timedelta(minutes=10)).isoformat(),
    )
    sched_off = Scheduler(
        db=db,
        config_getter=lambda: {**_base_config(), "notifications": {"nag_resume_after_snooze": False}},
        notifier=notifier,
        clock=clock,
    )
    clock.advance(minutes=10)
    sched_off.tick()
    assert db.get_task(task_stop.id).nag_enabled is False
    assert notifier.notify_task.call_args.kwargs["urgent"] is False
    assert notifier.notify_task.call_args.kwargs["reason"] == "due"

    # NotificationManager.close_task_notification clears tracked task ID
    with (
        patch.object(NotificationManager, "_init_gio", return_value=False),
        patch.object(NotificationManager, "_init_dbus_python", return_value=False),
    ):
        mgr = NotificationManager()
    mgr._task_to_notif["t1"] = 99
    mgr._notif_to_task[99] = "t1"
    mgr.close_task_notification("t1")
    assert "t1" not in mgr._task_to_notif
    assert 99 not in mgr._notif_to_task
