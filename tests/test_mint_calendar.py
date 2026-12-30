"""Tests for Mint Calendar (Clockenstein) sync, recurrence expansion, and DB v2 migration.

Author: AtomicDonuts
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from dateutil.tz import tzlocal

from peektabdo.config import default_config, validate_config
from peektabdo.daemon import PeekTabDoDaemon
from peektabdo.db import SCHEMA_VERSION, Database
from peektabdo.mint_calendar import (
    CALENDAR_ACCOUNT_ID,
    CALENDAR_ID,
    CALENDAR_PROVIDER,
    MintCalendarSync,
)
from peektabdo.recurrence import compute_next_occurrence


def _make_sync(
    tmp_path: Path,
    cfg: dict[str, Any] | None = None,
) -> tuple[Database, MintCalendarSync, dict[str, Any], list[int], Path]:
    db = Database(tmp_path / "peektabdo.db")
    state_cfg = cfg if cfg is not None else default_config()
    calls: list[int] = []
    cal_dir = tmp_path / "clockenstein"

    sync = MintCalendarSync(
        db=db,
        config_getter=lambda: state_cfg,
        data_dir=cal_dir,
        notify_fn=lambda: calls.append(1),
        debounce_sec=0.05,
    )
    return db, sync, state_cfg, calls, cal_dir


def _read_clockenstein_rows(cal_dir: Path) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    conn = sqlite3.connect(str(cal_dir / "calendars.db"))
    conn.row_factory = sqlite3.Row
    try:
        cals = conn.execute(
            "SELECT * FROM calendars WHERE provider = ? AND account_id = ? ORDER BY id",
            (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID),
        ).fetchall()
        evts = conn.execute(
            "SELECT * FROM events WHERE provider = ? AND account_id = ? AND calendar_id = ? ORDER BY event_key",
            (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
        ).fetchall()
        return cals, evts
    finally:
        conn.close()


def test_initial_sync_creates_readonly_silent_calendar(tmp_path: Path) -> None:
    db, sync, _cfg, calls, cal_dir = _make_sync(tmp_path)
    try:
        now = datetime.now(tzlocal()).replace(hour=10, minute=0, second=0, microsecond=0)
        db.create_task(title="Dentist", due_at=now.isoformat())

        res = sync.sync_now()
        assert res["changed"] is True
        assert res["calendar_exists"] is True
        assert res["synced_events"] == 1
        assert len(calls) == 1

        cals, evts = _read_clockenstein_rows(cal_dir)
        cal_ids = {c["id"]: c for c in cals}
        assert CALENDAR_ID in cal_ids
        assert "personal" in cal_ids  # fallback local calendar kept
        edge_cal = cal_ids[CALENDAR_ID]
        assert edge_cal["name"] == "PeekTabDo"
        assert edge_cal["reminders"] == 0
        assert edge_cal["writable"] == 0
        assert edge_cal["visible"] == 1

        assert len(evts) == 1
        assert evts[0]["editable"] == 0
        assert evts[0]["event_type"] == "default"
        assert evts[0]["summary"] == "Dentist"
    finally:
        db.close()


def test_sync_preserves_user_calendar_preferences(tmp_path: Path) -> None:
    db, sync, _cfg, calls, cal_dir = _make_sync(tmp_path)
    try:
        now = datetime.now(tzlocal()).replace(hour=11, minute=0, second=0, microsecond=0)
        db.create_task(title="First", due_at=now.isoformat())
        sync.sync_now()

        # User customizes calendar inside Mint Calendar
        conn = sqlite3.connect(str(cal_dir / "calendars.db"))
        conn.execute(
            "UPDATE calendars SET name = ?, color = ?, visible = 0 WHERE id = ?",
            ("My Reminders", "#ff5500", CALENDAR_ID),
        )
        conn.commit()
        conn.close()

        db.create_task(title="Second", due_at=(now + timedelta(hours=2)).isoformat())
        res = sync.sync_now()
        assert res["changed"] is True
        assert len(calls) == 2

        cals, evts = _read_clockenstein_rows(cal_dir)
        edge_cal = next(c for c in cals if c["id"] == CALENDAR_ID)
        assert edge_cal["name"] == "My Reminders"
        assert edge_cal["color"] == "#ff5500"
        assert edge_cal["visible"] == 0
        assert len(evts) == 2
    finally:
        db.close()


def test_duration_midnight_clamp_and_all_day(tmp_path: Path) -> None:
    db, sync, _cfg, _calls, cal_dir = _make_sync(tmp_path)
    try:
        tz = tzlocal()
        t_default = datetime(2026, 5, 10, 14, 0, 0, tzinfo=tz)
        t_explicit = datetime(2026, 5, 10, 16, 0, 0, tzinfo=tz)
        t_explicit_end = datetime(2026, 5, 10, 17, 30, 0, tzinfo=tz)
        t_late = datetime(2026, 5, 10, 23, 50, 0, tzinfo=tz)
        t_all_day = datetime(2026, 5, 11, 0, 0, 0, tzinfo=tz)

        db.create_task(title="Default15", due_at=t_default.isoformat())
        db.create_task(title="Explicit", due_at=t_explicit.isoformat(), end_at=t_explicit_end.isoformat())
        db.create_task(title="LateClamp", due_at=t_late.isoformat())
        db.create_task(title="AllDay", due_at=t_all_day.isoformat(), all_day=True)

        sync.sync_now()
        _cals, evts = _read_clockenstein_rows(cal_dir)
        by_title = {e["summary"]: e for e in evts}

        assert by_title["Default15"]["all_day"] == 0
        assert datetime.fromisoformat(by_title["Default15"]["end"]) - datetime.fromisoformat(
            by_title["Default15"]["start"]
        ) == timedelta(minutes=15)

        assert datetime.fromisoformat(by_title["Explicit"]["end"]) - datetime.fromisoformat(
            by_title["Explicit"]["start"]
        ) == timedelta(minutes=90)

        late_start = datetime.fromisoformat(by_title["LateClamp"]["start"])
        late_end = datetime.fromisoformat(by_title["LateClamp"]["end"])
        assert late_end.date() == late_start.date()
        assert (late_end.hour, late_end.minute) == (23, 59)

        assert by_title["AllDay"]["all_day"] == 1
        assert by_title["AllDay"]["start"] == "2026-05-11"
        assert by_title["AllDay"]["end"] == "2026-05-11"
    finally:
        db.close()


def test_checklist_plain_bullets_and_zero_churn_diff(tmp_path: Path) -> None:
    db, sync, _cfg, calls, cal_dir = _make_sync(tmp_path)
    try:
        due = datetime(2026, 6, 1, 9, 0, 0, tzinfo=tzlocal())
        task = db.create_task(
            title="Pack bag",
            description="Weekend trip",
            due_at=due.isoformat(),
            checklist=["Passport", "Charger"],
        )
        sync.sync_now()
        assert len(calls) == 1

        _cals, evts = _read_clockenstein_rows(cal_dir)
        assert evts[0]["description"] == "Weekend trip\n\n• Passport\n• Charger"

        conn = sqlite3.connect(str(cal_dir / "calendars.db"))
        rev_before = conn.execute(
            "SELECT revision FROM calendars WHERE id = ?", (CALENDAR_ID,)
        ).fetchone()[0]
        conn.close()

        # Check checklist item, reorder, snooze, and update last_notified_at
        db.update_checklist_item(task.checklist[0].id, checked=True)
        db.reorder_tasks([task.id])
        db.update_task(
            task.id,
            snoozed_until=(due + timedelta(minutes=30)).isoformat(),
            last_notified_at=due.isoformat(),
        )

        res = sync.sync_now()
        assert res["changed"] is False
        assert len(calls) == 1  # No redundant D-Bus notify

        conn = sqlite3.connect(str(cal_dir / "calendars.db"))
        rev_after = conn.execute(
            "SELECT revision FROM calendars WHERE id = ?", (CALENDAR_ID,)
        ).fetchone()[0]
        conn.close()
        assert rev_after == rev_before

        # Original due_at kept despite snooze
        _cals, evts2 = _read_clockenstein_rows(cal_dir)
        assert datetime.fromisoformat(evts2[0]["start"]).replace(tzinfo=None) == due.replace(tzinfo=None)
    finally:
        db.close()


def test_recurring_occurrences_and_completion_advance(tmp_path: Path) -> None:
    db, sync, _cfg, _calls, cal_dir = _make_sync(tmp_path)
    try:
        tz = tzlocal()
        past_due = datetime(2026, 1, 1, 9, 0, 0, tzinfo=tz)
        water = db.create_task(
            title="Drink water",
            due_at=past_due.isoformat(),
            rrule="RRULE:FREQ=DAILY",
            recurrence_mode="calendar",
            calendar_occurrences=1,
        )
        weekly = db.create_task(
            title="Team sync",
            due_at=datetime(2026, 6, 1, 10, 0, 0, tzinfo=tz).isoformat(),
            end_at=datetime(2026, 6, 1, 11, 0, 0, tzinfo=tz).isoformat(),
            rrule="RRULE:FREQ=WEEKLY",
            recurrence_mode="calendar",
            calendar_occurrences=4,
        )
        after_done = db.create_task(
            title="Change sheets",
            due_at=datetime(2026, 6, 2, 12, 0, 0, tzinfo=tz).isoformat(),
            rrule="RRULE:FREQ=DAILY;INTERVAL=14",
            recurrence_mode="completion",
            calendar_occurrences=5,
        )

        sync.sync_now()
        _cals, evts = _read_clockenstein_rows(cal_dir)
        water_evts = [e for e in evts if e["summary"] == "Drink water"]
        weekly_evts = [e for e in evts if e["summary"] == "Team sync"]
        after_evts = [e for e in evts if e["summary"] == "Change sheets"]

        assert len(water_evts) == 1
        assert water_evts[0]["start"].startswith("2026-01-01T09:00:00")
        assert len(weekly_evts) == 4
        assert [e["start"][:10] for e in weekly_evts] == [
            "2026-06-01",
            "2026-06-08",
            "2026-06-15",
            "2026-06-22",
        ]
        # Completion mode always shows only 1 occurrence
        assert len(after_evts) == 1

        # Completing water on 2026-01-01 advances it to 2026-01-02
        db.complete_task(
            water.id,
            next_due_fn=compute_next_occurrence,
            completed_at=past_due + timedelta(hours=1),
        )
        sync.sync_now()
        _cals, evts2 = _read_clockenstein_rows(cal_dir)
        water_evts2 = [e for e in evts2 if e["summary"] == "Drink water"]
        assert len(water_evts2) == 1
        assert water_evts2[0]["start"].startswith("2026-01-02T09:00:00")
    finally:
        db.close()


def test_keep_completed_and_trash_modes_and_exclusions(tmp_path: Path) -> None:
    db, sync, cfg, _calls, cal_dir = _make_sync(tmp_path)
    try:
        due = datetime(2026, 6, 5, 15, 0, 0, tzinfo=tzlocal())
        t_completed_classic = db.create_task(title="Classic Done", due_at=due.isoformat())
        db.complete_task(t_completed_classic.id, trash_completed_mode=False)

        t_completed_trash = db.create_task(title="Trash Done", due_at=due.isoformat())
        db.complete_task(t_completed_trash.id, trash_completed_mode=True)

        t_deleted = db.create_task(title="Deleted Task", due_at=due.isoformat())
        db.soft_delete_task(t_deleted.id)

        db.create_task(title="Undated Task", due_at=None)
        place = db.create_place("Office", wifi_ssids=["CorpNet"])
        db.create_task(title="Active Task", due_at=due.isoformat(), place_id=place.id)

        # Default keep_completed = False
        sync.sync_now()
        _cals, evts = _read_clockenstein_rows(cal_dir)
        summaries = {e["summary"]: e for e in evts}
        assert set(summaries.keys()) == {"Active Task"}
        assert summaries["Active Task"]["location"] == "Office"

        # keep_completed = True keeps both classic and trash-completed, exact titles, excludes deleted
        cfg["mint_calendar"]["keep_completed"] = True
        sync.sync_now()
        _cals, evts2 = _read_clockenstein_rows(cal_dir)
        assert {e["summary"] for e in evts2} == {
            "Active Task",
            "Classic Done",
            "Trash Done",
        }
    finally:
        db.close()


def test_disable_sync_removes_or_clears_calendar(tmp_path: Path) -> None:
    db, sync, cfg, calls, cal_dir = _make_sync(tmp_path)
    try:
        due = datetime(2026, 6, 10, 9, 0, 0, tzinfo=tzlocal())
        db.create_task(title="Meeting", due_at=due.isoformat())
        sync.sync_now()
        assert len(calls) == 1

        cfg["mint_calendar"]["enabled"] = False
        res = sync.sync_now()
        assert res["changed"] is True
        assert res["calendar_exists"] is False
        assert len(calls) == 2

        cals, evts = _read_clockenstein_rows(cal_dir)
        assert all(c["id"] != CALENDAR_ID for c in cals)
        assert evts == []

        # Edge case: if peektabdo is somehow the sole local calendar, clear its events only
        cfg["mint_calendar"]["enabled"] = True
        sync.sync_now()
        conn = sqlite3.connect(str(cal_dir / "calendars.db"))
        conn.execute("DELETE FROM calendars WHERE id = 'personal'")
        conn.commit()
        conn.close()

        assert sync.remove_calendar() is True
        cals2, evts2 = _read_clockenstein_rows(cal_dir)
        assert len(cals2) == 1
        assert cals2[0]["id"] == CALENDAR_ID
        assert evts2 == []
    finally:
        db.close()


def test_db_v1_to_v2_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
        INSERT INTO schema_version VALUES (1, '2026-01-01T00:00:00+00:00');
        CREATE TABLE lists (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, color TEXT NOT NULL DEFAULT '#3584e4',
            icon TEXT NOT NULL DEFAULT 'mail-unread-symbolic', position INTEGER NOT NULL DEFAULT 0,
            is_default INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        INSERT INTO lists VALUES ('inbox', 'Inbox', '#3584e4', 'mail-unread-symbolic', 0, 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, list_id TEXT, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active', trashed_reason TEXT, priority INTEGER NOT NULL DEFAULT 0,
            pinned INTEGER NOT NULL DEFAULT 0, due_at TEXT, end_at TEXT, all_day INTEGER NOT NULL DEFAULT 0,
            remind_offset_min INTEGER NOT NULL DEFAULT 0, nag_enabled INTEGER NOT NULL DEFAULT 0,
            nag_interval_min INTEGER NOT NULL DEFAULT 10, snoozed_until TEXT, last_notified_at TEXT,
            rrule TEXT, recurrence_mode TEXT NOT NULL DEFAULT 'calendar', is_habit INTEGER NOT NULL DEFAULT 0,
            streak_current INTEGER NOT NULL DEFAULT 0, streak_best INTEGER NOT NULL DEFAULT 0,
            place_id TEXT, place_trigger TEXT NOT NULL DEFAULT 'enter', place_armed INTEGER NOT NULL DEFAULT 1,
            position INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            completed_at TEXT, trashed_at TEXT, sync_version INTEGER NOT NULL DEFAULT 1
        );
        INSERT INTO tasks (id, list_id, title, created_at, updated_at)
        VALUES ('legacy-1', 'inbox', 'Keep me', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00');
        """
    )
    conn.commit()
    conn.close()

    assert SCHEMA_VERSION == 2
    db = Database(db_path)
    try:
        task = db.get_task("legacy-1")
        assert task is not None
        assert task.title == "Keep me"
        assert task.calendar_occurrences == 1
        ver = db._conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
        assert ver == 2
    finally:
        db.close()


