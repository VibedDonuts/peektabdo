"""Tests for PeekTabDo natural-language task parser."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from peektabdo.nlp import LocaleKeywords, get_locale, parse_task_input, register_locale

# Fixed reference: Wednesday, January 14, 2026 at 09:00 UTC
NOW_UTC = datetime(2026, 1, 14, 9, 0, 0, tzinfo=timezone.utc)
NOW_ROME = datetime(2026, 1, 14, 9, 0, 0, tzinfo=ZoneInfo("Europe/Rome"))


def _verify_token_spans(raw: str, parsed) -> None:
    """Assert every token span is valid, non-overlapping, sorted, and in bounds."""
    prev_end = 0
    for tok in parsed.tokens:
        assert 0 <= tok.start < tok.end <= len(raw)
        assert tok.start >= prev_end
        assert raw[tok.start : tok.end]
        assert tok.label
        prev_end = tok.end


class TestDates:
    def test_today_all_day(self):
        res = parse_task_input("Buy milk today", now=NOW_UTC)
        assert res.title == "Buy milk"
        assert res.all_day is True
        assert res.due_at == "2026-01-14T00:00:00+00:00"
        assert res.end_at is None
        _verify_token_spans("Buy milk today", res)
        assert any(t.kind == "date" and "today" == "Buy milk today"[t.start : t.end] for t in res.tokens)

    def test_tomorrow_all_day(self):
        res = parse_task_input("Dentist tomorrow", now=NOW_ROME)
        assert res.title == "Dentist"
        assert res.all_day is True
        assert res.due_at == "2026-01-15T00:00:00+01:00"
        _verify_token_spans("Dentist tomorrow", res)

    def test_weekdays_upcoming(self):
        # Wednesday Jan 14 -> Friday Jan 16
        res = parse_task_input("Ship build friday", now=NOW_UTC)
        assert res.title == "Ship build"
        assert res.all_day is True
        assert res.due_at == "2026-01-16T00:00:00+00:00"

        # Wednesday Jan 14 -> next monday = Jan 19
        res2 = parse_task_input("Retro next monday", now=NOW_UTC)
        assert res2.title == "Retro"
        assert res2.due_at == "2026-01-19T00:00:00+00:00"

        # Wednesday Jan 14 -> wednesday = next Wednesday Jan 21
        res3 = parse_task_input("Sync wednesday", now=NOW_UTC)
        assert res3.due_at == "2026-01-21T00:00:00+00:00"

        # Wednesday Jan 14 -> next wednesday = Jan 21
        res4 = parse_task_input("Sync next wednesday", now=NOW_UTC)
        assert res4.due_at == "2026-01-21T00:00:00+00:00"

    @pytest.mark.parametrize(
        ("text", "expected_due", "expected_all_day", "expected_kind"),
        [
            ("Check oven in 20 minutes", "2026-01-14T09:20:00+00:00", False, "time"),
            ("Stretch in 15 min", "2026-01-14T09:15:00+00:00", False, "time"),
            ("Call back in 2 hours", "2026-01-14T11:00:00+00:00", False, "time"),
            ("Ping Alex in 3 hr", "2026-01-14T12:00:00+00:00", False, "time"),
            ("Renew pass in 5 days", "2026-01-19T00:00:00+00:00", True, "date"),
            ("Follow up in 2 weeks", "2026-01-28T00:00:00+00:00", True, "date"),
        ],
    )
    def test_relative_expressions(self, text, expected_due, expected_all_day, expected_kind):
        res = parse_task_input(text, now=NOW_UTC)
        assert res.due_at == expected_due
        assert res.all_day is expected_all_day
        assert any(t.kind == expected_kind for t in res.tokens)
        _verify_token_spans(text, res)

    def test_explicit_date_formats(self):
        # Month abbrev
        r1 = parse_task_input("Tax prep Jan 15", now=NOW_UTC)
        assert r1.title == "Tax prep"
        assert r1.due_at == "2026-01-15T00:00:00+00:00"
        assert r1.all_day is True

        # Full month name
        r2 = parse_task_input("Flight January 20", now=NOW_UTC)
        assert r2.title == "Flight"
        assert r2.due_at == "2026-01-20T00:00:00+00:00"

        # Past month/day rolls to next year
        r3 = parse_task_input("Birthday Jan 5", now=NOW_UTC)
        assert r3.due_at == "2027-01-05T00:00:00+00:00"

        # ISO date
        r4 = parse_task_input("Release 2026-03-02", now=NOW_UTC)
        assert r4.title == "Release"
        assert r4.due_at == "2026-03-02T00:00:00+00:00"

        # Invalid ISO date is ignored
        r5 = parse_task_input("Bug ref 2026-13-45", now=NOW_UTC)
        assert r5.due_at is None
        assert r5.title == "Bug ref 2026-13-45"

        # Numeric MM/DD
        r6 = parse_task_input("Invoice 01/15", now=NOW_UTC)
        assert r6.title == "Invoice"
        assert r6.due_at == "2026-01-15T00:00:00+00:00"

        # Past MM/DD rolls to next year
        r7 = parse_task_input("Renewal 01/10", now=NOW_UTC)
        assert r7.due_at == "2027-01-10T00:00:00+00:00"


class TestTimesAndRanges:
    def test_single_times(self):
        r1 = parse_task_input("Call Mom today at 14:30", now=NOW_UTC)
        assert r1.title == "Call Mom"
        assert r1.all_day is False
        assert r1.due_at == "2026-01-14T14:30:00+00:00"
        assert r1.end_at is None

        r2 = parse_task_input("Tea at 2pm", now=NOW_UTC)
        assert r2.title == "Tea"
        assert r2.due_at == "2026-01-14T14:00:00+00:00"

        r3 = parse_task_input("Standup tomorrow at 9:30am", now=NOW_UTC)
        assert r3.title == "Standup"
        assert r3.due_at == "2026-01-15T09:30:00+00:00"

    def test_past_time_without_date_rolls_to_tomorrow(self):
        late_now = datetime(2026, 1, 14, 18, 0, 0, tzinfo=timezone.utc)
        res = parse_task_input("Call Sam at 14:30", now=late_now)
        assert res.due_at == "2026-01-15T14:30:00+00:00"
        assert res.all_day is False

    def test_time_ranges(self):
        r1 = parse_task_input("Workshop tomorrow 14:00-15:30", now=NOW_UTC)
        assert r1.title == "Workshop"
        assert r1.all_day is False
        assert r1.due_at == "2026-01-15T14:00:00+00:00"
        assert r1.end_at == "2026-01-15T15:30:00+00:00"

        r2 = parse_task_input("Pairing 2pm-3:30pm", now=NOW_UTC)
        assert r2.title == "Pairing"
        assert r2.due_at == "2026-01-14T14:00:00+00:00"
        assert r2.end_at == "2026-01-14T15:30:00+00:00"

        r3 = parse_task_input("Brunch 11-1pm", now=NOW_UTC)
        assert r3.due_at == "2026-01-14T11:00:00+00:00"
        assert r3.end_at == "2026-01-14T13:00:00+00:00"

        # Overnight range wraps end_at to next day
        r4 = parse_task_input("Maintenance 23:00-01:00", now=NOW_UTC)
        assert r4.due_at == "2026-01-14T23:00:00+00:00"
        assert r4.end_at == "2026-01-15T01:00:00+00:00"

    def test_non_time_ranges_not_false_matched(self):
        r1 = parse_task_input("Buy 2-3 apples", now=NOW_UTC)
        assert r1.due_at is None
        assert r1.end_at is None
        assert r1.title == "Buy 2-3 apples"

        r2 = parse_task_input("Move 1 to 2 boxes", now=NOW_UTC)
        assert r2.due_at is None
        assert r2.title == "Move 1 to 2 boxes"


class TestRecurrences:
    @pytest.mark.parametrize(
        ("text", "expected_rrule", "expected_mode", "expected_title"),
        [
            ("Vitamins every day", "RRULE:FREQ=DAILY", "calendar", "Vitamins"),
            ("Journal daily", "RRULE:FREQ=DAILY", "calendar", "Journal"),
            ("Standup every weekday", "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "calendar", "Standup"),
            ("Inbox zero weekdays", "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "calendar", "Inbox zero"),
            ("Laundry every week", "RRULE:FREQ=WEEKLY", "calendar", "Laundry"),
            ("Backup weekly", "RRULE:FREQ=WEEKLY", "calendar", "Backup"),
            ("Pay rent every month", "RRULE:FREQ=MONTHLY", "calendar", "Pay rent"),
            ("Budget monthly", "RRULE:FREQ=MONTHLY", "calendar", "Budget"),
            ("Checkup every year", "RRULE:FREQ=YEARLY", "calendar", "Checkup"),
            ("Domain yearly", "RRULE:FREQ=YEARLY", "calendar", "Domain"),
            ("Trash every monday", "RRULE:FREQ=WEEKLY;BYDAY=MO", "calendar", "Trash"),
            ("Gym every monday, wednesday, friday", "RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR", "calendar", "Gym"),
            ("Sync every tue and thu", "RRULE:FREQ=WEEKLY;BYDAY=TU,TH", "calendar", "Sync"),
            ("Water plants every 3 days", "RRULE:FREQ=DAILY;INTERVAL=3", "calendar", "Water plants"),
            ("Sprint every 2 weeks", "RRULE:FREQ=WEEKLY;INTERVAL=2", "calendar", "Sprint"),
            ("Filter every 6 months", "RRULE:FREQ=MONTHLY;INTERVAL=6", "calendar", "Filter"),
            ("Payroll every 15th", "RRULE:FREQ=MONTHLY;BYMONTHDAY=15", "calendar", "Payroll"),
            ("Report every last friday", "RRULE:FREQ=MONTHLY;BYDAY=-1FR", "calendar", "Report"),
            (
                "Water plants every 3 days after completion",
                "RRULE:FREQ=DAILY;INTERVAL=3",
                "completion",
                "Water plants",
            ),
            (
                "Descale kettle every 2 months after completion",
                "RRULE:FREQ=MONTHLY;INTERVAL=2",
                "completion",
                "Descale kettle",
            ),
        ],
    )
    def test_recurrence_patterns(self, text, expected_rrule, expected_mode, expected_title):
        res = parse_task_input(text, now=NOW_UTC)
        assert res.rrule == expected_rrule
        assert res.recurrence_mode == expected_mode
        assert res.title == expected_title
        assert any(t.kind == "recurrence" for t in res.tokens)
        _verify_token_spans(text, res)

    def test_recurrence_with_time_picks_next_matching_date(self):
        # NOW_UTC is Wednesday Jan 14, 2026 09:00 -> next Monday is Jan 19
        res = parse_task_input("Trash every monday at 08:00", now=NOW_UTC)
        assert res.rrule == "RRULE:FREQ=WEEKLY;BYDAY=MO"
        assert res.due_at == "2026-01-19T08:00:00+00:00"
        assert res.all_day is False


class TestMetadataAndCombined:
    def test_tags_list_place_priority_nag(self):
        raw = 'Prepare Slides *Work #q1 #urgent @"Main Office" !high !!nag tomorrow at 10am'
        res = parse_task_input(raw, now=NOW_UTC)
        assert res.title == "Prepare Slides"
        assert res.list_name == "Work"
        assert res.tags == ["q1", "urgent"]
        assert res.place_name == "Main Office"
        assert res.priority == 3
        assert res.nag_enabled is True
        assert res.due_at == "2026-01-15T10:00:00+00:00"
        assert res.all_day is False
        _verify_token_spans(raw, res)

        for tok in res.tokens:
            span = raw[tok.start : tok.end]
            if tok.kind == "tag":
                assert span.startswith("#")
            elif tok.kind == "list":
                assert span == "*Work"
            elif tok.kind == "place":
                assert span == '@"Main Office"'
            elif tok.kind == "nag":
                assert span == "!!nag"
            elif tok.kind == "priority":
                assert span == "!high"

    def test_place_hyphen_underscore_and_email_ignored(self):
        r1 = parse_task_input("Pick up parcel @home-office", now=NOW_UTC)
        assert r1.place_name == "home-office"
        assert r1.title == "Pick up parcel"

        r2 = parse_task_input("Stretch @gym_1", now=NOW_UTC)
        assert r2.place_name == "gym_1"
        assert r2.title == "Stretch"

        r3 = parse_task_input("Email bob@example.com today", now=NOW_UTC)
        assert r3.place_name is None
        assert r3.title == "Email bob@example.com"

    @pytest.mark.parametrize(
        ("token", "expected"),
        [
            ("!low", 1),
            ("!medium", 2),
            ("!high", 3),
            ("!urgent", 3),
            ("!1", 1),
            ("!2", 2),
            ("!3", 3),
            ("!4", 3),
        ],
    )
    def test_priority_mapping(self, token, expected):
        res = parse_task_input(f"Fix bug {token}", now=NOW_UTC)
        assert res.priority == expected
        assert res.title == "Fix bug"

    def test_single_list_and_place_only(self):
        res = parse_task_input("Task *One *Two @Home @Work", now=NOW_UTC)
        assert res.list_name == "One"
        assert res.place_name == "Home"

    def test_title_casing_and_whitespace_cleanup(self):
        raw = "  Fix   PeekTabDo  GTK4   CSS   #ui   tomorrow  "
        res = parse_task_input(raw, now=NOW_UTC)
        assert res.title == "Fix PeekTabDo GTK4 CSS"
        _verify_token_spans(raw, res)

    def test_duplicate_tags_deduplicated(self):
        res = parse_task_input("Notes #Work #work #linux", now=NOW_UTC)
        assert res.tags == ["Work", "linux"]
        assert res.title == "Notes"

    def test_naive_now_gets_local_timezone(self):
        naive_now = datetime(2026, 1, 14, 9, 0, 0)
        res = parse_task_input("Ping tomorrow at 10:00", now=naive_now)
        parsed_dt = datetime.fromisoformat(res.due_at)
        assert parsed_dt.tzinfo is not None

    def test_locale_registration_extensibility(self):
        it_kw = LocaleKeywords(
            code="it",
            today=("oggi",),
            tomorrow=("domani",),
            next_word=("prossimo", "prossima"),
            in_word=("tra", "fra"),
            at_word=("alle",),
            from_word=("dalle",),
            to_word=("alle",),
            every_word=("ogni",),
            last_word=("ultimo", "ultima"),
            and_word=("e",),
            after_completion=("dopo il completamento",),
            weekday_word=("giorno feriale", "feriali"),
            weekdays={"lunedì": 0, "lunedi": 0, "martedì": 1, "venerdì": 4},
            months={"gennaio": 1, "gen": 1},
            freq_units={"minuti": "MIN", "ore": "HOUR", "giorno": "DAY", "giorni": "DAY"},
            freq_adverbs={"quotidiano": ("DAILY", 1)},
            priorities={"alta": 3, "bassa": 1},
            nag_tokens=("insisti",),
            ordinal_suffixes=("",),
        )
        register_locale(it_kw)
        assert get_locale("it_IT").code == "it"
        res = parse_task_input("Comprare latte domani alle 10:30 !alta", now=NOW_UTC, locale="it")
        assert res.title == "Comprare latte"
        assert res.due_at == "2026-01-15T10:30:00+00:00"
        assert res.priority == 3


class TestAuditRegressions:
    @pytest.mark.parametrize(
        ("text", "expected_due", "expected_end"),
        [
            ("Meeting 11-12pm", "2026-01-14T11:00:00+00:00", "2026-01-14T12:00:00+00:00"),
            ("Workshop 9-12pm", "2026-01-14T09:00:00+00:00", "2026-01-14T12:00:00+00:00"),
            ("Shift 1-12pm", "2026-01-15T01:00:00+00:00", "2026-01-15T12:00:00+00:00"),
            ("Call 2pm-4", "2026-01-14T14:00:00+00:00", "2026-01-14T16:00:00+00:00"),
        ],
    )
    def test_time_range_meridiem_inference(self, text, expected_due, expected_end):
        res = parse_task_input(text, now=NOW_UTC)
        assert res.due_at == expected_due
        assert res.end_at == expected_end
        assert res.all_day is False

    def test_recurrence_without_date_sets_all_day_anchor(self):
        res = parse_task_input("Pay rent every 15th", now=NOW_UTC)
        assert res.rrule == "RRULE:FREQ=MONTHLY;BYMONTHDAY=15"
        assert res.all_day is True
        assert res.due_at == "2026-01-15T00:00:00+00:00"

    def test_every_1_day_singular_label(self):
        res = parse_task_input("Walk every 1 days", now=NOW_UTC)
        rec_tok = next(t for t in res.tokens if t.kind == "recurrence")
        assert rec_tok.label == "Every day"

    def test_relative_seconds_parsing(self):
        res = parse_task_input("Test notification in 20 sec", now=NOW_UTC)
        assert res.title == "Test notification"
        assert res.due_at == (NOW_UTC + timedelta(seconds=20)).isoformat()
        assert res.all_day is False
