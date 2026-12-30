"""Comprehensive tests for PeekTabDo SQLite database, Trash modes, recurrence, and backups."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from peektabdo.db import DEFAULT_INBOX_ID, Database
from peektabdo.models import PomodoroSession


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "peektabdo.db")
    yield database
    database.close()


def _advance_daily(task, now_dt: datetime, skipped: bool):
    base = now_dt if task.recurrence_mode == "completion" or not task.due_at else datetime.fromisoformat(task.due_at)
    nxt = (base + timedelta(days=1)).replace(microsecond=0)
    return nxt.isoformat(), None


def test_default_inbox_and_list_crud(db: Database) -> None:
    lists = db.list_lists()
    assert len(lists) == 1
    assert lists[0].id == DEFAULT_INBOX_ID
    assert lists[0].is_default is True

    work = db.create_list("Work", color="#ff7800", icon="briefcase-symbolic")
    assert db.get_list(work.id) is not None
    assert db.find_list_by_name("work").id == work.id

    updated = db.update_list(work.id, name="Office", color="#e01b24")
    assert updated is not None
    assert updated.name == "Office"
    assert updated.color == "#e01b24"

    task = db.create_task(title="Write report", list_id=work.id)
    assert task.list_id == work.id

    # Deleting default Inbox is forbidden
    assert db.delete_list(DEFAULT_INBOX_ID) is False
    # Deleting custom list moves its tasks back to Inbox
    assert db.delete_list(work.id) is True
    assert db.get_task(task.id).list_id == DEFAULT_INBOX_ID


def test_task_title_description_storage_and_search(db: Database) -> None:
    t1 = db.create_task(
        title="Release notes",
        description="Mention keyboard shortcuts and dark theme support.",
        priority=3,
        pinned=True,
        tags=["release", "docs"],
        checklist=["Draft summary", "Proofread"],
    )
    t2 = db.create_task(
        title="Grocery run",
        description="Oat milk and espresso beans",
        priority=1,
        tags=["errands"],
    )

    fetched = db.get_task(t1.id)
    assert fetched is not None
    assert fetched.title == "Release notes"
    assert fetched.description == "Mention keyboard shortcuts and dark theme support."
    assert fetched.priority == 3
    assert fetched.pinned is True
    assert [t.name for t in fetched.tags] == ["docs", "release"]
    assert [c.text for c in fetched.checklist] == ["Draft summary", "Proofread"]

    # Search matches title, description, checklist, and tags
    assert [t.id for t in db.list_tasks(query="Release")] == [t1.id]
    assert [t.id for t in db.list_tasks(query="dark theme")] == [t1.id]
    assert [t.id for t in db.list_tasks(query="Proofread")] == [t1.id]
    assert [t.id for t in db.list_tasks(query="espresso")] == [t2.id]
    assert [t.id for t in db.list_tasks(query="docs")] == [t1.id]

    updated = db.update_task(t1.id, description="Updated multi-line\ndescription body.")
    assert updated is not None
    assert updated.description == "Updated multi-line\ndescription body."
    assert [t.id for t in db.list_tasks(query="multi-line")] == [t1.id]


def test_checklist_crud_and_reorder(db: Database) -> None:
    task = db.create_task(title="Pack suitcase")
    c1 = db.add_checklist_item(task.id, "Passport")
    c2 = db.add_checklist_item(task.id, "Charger")
    c3 = db.add_checklist_item(task.id, "Shoes")
    assert c1 and c2 and c3
    assert db.add_checklist_item("nonexistent", "Nope") is None

    toggled = db.update_checklist_item(c2.id, text="USB-C Charger", checked=True)
    assert toggled is not None
    assert toggled.text == "USB-C Charger"
    assert toggled.checked is True

    db.reorder_checklist(task.id, [c3.id, c1.id, c2.id])
    items = db.get_task(task.id).checklist
    assert [i.id for i in items] == [c3.id, c1.id, c2.id]
    assert [i.position for i in items] == [0, 1, 2]

    assert db.delete_checklist_item(c1.id) is True
    assert db.delete_checklist_item(c1.id) is False
    assert [i.id for i in db.get_task(task.id).checklist] == [c3.id, c2.id]


def test_attachments_and_tags_crud(db: Database) -> None:
    task = db.create_task(title="Research specs", tags=["alpha"])
    with pytest.raises(ValueError):
        db.add_attachment(task.id, "ftp", "ftp://example.com")

    a1 = db.add_attachment(task.id, "url", "https://example.com/spec", label="Spec")
    a2 = db.add_attachment(task.id, "file", "/tmp/notes.pdf")
    assert a1 and a2
    assert len(db.get_task(task.id).attachments) == 2

    assert db.delete_attachment(a1.id) is True
    assert db.delete_attachment(a1.id) is False
    assert [a.id for a in db.get_task(task.id).attachments] == [a2.id]

    tag = db.get_or_create_tag("#Beta")
    assert tag.name == "Beta"
    assert db.get_or_create_tag("beta").id == tag.id

    db.set_task_tags(task.id, ["beta", "gamma", "BETA"])
    assert [t.name for t in db.get_task(task.id).tags] == ["Beta", "gamma"]

    assert db.delete_tag(tag.id) is True
    assert [t.name for t in db.get_task(task.id).tags] == ["gamma"]


def test_templates_save_and_instantiate(db: Database) -> None:
    work = db.create_list("Work")
    source = db.create_task(
        title="Weekly Review",
        description="Check open tasks and plan the next sprint.",
        list_id=work.id,
        priority=2,
        rrule="FREQ=WEEKLY;BYDAY=FR",
        is_habit=True,
        nag_enabled=True,
        nag_interval_min=15,
        tags=["review", "planning"],
        checklist=["Clear inbox", "Review calendar", "Set top 3 priorities"],
    )

    tpl = db.save_task_as_template(source.id, name="Friday Review Template")
    assert tpl is not None
    assert tpl.name == "Friday Review Template"
    assert len(db.list_templates()) == 1

    copy = db.instantiate_template(tpl.id)
    assert copy is not None
    assert copy.id != source.id
    assert copy.title == source.title
    assert copy.description == source.description
    assert copy.list_id == work.id
    assert copy.priority == 2
    assert copy.rrule == "FREQ=WEEKLY;BYDAY=FR"
    assert copy.is_habit is True
    assert copy.nag_enabled is True
    assert copy.nag_interval_min == 15
    assert [t.name for t in copy.tags] == ["planning", "review"]
    assert [c.text for c in copy.checklist] == [
        "Clear inbox",
        "Review calendar",
        "Set top 3 priorities",
    ]
    assert all(not c.checked for c in copy.checklist)

    assert db.delete_template(tpl.id) is True
    assert db.instantiate_template(tpl.id) is None


def test_completed_to_trash_and_classic_completed_modes(db: Database) -> None:
    t_trash = db.create_task(title="Complete into Trash")
    done_trash = db.complete_task(t_trash.id, trash_completed_mode=True)
    assert done_trash is not None
    assert done_trash.status == "trashed"
    assert done_trash.trashed_reason == "completed"
    assert done_trash.completed_at is not None
    assert done_trash.trashed_at is not None

    t_classic = db.create_task(title="Complete classic")
    done_classic = db.complete_task(t_classic.id, trash_completed_mode=False)
    assert done_classic is not None
    assert done_classic.status == "completed"
    assert done_classic.trashed_reason is None
    assert done_classic.completed_at is not None
    assert done_classic.trashed_at is None

    t_deleted = db.create_task(title="Soft deleted")
    deleted = db.soft_delete_task(t_deleted.id)
    assert deleted is not None
    assert deleted.status == "trashed"
    assert deleted.trashed_reason == "deleted"
    assert deleted.trashed_at is not None

    # Default list excludes trashed tasks
    assert [t.id for t in db.list_tasks()] == [t_classic.id]
    assert [t.id for t in db.list_tasks(view="completed")] == [t_classic.id]

    # Trash view filters
    all_trashed = {t.id for t in db.list_tasks(view="trash", trash_filter="all")}
    assert all_trashed == {t_trash.id, t_deleted.id}
    assert [t.id for t in db.list_tasks(view="trash", trash_filter="completed")] == [t_trash.id]
    assert [t.id for t in db.list_tasks(view="trash", trash_filter="deleted")] == [t_deleted.id]

    # Restore clears trashed state and completed_at
    restored = db.restore_task(t_trash.id)
    assert restored is not None
    assert restored.status == "active"
    assert restored.trashed_reason is None
    assert restored.trashed_at is None
    assert restored.completed_at is None

    # Re-complete to trash and empty trash selectively
    db.complete_task(t_trash.id, trash_completed_mode=True)
    removed_completed = db.empty_trash(reason="completed")
    assert removed_completed == 1
    assert db.get_task(t_trash.id) is None
    assert db.get_task(t_deleted.id) is not None

    # Empty remaining trash
    assert db.empty_trash() == 1
    assert db.get_task(t_deleted.id) is None


def test_purge_expired_trash(db: Database) -> None:
    now = datetime(2026, 6, 30, 12, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(days=31)).isoformat()
    recent_ts = (now - timedelta(days=5)).isoformat()

    old_task = db.create_task(
        title="Expired trashed",
        status="trashed",
        trashed_reason="deleted",
        trashed_at=old_ts,
    )
    recent_task = db.create_task(
        title="Recent trashed",
        status="trashed",
        trashed_reason="completed",
        trashed_at=recent_ts,
    )
    active_task = db.create_task(title="Still active")

    # retention_days=0 disables auto-purge
    assert db.purge_expired_trash(0, now=now) == 0

    purged = db.purge_expired_trash(30, now=now)
    assert purged == 1
    assert db.get_task(old_task.id) is None
    assert db.get_task(recent_task.id) is not None
    assert db.get_task(active_task.id) is not None


def test_recurring_completion_resets_checklist_and_skip_preserves_streak(db: Database) -> None:
    base_dt = datetime(2026, 5, 1, 8, 0, tzinfo=timezone.utc)
    task = db.create_task(
        title="Morning Routine",
        description="Daily check-in",
        due_at=base_dt.isoformat(),
        rrule="FREQ=DAILY;INTERVAL=1",
        recurrence_mode="calendar",
        is_habit=True,
        checklist=["Stretch", "Hydrate"],
    )
    for item in task.checklist:
        db.update_checklist_item(item.id, checked=True)

    # Complete occurrence #1
    after_done = db.complete_task(
        task.id,
        trash_completed_mode=True,
        next_due_fn=_advance_daily,
        completed_at=base_dt,
    )
    assert after_done is not None
    assert after_done.status == "active"
    assert after_done.streak_current == 1
    assert after_done.streak_best == 1
    assert after_done.due_at == (base_dt + timedelta(days=1)).isoformat()
    assert all(not c.checked for c in after_done.checklist)

    # Check one item and skip occurrence #2
    db.update_checklist_item(after_done.checklist[0].id, checked=True)
    after_skip = db.skip_task(
        task.id,
        next_due_fn=_advance_daily,
        skipped_at=base_dt + timedelta(days=1),
    )
    assert after_skip is not None
    assert after_skip.status == "active"
    assert after_skip.streak_current == 1
    assert after_skip.streak_best == 1
    assert after_skip.due_at == (base_dt + timedelta(days=2)).isoformat()
    assert all(not c.checked for c in after_skip.checklist)

    logs = db.list_habit_logs(task.id)
    assert len(logs) == 2
    assert logs[0].skipped is False
    assert logs[1].skipped is True


def test_backup_database_rotation_and_change_log(db: Database, tmp_path: Path) -> None:
    initial_seq = db.latest_change_seq()
    t1 = db.create_task(title="Backup test task", description="Verify SQLite backup")
    db.update_task(t1.id, priority=2)
    changes = db.get_changes_since(initial_seq)
    assert len(changes) >= 2
    assert changes[0].operation == "create"
    assert changes[1].operation == "update"
    assert changes[1].payload["description"] == "Verify SQLite backup"

    backup_dir = tmp_path / "backups"
    created_paths = [db.backup_database(backup_dir=backup_dir, keep=3) for _ in range(5)]
    remaining = sorted(backup_dir.glob("peektabdo_*.db"))
    assert len(remaining) == 3
    assert remaining[-1] == created_paths[-1]

    # Verify latest backup is a readable SQLite DB containing the task
    restored_db = Database(remaining[-1])
    try:
        loaded = restored_db.get_task(t1.id)
        assert loaded is not None
        assert loaded.title == "Backup test task"
        assert loaded.description == "Verify SQLite backup"
        assert loaded.priority == 2
    finally:
        restored_db.close()

    # Pomodoro session persistence sanity check
    sess = PomodoroSession(task_id=t1.id, phase="work", duration_sec=1500, completed=True)
    db.record_pomodoro_session(sess)
    sessions = db.list_pomodoro_sessions(task_id=t1.id)
    assert len(sessions) == 1
    assert sessions[0].completed is True


def test_attachment_target_validation_rejects_bad_schemes(db: Database) -> None:
    task = db.create_task(title="Check links")
    with pytest.raises(ValueError):
        db.add_attachment(task.id, "url", "javascript:alert(1)")
    with pytest.raises(ValueError):
        db.add_attachment(task.id, "file", "relative/path.txt")
    with pytest.raises(ValueError):
        db.add_attachment(task.id, "file", "file://evil.example/etc/passwd")
    assert db.add_attachment(task.id, "file", "file:///tmp/safe.txt") is not None
    assert db.add_attachment(task.id, "url", "https://example.com") is not None


def test_all_day_overdue_and_like_escape(db: Database) -> None:
    ref = datetime(2026, 5, 10, 15, 0, tzinfo=timezone.utc)
    today_all_day = db.create_task(
        title="100% done_today",
        due_at="2026-05-10T00:00:00+00:00",
        all_day=True,
    )
    yesterday_all_day = db.create_task(
        title="Yesterday all day",
        due_at="2026-05-09T00:00:00+00:00",
        all_day=True,
    )
    overdue_ids = [t.id for t in db.list_tasks(view="overdue", now=ref)]
    assert today_all_day.id not in overdue_ids
    assert yesterday_all_day.id in overdue_ids

    # Wildcards % and _ in search query match literally
    assert [t.id for t in db.list_tasks(query="100%")] == [today_all_day.id]
    assert [t.id for t in db.list_tasks(query="done_today")] == [today_all_day.id]
    assert db.list_tasks(query="doneXtoday") == []


def test_exhausted_recurring_task_completes_instead_of_undead(db: Database) -> None:
    from peektabdo.recurrence import compute_next_occurrence

    task = db.create_task(
        title="One-shot recurring",
        due_at="2026-05-01T09:00:00+00:00",
        rrule="RRULE:FREQ=DAILY;COUNT=1",
    )
    done = db.complete_task(
        task.id,
        trash_completed_mode=True,
        next_due_fn=compute_next_occurrence,
        completed_at=datetime(2026, 5, 1, 9, 5, tzinfo=timezone.utc),
    )
    assert done is not None
    assert done.status == "trashed"
    assert done.trashed_reason == "completed"
    assert done.due_at is not None

    # Completing an already trashed task must not resurrect or increment streak
    again = db.complete_task(task.id, trash_completed_mode=True)
    assert again is not None
    assert again.status == "trashed"
    assert again.streak_current == done.streak_current


def test_due_at_change_resets_notification_and_hard_delete_scrubs_changelog(db: Database) -> None:
    task = db.create_task(
        title="Private note",
        description="Secret details",
        due_at="2026-05-01T09:00:00+00:00",
    )
    db.update_task(
        task.id,
        last_notified_at="2026-05-01T09:01:00+00:00",
        snoozed_until="2026-05-01T09:30:00+00:00",
    )
    rescheduled = db.update_task(task.id, due_at="2026-05-02T09:00:00+00:00")
    assert rescheduled is not None
    assert rescheduled.last_notified_at is None
    assert rescheduled.snoozed_until is None

    db.hard_delete_task(task.id)
    for entry in db.get_changes_since(0):
        if entry.entity_type == "task" and entry.entity_id == task.id:
            assert entry.payload == {"id": task.id}


def test_instantiate_template_missing_list_falls_back_to_inbox(db: Database) -> None:
    tpl = db.create_template("Orphan", {"title": "From orphan", "list_id": "nonexistent-list"})
    task = db.instantiate_template(tpl.id)
    assert task is not None
    assert task.list_id == DEFAULT_INBOX_ID


def test_reorder_tasks_overrides_priority_and_due_date(db: Database) -> None:
    t_high = db.create_task(
        title="High priority",
        priority=3,
        due_at="2026-05-01T09:00:00+00:00",
    )
    t_low = db.create_task(
        title="Low priority",
        priority=0,
        due_at="2026-05-10T09:00:00+00:00",
    )
    t_med = db.create_task(
        title="Medium priority",
        priority=2,
        due_at="2026-05-05T09:00:00+00:00",
    )

    db.reorder_tasks([t_low.id, t_med.id, t_high.id])
    assert [t.id for t in db.list_tasks()] == [t_low.id, t_med.id, t_high.id]

    db.reorder_tasks([t_med.id, t_high.id, t_low.id])
    assert [t.id for t in db.list_tasks()] == [t_med.id, t_high.id, t_low.id]
