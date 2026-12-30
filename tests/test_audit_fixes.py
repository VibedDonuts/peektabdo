"""Regression tests covering verified findings from the codebase audits.

Author: AtomicDonuts
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import socket
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from peektabdo.daemon import PeekTabDoDaemon
from peektabdo.db import (
    MAX_NAG_INTERVAL_MIN,
    MAX_REMIND_OFFSET_MIN,
    MAX_SNOOZE_MINUTES,
    Database,
)
from peektabdo.io_formats import export_json, import_ics, import_json
from peektabdo.models import HabitLog, Task
from peektabdo.recurrence import (
    InvalidRRuleError,
    calculate_streaks,
    compute_next_occurrence,
    validate_rrule,
)
from peektabdo.scheduler import Scheduler
from peektabdo.sync import ConflictStrategy, LocalJsonSyncProvider, PullResult, PushResult, SyncEngine, SyncProvider


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: Path, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = str(socket_path)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _unix_json(
    socket_path: Path,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    conn = _UnixHTTPConnection(socket_path, timeout=5.0)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, json.loads(raw) if raw.strip() else {}
    finally:
        conn.close()


def test_create_task_rolls_back_on_invalid_attachment(tmp_path: Path) -> None:
    """BUG-01: invalid attachment rejects task before inserting partial rows."""
    db = Database(tmp_path / "rollback.db")
    try:
        with pytest.raises(ValueError):
            db.create_task(
                title="Should not persist",
                checklist=["Item A"],
                tags=["leak"],
                attachments=[{"kind": "url", "target": "javascript:alert(1)"}],
            )
        # Subsequent unrelated commit must NOT flush any partial row.
        db.create_task(title="Valid task")
        tasks = db.list_tasks()
        assert [t.title for t in tasks] == ["Valid task"]
        assert db.list_tags() == []
    finally:
        db.close()


def test_import_json_atomic_and_preserves_other_tasks_checklist(tmp_path: Path) -> None:
    """BUG-07: imports roll back atomically and never steal checklist IDs."""
    db = Database(tmp_path / "import.db")
    try:
        t1 = db.create_task(title="Task One", checklist=[{"id": "cl-shared", "text": "Keep me"}])
        t2 = db.create_task(title="Task Two", checklist=[{"id": "cl-two", "text": "Old"}])

        # Attempt to overwrite t2 with a checklist item reusing t1's checklist ID.
        exported = json.loads(export_json(db))
        for item in exported["tasks"]:
            if item["id"] == t2.id:
                item["checklist"] = [{"id": "cl-shared", "text": "Hijacked"}]
        import_json(db, json.dumps(exported))

        t1_after = db.get_task(t1.id)
        t2_after = db.get_task(t2.id)
        assert t1_after is not None and [c.text for c in t1_after.checklist] == ["Keep me"]
        assert t2_after is not None and [c.text for c in t2_after.checklist] == ["Hijacked"]
        assert t2_after.checklist[0].id != "cl-shared"

        # Inject an invalid attachment halfway through import -> entire import rolls back.
        bad_payload = {
            "lists": [{"id": "new-list", "name": "TempList"}],
            "tasks": [
                {"id": "good-task", "title": "Should roll back"},
                {
                    "id": "bad-task",
                    "title": "Bad",
                    "attachments": [{"kind": "url", "target": "javascript:void(0)"}],
                },
            ],
        }
        with pytest.raises(ValueError):
            import_json(db, json.dumps(bad_payload))
        assert db.get_list("new-list") is None
        assert db.get_task("good-task") is None

        # ICS rollback check with malformed RRULE on second VTODO.
        bad_ics = "\r\n".join(
            [
                "BEGIN:VCALENDAR",
                "VERSION:2.0",
                "BEGIN:VTODO",
                "UID:ics-first",
                "SUMMARY:First ICS",
                "END:VTODO",
                "BEGIN:VTODO",
                "UID:ics-second",
                "SUMMARY:Second Bad ICS",
                "RRULE:FREQ=BOGUS",
                "END:VTODO",
                "END:VCALENDAR",
            ]
        )
        with pytest.raises((ValueError, InvalidRRuleError)):
            import_ics(db, bad_ics)
        assert db.get_task("ics-first") is None
    finally:
        db.close()


def test_rrule_validation_and_complete_does_not_exhaust_invalid(tmp_path: Path) -> None:
    """BUG-02: invalid RRULEs raise InvalidRRuleError instead of exhausting."""
    assert validate_rrule(None) is None
    assert validate_rrule("   ") is None
    assert validate_rrule("FREQ=DAILY") == "FREQ=DAILY"
    assert validate_rrule("RRULE:FREQ=DAILY") == "RRULE:FREQ=DAILY"
    with pytest.raises(InvalidRRuleError):
        validate_rrule("RRULE:FREQ=BOGUS")

    db = Database(tmp_path / "rrule.db")
    try:
        with pytest.raises(InvalidRRuleError):
            db.create_task(title="Bad rule", rrule="RRULE:FREQ=BOGUS")

        # Simulate legacy/corrupt row directly in DB to ensure complete_task raises and rolls back.
        t = db.create_task(title="Corrupt later", due_at="2026-06-01T09:00:00+00:00", rrule="RRULE:FREQ=DAILY")
        with db.transaction():
            db._conn.execute("UPDATE tasks SET rrule = 'RRULE:FREQ=BOGUS' WHERE id = ?", (t.id,))
        with pytest.raises(InvalidRRuleError):
            db.complete_task(t.id, next_due_fn=compute_next_occurrence)
        reloaded = db.get_task(t.id)
        assert reloaded is not None and reloaded.status == "active"
    finally:
        db.close()


def test_overdue_calendar_completion_advances_past_now() -> None:
    """EDGE-01: completing a 10-day-overdue daily task schedules after completed_at."""
    task = Task(
        title="Daily meds",
        due_at="2026-01-01T09:00:00+00:00",
        end_at="2026-01-01T09:15:00+00:00",
        rrule="RRULE:FREQ=DAILY",
        recurrence_mode="calendar",
    )
    completed = datetime(2026, 1, 11, 12, 0, tzinfo=timezone.utc)
    next_due, next_end = compute_next_occurrence(task, completed_at=completed, skipped=False)
    assert next_due == "2026-01-12T09:00:00+00:00"
    assert next_end == "2026-01-12T09:15:00+00:00"


def test_skip_task_exhausted_recurrence_transitions_status(tmp_path: Path) -> None:
    """BUG-03: skipping the final occurrence of COUNT=1 completes/trashes the task."""
    db = Database(tmp_path / "skip.db")
    try:
        t_trash = db.create_task(
            title="Final trash",
            due_at="2026-01-15T09:00:00+00:00",
            rrule="RRULE:FREQ=DAILY;COUNT=1",
        )
        res_trash = db.skip_task(
            t_trash.id,
            next_due_fn=compute_next_occurrence,
            skipped_at=datetime(2026, 1, 15, 9, 5, tzinfo=timezone.utc),
            trash_completed_mode=True,
        )
        assert res_trash is not None
        assert res_trash.status == "trashed"
        assert res_trash.trashed_reason == "completed"

        t_comp = db.create_task(
            title="Final complete",
            due_at="2026-01-15T09:00:00+00:00",
            rrule="RRULE:FREQ=DAILY;COUNT=1",
        )
        res_comp = db.skip_task(
            t_comp.id,
            next_due_fn=compute_next_occurrence,
            skipped_at=datetime(2026, 1, 15, 9, 5, tzinfo=timezone.utc),
            trash_completed_mode=False,
        )
        assert res_comp is not None
        assert res_comp.status == "completed"
    finally:
        db.close()


def test_habit_streak_resets_after_missed_period(tmp_path: Path) -> None:
    """BUG-04 / ETD-05: missed occurrences reset current streak while preserving best."""
    logs = [
        HabitLog(task_id="h1", occurred_at="2026-01-01T08:00:00+00:00", skipped=False),
        HabitLog(task_id="h1", occurred_at="2026-01-02T08:00:00+00:00", skipped=False),
        HabitLog(task_id="h1", occurred_at="2026-02-01T08:00:00+00:00", skipped=False),
    ]
    assert calculate_streaks(logs) == (1, 2)
    assert calculate_streaks(logs, rrule="RRULE:FREQ=DAILY") == (1, 2)

    db = Database(tmp_path / "streak.db")
    try:
        t = db.create_task(
            title="Read",
            due_at="2026-01-01T08:00:00+00:00",
            rrule="RRULE:FREQ=DAILY",
            is_habit=True,
        )
        t = db.complete_task(t.id, next_due_fn=compute_next_occurrence, completed_at=datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc))
        assert t is not None and (t.streak_current, t.streak_best) == (1, 1)
        t = db.complete_task(t.id, next_due_fn=compute_next_occurrence, completed_at=datetime(2026, 1, 2, 8, 0, tzinfo=timezone.utc))
        assert t is not None and (t.streak_current, t.streak_best) == (2, 2)
        t = db.complete_task(t.id, next_due_fn=compute_next_occurrence, completed_at=datetime(2026, 1, 10, 8, 0, tzinfo=timezone.utc))
        assert t is not None and (t.streak_current, t.streak_best) == (1, 2)
    finally:
        db.close()


def test_list_id_null_maps_to_default_inbox_and_filtered_reorder(tmp_path: Path) -> None:
    """BUG-05 & BUG-06: list_id=None maps to Inbox; filtered reorder preserves slots."""
    db = Database(tmp_path / "inbox_reorder.db")
    try:
        a = db.create_task(title="A")
        b = db.create_task(title="B")
        c = db.create_task(title="C")
        updated = db.update_task(a.id, list_id=None)
        assert updated is not None and updated.list_id == "inbox"
        inbox_ids = [t.id for t in db.list_tasks(view="inbox")]
        assert a.id in inbox_ids

        # Reorder only [C, A], leaving B untouched in middle slot.
        db.reorder_tasks([c.id, a.id])
        all_tasks = {t.id: t.position for t in db.list_tasks()}
        assert len(set(all_tasks.values())) == 3
        assert all_tasks[c.id] == 0
        assert all_tasks[b.id] == 1
        assert all_tasks[a.id] == 2
    finally:
        db.close()


def test_scheduler_clamps_huge_intervals_and_survives_failures(tmp_path: Path) -> None:
    """SEC-01 & BUG-08: clamped intervals, maintenance isolation, surviving loop."""
    db = Database(tmp_path / "sched.db")
    try:
        t = db.create_task(
            title="Huge intervals",
            due_at="2026-01-01T09:00:00+00:00",
            remind_offset_min=10**12,
            nag_interval_min=10**12,
            nag_enabled=True,
        )
        assert t.remind_offset_min == MAX_REMIND_OFFSET_MIN
        assert t.nag_interval_min == MAX_NAG_INTERVAL_MIN

        notified: list[str] = []

        class _Notifier:
            def notify_task(self, task: Task, **_kw: Any) -> None:
                notified.append(task.id)

        # Force backup failure -> reminder must still fire without raising.
        db.backup_database = lambda **_kw: (_ for _ in ()).throw(OSError("disk full"))  # type: ignore[method-assign]
        sched = Scheduler(
            db=db,
            config_getter=lambda: {},
            notifier=_Notifier(),
            clock=lambda: datetime(2026, 1, 1, 9, 5, tzinfo=timezone.utc),
        )
        res = sched.tick()
        assert res["notified"] == [t.id]
        assert res["maintenance_ran"] is False
        assert notified == [t.id]

        # Ensure Scheduler.run survives tick exceptions until stop_event is set.
        calls = {"n": 0}
        stop = asyncio.Event()

        def _flaky_tick() -> dict[str, Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient boom")
            stop.set()
            return {}

        sched.tick = _flaky_tick  # type: ignore[method-assign]

        async def _run() -> None:
            await sched.run(stop, interval_sec=0.1)

        asyncio.run(_run())
        assert calls["n"] == 2
    finally:
        db.close()


def test_db_and_side_files_created_with_0600_under_permissive_umask(tmp_path: Path) -> None:
    """SEC-02: DB, WAL, and SHM stay private (0600) even with umask 022."""
    old_umask = os.umask(0o022)
    db_path = tmp_path / "secure.db"
    try:
        db = Database(db_path)
        try:
            db.create_task(title="Secret")
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{db_path}{suffix}")
                if p.exists():
                    mode = stat.S_IMODE(p.stat().st_mode)
                    assert mode == 0o600, f"{p.name} has mode {oct(mode)}"
        finally:
            db.close()
    finally:
        os.umask(old_umask)


def test_sync_high_water_mark_and_extra_fields(tmp_path: Path) -> None:
    """BUG-09 & BUG-10: concurrent local write isn't skipped; extra task fields sync."""
    db = Database(tmp_path / "sync.db")
    try:
        concurrent_id: dict[str, str] = {}

        class _ConcurrentWriteProvider(SyncProvider):
            def __init__(self) -> None:
                self.did_write = False
                self.pushed_titles: list[str] = []

            @property
            def provider_id(self) -> str:
                return "concurrent"

            @property
            def display_name(self) -> str:
                return "Concurrent"

            @property
            def capabilities(self) -> dict[str, bool]:
                return {"tasks": True}

            def authenticate(self) -> bool:
                return True

            def pull(self, cursor: str | None = None) -> PullResult:
                return PullResult(next_cursor="1")

            def push(self, changes) -> PushResult:
                if not self.did_write:
                    self.did_write = True
                    # Simulate a local write committed after snapshot_seq was frozen.
                    created = db.create_task(title="Concurrent Local")
                    concurrent_id["id"] = created.id
                mappings = []
                for c in changes:
                    if c.entity_type == "task":
                        self.pushed_titles.append(str(c.payload.get("title")))
                    mappings.append((c.entity_type, c.entity_id, c.entity_id, "e1"))
                return PushResult(pushed=len(changes), mappings=mappings)

            def health_check(self) -> dict[str, Any]:
                return {"ok": True}

        db.create_task(title="Initial Local")
        prov = _ConcurrentWriteProvider()
        eng = SyncEngine(db, state_path=tmp_path / "sync_state.json")
        eng.register_provider(prov)
        eng.sync_provider("concurrent")
        assert "Initial Local" in prov.pushed_titles
        assert "Concurrent Local" not in prov.pushed_titles

        # Second sync must pick up the concurrent write instead of skipping it.
        eng.sync_provider("concurrent")
        assert "Concurrent Local" in prov.pushed_titles

        # Extra fields sync check via LocalJsonSyncProvider.
        db2 = Database(tmp_path / "sync2.db")
        try:
            remote = LocalJsonSyncProvider(tmp_path / "remote_fields.json")
            eng2 = SyncEngine(db2, conflict_strategy=ConflictStrategy.REMOTE_WINS)
            eng2.register_provider(remote)
            t = db2.create_task(
                title="Recurring sync",
                due_at="2026-06-01T09:00:00+00:00",
                rrule="RRULE:FREQ=DAILY",
                calendar_occurrences=1,
            )
            eng2.sync_provider("local_json")
            remote.put_remote_item(
                "task",
                t.id,
                {
                    **t.to_dict(),
                    "calendar_occurrences": 4,
                    "place_armed": False,
                    "position": 7,
                    "snoozed_until": "2026-06-01T10:00:00+00:00",
                    "updated_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                },
            )
            eng2.sync_provider("local_json")
            synced = db2.get_task(t.id)
            assert synced is not None
            assert synced.calendar_occurrences == 4
            assert synced.place_armed is False
            assert synced.position == 7
            assert synced.snoozed_until == "2026-06-01T10:00:00+00:00"
        finally:
            db2.close()
    finally:
        db.close()


def test_api_validates_dates_rrule_intervals_and_snooze(tmp_path: Path) -> None:
    """SEC-01, BUG-02, EDGE-06: API rejects malformed dates, RRULEs, and unbounded ints."""

    async def _run() -> None:
        daemon = PeekTabDoDaemon(
            db_path=tmp_path / "api.db",
            config_path=tmp_path / "config.json",
            token_path=tmp_path / "api.token",
            unix_socket=tmp_path / "daemon.sock",
            http_enabled=True,
            http_host="127.0.0.1",
            http_port=0,
            enable_dbus=False,
            enable_notifications=False,
            enable_places=False,
            enable_mint_calendar=False,
        )
        await daemon.start()
        try:
            sock = daemon.unix_socket_path
            assert sock is not None

            def _call(method: str, path: str, body: dict[str, Any] | None = None):
                return asyncio.to_thread(_unix_json, sock, method, path, body)

            st, _ = await _call("POST", "/v1/tasks", {"title": "Bad date", "due_at": "not-a-date"})
            assert st == 400
            st, _ = await _call(
                "POST",
                "/v1/tasks",
                {
                    "title": "Bad range",
                    "due_at": "2026-06-02T10:00:00+00:00",
                    "end_at": "2026-06-01T10:00:00+00:00",
                },
            )
            assert st == 400
            st, _ = await _call("POST", "/v1/tasks", {"title": "Bad rule", "rrule": "RRULE:FREQ=BOGUS"})
            assert st == 400
            st, _ = await _call("POST", "/v1/tasks", {"title": "Huge remind", "remind_offset_min": 10**12})
            assert st == 400
            st, _ = await _call("POST", "/v1/tasks", {"title": "Huge nag", "nag_interval_min": 10**12})
            assert st == 400

            st, created = await _call("POST", "/v1/tasks", {"title": "Good"})
            assert st == 201
            tid = created["id"]

            for bad_min in (10**12, MAX_SNOOZE_MINUTES + 1, 1.5, True, 0, -5):
                st, _ = await _call("POST", f"/v1/tasks/{tid}/snooze", {"minutes": bad_min})
                assert st == 400, f"Expected 400 for snooze minutes={bad_min!r}, got {st}"

            st, patched = await _call("PATCH", f"/v1/tasks/{tid}", {"list_id": None})
            assert st == 200 and patched["list_id"] == "inbox"
        finally:
            await daemon.stop()

    asyncio.run(_run())
