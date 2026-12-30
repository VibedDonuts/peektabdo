"""Round-trip tests for JSON, Markdown, and iCalendar (.ics VTODO) formats."""

from __future__ import annotations

import json
from pathlib import Path

from icalendar import Calendar

from peektabdo.db import Database
from peektabdo.io_formats import (
    export_ics,
    export_json,
    export_markdown,
    import_ics,
    import_json,
)


def test_json_export_import_roundtrip_and_idempotency(tmp_path: Path) -> None:
    src = Database(tmp_path / "src.db")
    dst = Database(tmp_path / "dst.db")
    try:
        work = src.create_list("Work", color="#ff7800", icon="briefcase-symbolic")
        office = src.create_place("Office", wifi_ssids=["CorpWiFi"], latitude=48.1, longitude=11.5, radius_m=200)
        task = src.create_task(
            title="Ship v1.0",
            description="Final QA checklist\nCheck docs and translations.",
            list_id=work.id,
            place_id=office.id,
            priority=3,
            pinned=True,
            due_at="2026-12-31T17:00:00+00:00",
            end_at="2026-12-31T18:00:00+00:00",
            rrule="FREQ=MONTHLY;BYMONTHDAY=1",
            is_habit=True,
            tags=["release", "qa"],
            checklist=[{"text": "Run pytest", "checked": True}, {"text": "Tag release", "checked": False}],
            attachments=[{"kind": "url", "label": "Repo", "target": "https://github.com/VibedDonuts/peektabdo"}],
        )
        trashed = src.create_task(title="Old task", description="Completed earlier")
        src.complete_task(trashed.id, trash_completed_mode=True)
        src.save_task_as_template(task.id, name="Release Template")

        # Insert a habit log for the task
        src.complete_task(task.id)

        raw = export_json(src)
        parsed = json.loads(raw)
        assert parsed["format"] == "peektabdo-export"
        assert len(parsed["tasks"]) == 2
        assert len(parsed["habit_logs"]) == 1

        counts1 = import_json(dst, raw)
        assert counts1["tasks"] == 2
        assert counts1["lists"] == 2  # Inbox + Work
        assert counts1["places"] == 1
        assert counts1["templates"] == 1
        assert counts1["habit_logs"] == 1

        # Re-importing the exact same export is idempotent
        counts2 = import_json(dst, raw)
        assert counts2["tasks"] == 2
        assert counts2["habit_logs"] == 0
        assert len(dst.list_tasks(include_trashed=True)) == 2
        assert len(dst.list_lists()) == 2
        assert len(dst.list_places()) == 1
        assert len(dst.list_templates()) == 1

        imported = dst.get_task(task.id)
        assert imported is not None
        assert imported.title == "Ship v1.0"
        assert imported.description == "Final QA checklist\nCheck docs and translations."
        assert imported.priority == 3
        assert imported.pinned is True
        assert imported.rrule == "FREQ=MONTHLY;BYMONTHDAY=1"
        assert [t.name for t in imported.tags] == ["qa", "release"]
        assert [(c.text, c.checked) for c in imported.checklist] == [
            ("Run pytest", False),  # reset when habit log completion ran
            ("Tag release", False),
        ]
        assert len(imported.attachments) == 1
        assert imported.attachments[0].target == "https://github.com/VibedDonuts/peektabdo"

        imported_trashed = dst.get_task(trashed.id)
        assert imported_trashed is not None
        assert imported_trashed.status == "trashed"
        assert imported_trashed.trashed_reason == "completed"
    finally:
        src.close()
        dst.close()


def test_markdown_export_structure(tmp_path: Path) -> None:
    db = Database(tmp_path / "md.db")
    try:
        personal = db.create_list("Personal")
        t1 = db.create_task(
            title="Buy coffee beans",
            description="Single origin light roast.\nWhole bean.",
            list_id=personal.id,
            priority=3,
            due_at="2026-12-28T00:00:00+00:00",
            all_day=True,
            tags=["errands", "coffee"],
            checklist=[{"text": "Check grinder", "checked": True}, {"text": "Buy filters", "checked": False}],
        )
        t2 = db.create_task(title="Archived note", list_id=personal.id)
        db.complete_task(t2.id, trash_completed_mode=True)

        md_active = export_markdown(db, include_trashed=False)
        assert "# PeekTabDo" in md_active
        assert "## Personal" in md_active
        assert "- [ ] !!! Buy coffee beans" in md_active
        assert "due: 2026-12-28" in md_active
        assert "#coffee #errands" in md_active
        assert "  > Single origin light roast." in md_active
        assert "  > Whole bean." in md_active
        assert "  - [x] Check grinder" in md_active
        assert "  - [ ] Buy filters" in md_active
        assert "Archived note" not in md_active

        md_with_trash = export_markdown(db, include_trashed=True)
        assert "## Trash" in md_with_trash
        assert "- [x] Archived note" in md_with_trash
        assert "(trashed: completed)" in md_with_trash
        assert t1.id not in md_with_trash
    finally:
        db.close()