def test_config_validation_mint_calendar() -> None:
    cfg = validate_config(
        {
            "mint_calendar": {
                "enabled": False,
                "keep_completed": True,
                "default_duration_min": 999,
                "calendar_name": "  Work Tasks  ",
                "calendar_color": "#2EC27E",
            }
        }
    )
    assert cfg["mint_calendar"]["enabled"] is False
    assert cfg["mint_calendar"]["keep_completed"] is True
    assert cfg["mint_calendar"]["default_duration_min"] == 240
    assert cfg["mint_calendar"]["calendar_name"] == "Work Tasks"
    assert cfg["mint_calendar"]["calendar_color"] == "#2ec27e"


def test_rest_api_calendar_status_and_sync(tmp_path: Path) -> None:
    async def _run() -> None:
        cal_dir = tmp_path / "clockenstein"
        daemon = PeekTabDoDaemon(
            db_path=tmp_path / "edge.db",
            config_path=tmp_path / "config.json",
            token_path=tmp_path / "api.token",
            enable_dbus=False,
            enable_notifications=False,
            enable_places=False,
            enable_mint_calendar=True,
            mint_calendar_data_dir=cal_dir,
            http_enabled=True,
            http_host="127.0.0.1",
            http_port=0,
            unix_socket=tmp_path / "daemon.sock",
        )
        await daemon.start()
        try:
            port = daemon.actual_http_port
            assert port is not None
            headers = {"Authorization": f"Bearer {daemon.token}"}
            base = f"http://127.0.0.1:{port}"
            due = datetime.now(tzlocal()).replace(hour=13, minute=0, second=0, microsecond=0).isoformat()

            async with aiohttp.ClientSession(headers=headers) as session:
                async with session.post(
                    f"{base}/v1/tasks",
                    json={"title": "API task", "due_at": due, "calendar_occurrences": 2},
                ) as resp:
                    assert resp.status == 201
                    created = await resp.json()
                    assert created["calendar_occurrences"] == 2

                async with session.post(f"{base}/v1/calendar/sync") as resp:
                    assert resp.status == 200
                    synced = await resp.json()
                    assert synced["calendar_exists"] is True
                    assert synced["synced_events"] == 1

                async with session.get(f"{base}/v1/calendar/status") as resp:
                    assert resp.status == 200
                    st = await resp.json()
                    assert st["installed"] is True
                    assert st["enabled"] is True
                    assert st["synced_events"] == 1

                # Strict validation rejects bool, float, and null for calendar_occurrences
                for bad_val in (True, 2.5, None, 0, 31):
                    async with session.patch(
                        f"{base}/v1/tasks/{created['id']}",
                        json={"calendar_occurrences": bad_val},
                    ) as resp:
                        assert resp.status == 400, f"Expected 400 for {bad_val!r}, got {resp.status}"
                    async with session.post(
                        f"{base}/v1/tasks",
                        json={"title": "Bad", "calendar_occurrences": bad_val},
                    ) as resp:
                        assert resp.status == 400, f"Expected 400 for POST {bad_val!r}, got {resp.status}"

                # Automatic hub-event wiring triggers debounced sync on task creation
                from peektabdo.api.schema import EVENT_TASK_CREATED
                scheduled: list[int] = []
                assert daemon.mint_calendar is not None
                orig_schedule = daemon.mint_calendar.schedule_sync
                daemon.mint_calendar.schedule_sync = lambda: scheduled.append(1)  # type: ignore[method-assign]
                try:
                    daemon.hub.publish(EVENT_TASK_CREATED, {"id": "test-ev"})
                finally:
                    daemon.mint_calendar.schedule_sync = orig_schedule  # type: ignore[method-assign]
                assert scheduled == [1]
        finally:
            await daemon.stop()

    asyncio.run(_run())
