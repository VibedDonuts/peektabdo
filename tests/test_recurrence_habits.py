"""Tests for recurrence expansion, DST wall-clock preservation, descriptions, and habit streaks."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from peektabdo.models import HabitLog, Task
from peektabdo.recurrence import (
    calculate_streaks,
    compute_next_occurrence,
    describe_rrule,
)


class TestCalendarRecurrence:
    def test_no_rrule_returns_none(self):
        task = Task(title="One-off", due_at="2026-01-15T09:00:00+00:00")
        assert compute_next_occurrence(task) == (None, None)

    def test_daily_advances_strictly_after_due_at(self):
        task = Task(
            title="Vitamins",
            due_at="2026-01-15T09:00:00+00:00",
            end_at="2026-01-15T09:30:00+00:00",
            rrule="RRULE:FREQ=DAILY",
            recurrence_mode="calendar",
        )
        next_due, next_end = compute_next_occurrence(
            task,
            completed_at=datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc),
            skipped=False,
        )
        assert next_due == "2026-01-16T09:00:00+00:00"
        assert next_end == "2026-01-16T09:30:00+00:00"

    def test_skip_advances_calendar_occurrence(self):
        task = Task(
            title="Standup",
            due_at="2026-01-16T09:00:00+00:00",  # Friday
            rrule="RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
            recurrence_mode="calendar",
        )
        next_due, next_end = compute_next_occurrence(
            task,
            completed_at=datetime(2026, 1, 16, 9, 5, tzinfo=timezone.utc),
            skipped=True,
        )
        assert next_due == "2026-01-19T09:00:00+00:00"  # Monday
        assert next_end is None

    def test_monthly_last_friday(self):
        task = Task(
            title="Monthly report",
            due_at="2026-01-30T17:00:00+00:00",  # Last Friday of Jan 2026
            rrule="RRULE:FREQ=MONTHLY;BYDAY=-1FR",
            recurrence_mode="calendar",
        )
        next_due, _ = compute_next_occurrence(task)
        assert next_due == "2026-02-27T17:00:00+00:00"  # Last Friday of Feb 2026

    def test_monthly_15th(self):
        task = Task(
            title="Payroll",
            due_at="2026-01-15T00:00:00+00:00",
            all_day=True,
            rrule="RRULE:FREQ=MONTHLY;BYMONTHDAY=15",
            recurrence_mode="calendar",
        )
        next_due, _ = compute_next_occurrence(task)
        assert next_due == "2026-02-15T00:00:00+00:00"

    def test_missing_due_at_anchors_on_completed_at(self):
        task = Task(title="Stretch", rrule="RRULE:FREQ=DAILY", recurrence_mode="calendar")
        comp = datetime(2026, 5, 1, 8, 30, tzinfo=timezone.utc)
        next_due, next_end = compute_next_occurrence(task, completed_at=comp)
        assert next_due == "2026-05-02T08:30:00+00:00"
        assert next_end is None

    def test_count_exhausted_returns_none(self):
        task = Task(
            title="Finite",
            due_at="2026-01-15T09:00:00+00:00",
            rrule="RRULE:FREQ=DAILY;COUNT=1",
            recurrence_mode="calendar",
        )
        assert compute_next_occurrence(task) == (None, None)

    def test_dst_spring_forward_preserves_wall_clock_time(self):
        # Europe/Rome switches from CET (+01:00) to CEST (+02:00) on 2026-03-29 at 02:00
        rome = ZoneInfo("Europe/Rome")
        due = datetime(2026, 3, 28, 9, 0, tzinfo=rome)
        end = datetime(2026, 3, 28, 10, 30, tzinfo=rome)
        task = Task(
            title="Morning walk",
            due_at=due.isoformat(),
            end_at=end.isoformat(),
            rrule="RRULE:FREQ=DAILY",
            recurrence_mode="calendar",
        )
        # Works both via explicit tz= and via DST-aware completed_at tzinfo
        next_due_iso, next_end_iso = compute_next_occurrence(task, tz=rome)
        assert next_due_iso == "2026-03-29T09:00:00+02:00"
        assert next_end_iso == "2026-03-29T10:30:00+02:00"

        next_due_iso2, next_end_iso2 = compute_next_occurrence(
            task, completed_at=datetime(2026, 3, 28, 10, 0, tzinfo=rome)
        )
        assert next_due_iso2 == "2026-03-29T09:00:00+02:00"
        assert next_end_iso2 == "2026-03-29T10:30:00+02:00"

    def test_dst_fall_back_preserves_wall_clock_time(self):
        # America/New_York switches from EDT (-04:00) to EST (-05:00) on 2026-11-01 at 02:00
        ny = ZoneInfo("America/New_York")
        due = datetime(2026, 10, 31, 9, 0, tzinfo=ny)
        end = datetime(2026, 10, 31, 10, 0, tzinfo=ny)
        task = Task(
            title="Coffee",
            due_at=due.isoformat(),
            end_at=end.isoformat(),
            rrule="RRULE:FREQ=DAILY",
            recurrence_mode="calendar",
        )
        next_due_iso, next_end_iso = compute_next_occurrence(task, tz=ny)
        assert next_due_iso == "2026-11-01T09:00:00-05:00"
        assert next_end_iso == "2026-11-01T10:00:00-05:00"

        next_due_iso2, next_end_iso2 = compute_next_occurrence(
            task, completed_at=datetime(2026, 10, 31, 9, 30, tzinfo=ny)
        )
        assert next_due_iso2 == "2026-11-01T09:00:00-05:00"
        assert next_end_iso2 == "2026-11-01T10:00:00-05:00"

    def test_dst_local_tz_recovery_without_explicit_tz(self):
        # Matches host tzlocal() on 2026-03-28 (CET/Europe); uses a DST-aware tzlocal recovery test
        from dateutil.tz import tzlocal

        local = tzlocal()
        due = datetime(2026, 3, 28, 9, 0, tzinfo=local)
        next_day_expected = datetime(2026, 3, 29, 9, 0, tzinfo=local).isoformat()
        task = Task(
            title="Local standup",
            due_at=due.isoformat(),
            rrule="RRULE:FREQ=DAILY",
            recurrence_mode="calendar",
        )
        next_due_iso, _ = compute_next_occurrence(task)
        assert next_due_iso == next_day_expected


class TestCompletionRecurrence:
    def test_every_3_days_after_completion(self):
        task = Task(
            title="Water plants",
            due_at="2026-01-10T09:00:00+00:00",
            end_at="2026-01-10T09:15:00+00:00",
            rrule="RRULE:FREQ=DAILY;INTERVAL=3",
            recurrence_mode="completion",
        )
        completed = datetime(2026, 1, 14, 15, 0, tzinfo=timezone.utc)
        next_due, next_end = compute_next_occurrence(task, completed_at=completed)
        assert next_due == "2026-01-17T15:00:00+00:00"
        assert next_end == "2026-01-17T15:15:00+00:00"

    def test_all_day_completion_preserves_midnight(self):
        task = Task(
            title="Change sheets",
            due_at="2026-01-01T00:00:00+00:00",
            all_day=True,
            rrule="RRULE:FREQ=WEEKLY;INTERVAL=2",
            recurrence_mode="completion",
        )
        completed = datetime(2026, 1, 5, 20, 45, tzinfo=timezone.utc)
        next_due, _ = compute_next_occurrence(task, completed_at=completed)
        assert next_due == "2026-01-19T00:00:00+00:00"

    def test_monthly_and_yearly_completion_use_relativedelta(self):
        t_month = Task(
            title="Filter",
            due_at="2026-01-31T10:00:00+00:00",
            rrule="RRULE:FREQ=MONTHLY",
            recurrence_mode="completion",
        )
        next_m, _ = compute_next_occurrence(
            t_month, completed_at=datetime(2026, 1, 31, 10, 0, tzinfo=timezone.utc)
        )
        assert next_m == "2026-02-28T10:00:00+00:00"

        t_year = Task(
            title="Checkup",
            due_at="2024-02-29T10:00:00+00:00",
            rrule="RRULE:FREQ=YEARLY",
            recurrence_mode="completion",
        )
        next_y, _ = compute_next_occurrence(
            t_year, completed_at=datetime(2024, 2, 29, 10, 0, tzinfo=timezone.utc)
        )
        assert next_y == "2025-02-28T10:00:00+00:00"


class TestStreaks:
    def test_empty_logs(self):
        assert calculate_streaks([]) == (0, 0)

    def test_consecutive_completions(self):
        logs = [
            HabitLog(task_id="t1", occurred_at="2026-01-01T08:00:00+00:00", skipped=False),
            HabitLog(task_id="t1", occurred_at="2026-01-02T08:00:00+00:00", skipped=False),
            HabitLog(task_id="t1", occurred_at="2026-01-03T08:00:00+00:00", skipped=False),
        ]
        assert calculate_streaks(logs) == (3, 3)

    def test_skips_neither_increment_nor_break_streak(self):
        logs = [
            HabitLog(task_id="t1", occurred_at="2026-01-01T08:00:00+00:00", skipped=False),
            HabitLog(task_id="t1", occurred_at="2026-01-02T08:00:00+00:00", skipped=True),
            HabitLog(task_id="t1", occurred_at="2026-01-03T08:00:00+00:00", skipped=False),
            HabitLog(task_id="t1", occurred_at="2026-01-04T08:00:00+00:00", skipped=True),
            HabitLog(task_id="t1", occurred_at="2026-01-05T08:00:00+00:00", skipped=False),
        ]
        assert calculate_streaks(logs) == (3, 3)

    def test_only_skips_returns_zero(self):
        logs = [
            HabitLog(task_id="t1", occurred_at="2026-01-01T08:00:00+00:00", skipped=True),
            HabitLog(task_id="t1", occurred_at="2026-01-02T08:00:00+00:00", skipped=True),
        ]
        assert calculate_streaks(logs) == (0, 0)


class TestDescribeRRule:
    @pytest.mark.parametrize(
        ("rrule", "mode", "expected"),
        [
            (None, "calendar", ""),
            ("RRULE:FREQ=DAILY", "calendar", "Every day"),
            ("RRULE:FREQ=DAILY;INTERVAL=3", "calendar", "Every 3 days"),
            ("RRULE:FREQ=DAILY;INTERVAL=3", "completion", "Every 3 days after completion"),
            ("RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "calendar", "Every weekday"),
            ("RRULE:FREQ=WEEKLY;BYDAY=SA,SU", "calendar", "Every weekend"),
            ("RRULE:FREQ=WEEKLY", "calendar", "Every week"),
            ("RRULE:FREQ=WEEKLY;INTERVAL=2", "calendar", "Every 2 weeks"),
            ("RRULE:FREQ=WEEKLY;BYDAY=MO", "calendar", "Every Monday"),
            ("RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR", "calendar", "Every Mon, Wed, Fri"),
            ("RRULE:FREQ=MONTHLY", "calendar", "Every month"),
            ("RRULE:FREQ=MONTHLY;BYMONTHDAY=15", "calendar", "Every 15th"),
            ("RRULE:FREQ=MONTHLY;BYDAY=-1FR", "calendar", "Every last Friday"),
            ("RRULE:FREQ=YEARLY", "calendar", "Every year"),
            ("RRULE:FREQ=YEARLY;INTERVAL=2", "completion", "Every 2 years after completion"),
        ],
    )
    def test_describe_rrule(self, rrule, mode, expected):
        assert describe_rrule(rrule, mode=mode) == expected