def test_ics_export_import_roundtrip(tmp_path: Path) -> None:
    src = Database(tmp_path / "ics_src.db")
    dst = Database(tmp_path / "ics_dst.db")
    try:
        projects = src.create_list("Projects")
        t_high = src.create_task(
            title="Pay rent",
            description="Transfer via SEPA before noon.",
            list_id=projects.id,
            priority=3,
            due_at="2027-01-01T09:00:00+00:00",
            end_at="2027-01-01T09:30:00+00:00",
            rrule="FREQ=MONTHLY;INTERVAL=1",
            tags=["finance", "home"],
            checklist=[{"text": "Verify balance", "checked": True}, {"text": "Send transfer", "checked": False}],
        )
        t_med = src.create_task(
            title="Team sync",
            priority=2,
            due_at="2027-01-05T00:00:00+00:00",
            all_day=True,
        )
        t_done = src.create_task(title="Renew domain", priority=1)
        src.complete_task(t_done.id, trash_completed_mode=False)

        raw_ics = export_ics(src, include_trashed=False)
        cal = Calendar.from_ical(raw_ics)
        vtodos = list(cal.walk("VTODO"))
        assert len(vtodos) == 3

        by_uid = {str(v.get("UID")): v for v in vtodos}
        assert int(by_uid[t_high.id].get("PRIORITY")) == 1  # High (3) -> 1
        assert int(by_uid[t_med.id].get("PRIORITY")) == 5   # Medium (2) -> 5
        assert int(by_uid[t_done.id].get("PRIORITY")) == 9  # Low (1) -> 9
        assert str(by_uid[t_done.id].get("STATUS")) == "COMPLETED"
        assert str(by_uid[t_high.id].get("STATUS")) == "NEEDS-ACTION"

        counts = import_ics(dst, raw_ics)
        assert counts["tasks"] == 3
        assert counts["created"] == 3
        assert counts["updated"] == 0

        r_high = dst.get_task(t_high.id)
        assert r_high is not None
        assert r_high.title == "Pay rent"
        assert r_high.description == "Transfer via SEPA before noon."
        assert r_high.priority == 3
        assert r_high.due_at == "2027-01-01T09:00:00+00:00"
        assert r_high.end_at == "2027-01-01T09:30:00+00:00"
        assert r_high.rrule == "RRULE:FREQ=MONTHLY;INTERVAL=1"
        assert [t.name for t in r_high.tags] == ["finance", "home"]
        assert [(c.text, c.checked) for c in r_high.checklist] == [
            ("Verify balance", True),
            ("Send transfer", False),
        ]
        assert dst.get_list(r_high.list_id).name == "Projects"

        r_med = dst.get_task(t_med.id)
        assert r_med is not None
        assert r_med.priority == 2
        assert r_med.all_day is True

        r_done = dst.get_task(t_done.id)
        assert r_done is not None
        assert r_done.priority == 1
        assert r_done.status == "completed"

        # Re-import updates cleanly without creating duplicates
        counts2 = import_ics(dst, raw_ics)
        assert counts2["updated"] == 3
        assert counts2["created"] == 0
        assert len(dst.list_tasks(include_trashed=True)) == 3
    finally:
        src.close()
        dst.close()


def test_import_ics_value_date_uses_local_tz_and_prefixes_rrule(tmp_path: Path) -> None:
    from datetime import datetime
    from dateutil.tz import tzlocal

    db = Database(tmp_path / "ics_tz.db")
    try:
        ics = "\r\n".join(
            [
                "BEGIN:VCALENDAR",
                "VERSION:2.0",
                "PRODID:-//Test//Test//EN",
                "BEGIN:VTODO",
                "UID:date-only-1",
                "SUMMARY:All day task",
                "DUE;VALUE=DATE:20270315",
                "RRULE:FREQ=WEEKLY;BYDAY=MO",
                "END:VTODO",
                "END:VCALENDAR",
                "",
            ]
        )
        counts = import_ics(db, ics)
        assert counts["created"] == 1
        task = db.get_task("date-only-1")
        assert task is not None
        assert task.all_day is True
        assert task.rrule == "RRULE:FREQ=WEEKLY;BYDAY=MO"
        dt = datetime.fromisoformat(task.due_at)
        assert dt.date().isoformat() == "2027-03-15"
        assert dt.tzinfo is not None
        assert dt.utcoffset() == datetime(2027, 3, 15, tzinfo=tzlocal()).utcoffset()
    finally:
        db.close()


def test_import_json_skips_tag_dict_missing_name(tmp_path: Path) -> None:
    db = Database(tmp_path / "json_tags.db")
    try:
        payload = json.dumps(
            {
                "format": "peektabdo-export",
                "version": 1,
                "tasks": [
                    {
                        "id": "t-tag-1",
                        "title": "Tagged task",
                        "tags": [{"color": "#111111"}, {"name": "valid"}, "plain"],
                    }
                ],
            }
        )
        counts = import_json(db, payload)
        assert counts["tasks"] == 1
        task = db.get_task("t-tag-1")
        assert task is not None
        assert sorted(t.name for t in task.tags) == ["plain", "valid"]
    finally:
        db.close()
