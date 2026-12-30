"""Locale-pluggable natural language task parser for PeekTabDo."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Optional

from dateutil.relativedelta import relativedelta

from .i18n import _
from .models import (
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_MEDIUM,
    ParsedTaskInput,
    ParsedToken,
)

_RRULE_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
_WEEKDAY_FULL = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


@dataclass
class LocaleKeywords:
    """Keyword table for a natural-language parsing locale."""

    code: str
    today: tuple[str, ...]
    tomorrow: tuple[str, ...]
    next_word: tuple[str, ...]
    in_word: tuple[str, ...]
    at_word: tuple[str, ...]
    from_word: tuple[str, ...]
    to_word: tuple[str, ...]
    every_word: tuple[str, ...]
    last_word: tuple[str, ...]
    and_word: tuple[str, ...]
    after_completion: tuple[str, ...]
    weekday_word: tuple[str, ...]
    weekdays: dict[str, int]
    months: dict[str, int]
    freq_units: dict[str, str]
    freq_adverbs: dict[str, tuple[str, int]]
    priorities: dict[str, int]
    nag_tokens: tuple[str, ...] = ("nag",)
    ordinal_suffixes: tuple[str, ...] = ("st", "nd", "rd", "th")
    extra_rules: dict[str, str] = field(default_factory=dict)


_LOCALES: dict[str, LocaleKeywords] = {}


def register_locale(keywords: LocaleKeywords) -> None:
    """Register a locale keyword table (e.g. ``'en'``, ``'it'``)."""
    _LOCALES[keywords.code.lower().replace("-", "_")] = keywords


def get_locale(code: str = "en") -> LocaleKeywords:
    """Resolve a locale code to its keyword table, falling back to English."""
    normalized = (code or "en").lower().replace("-", "_").split(".", 1)[0]
    if normalized in _LOCALES:
        return _LOCALES[normalized]
    base = normalized.split("_", 1)[0]
    if base in _LOCALES:
        return _LOCALES[base]
    return _LOCALES["en"]


def list_locales() -> list[str]:
    """Return registered locale codes."""
    return sorted(_LOCALES.keys())


register_locale(
    LocaleKeywords(
        code="en",
        today=("today",),
        tomorrow=("tomorrow",),
        next_word=("next",),
        in_word=("in",),
        at_word=("at",),
        from_word=("from",),
        to_word=("to",),
        every_word=("every",),
        last_word=("last",),
        and_word=("and",),
        after_completion=("after completion",),
        weekday_word=("weekday", "weekdays"),
        weekdays={
            "monday": 0,
            "mon": 0,
            "tuesday": 1,
            "tue": 1,
            "tues": 1,
            "wednesday": 2,
            "wed": 2,
            "thursday": 3,
            "thu": 3,
            "thur": 3,
            "thurs": 3,
            "friday": 4,
            "fri": 4,
            "saturday": 5,
            "sat": 5,
            "sunday": 6,
            "sun": 6,
        },
        months={
            "january": 1,
            "jan": 1,
            "february": 2,
            "feb": 2,
            "march": 3,
            "mar": 3,
            "april": 4,
            "apr": 4,
            "may": 5,
            "june": 6,
            "jun": 6,
            "july": 7,
            "jul": 7,
            "august": 8,
            "aug": 8,
            "september": 9,
            "sep": 9,
            "sept": 9,
            "october": 10,
            "oct": 10,
            "november": 11,
            "nov": 11,
            "december": 12,
            "dec": 12,
        },
        freq_units={
            "second": "SEC",
            "seconds": "SEC",
            "sec": "SEC",
            "secs": "SEC",
            "minute": "MIN",
            "minutes": "MIN",
            "min": "MIN",
            "mins": "MIN",
            "hour": "HOUR",
            "hours": "HOUR",
            "hr": "HOUR",
            "hrs": "HOUR",
            "day": "DAY",
            "days": "DAY",
            "week": "WEEK",
            "weeks": "WEEK",
            "month": "MONTH",
            "months": "MONTH",
            "year": "YEAR",
            "years": "YEAR",
        },
        freq_adverbs={
            "daily": ("DAILY", 1),
            "weekly": ("WEEKLY", 1),
            "monthly": ("MONTHLY", 1),
            "yearly": ("YEARLY", 1),
            "annually": ("YEARLY", 1),
        },
        priorities={
            "low": PRIORITY_LOW,
            "medium": PRIORITY_MEDIUM,
            "med": PRIORITY_MEDIUM,
            "high": PRIORITY_HIGH,
            "urgent": PRIORITY_HIGH,
            "1": PRIORITY_LOW,
            "2": PRIORITY_MEDIUM,
            "3": PRIORITY_HIGH,
            "4": PRIORITY_HIGH,
        },
        nag_tokens=("nag",),
        ordinal_suffixes=("st", "nd", "rd", "th"),
    )
)


def _alt_pattern(words: tuple[str, ...] | list[str]) -> str:
    sorted_words = sorted(words, key=len, reverse=True)
    return "(?:" + "|".join(re.escape(w) for w in sorted_words) + ")"


def _resolve_now(now: Optional[datetime]) -> datetime:
    local_tz = datetime.now().astimezone().tzinfo
    if now is None:
        return datetime.now().astimezone().replace(microsecond=0)
    if now.tzinfo is None:
        return now.replace(tzinfo=local_tz, microsecond=0)
    return now.replace(microsecond=0)


def _next_weekday(base: date, target_wd: int) -> date:
    days_ahead = (target_wd - base.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return base + timedelta(days=days_ahead)


def _parse_clock_parts(
    hour_str: str,
    minute_str: Optional[str],
    meridiem: Optional[str],
) -> Optional[time]:
    hour = int(hour_str)
    minute = int(minute_str) if minute_str is not None else 0
    if minute < 0 or minute > 59:
        return None
    if meridiem:
        mer = meridiem.lower()
        if hour < 1 or hour > 12:
            return None
        if mer == "am":
            hour = 0 if hour == 12 else hour
        elif mer == "pm":
            hour = hour if hour == 12 else hour + 12
        else:
            return None
    else:
        if hour < 0 or hour > 23:
            return None
    return time(hour=hour, minute=minute)


def _format_rrule(freq: str, interval: int = 1, **extras: str) -> str:
    parts = [f"FREQ={freq}"]
    if interval > 1:
        parts.append(f"INTERVAL={interval}")
    for key, val in extras.items():
        if val:
            parts.append(f"{key}={val}")
    return "RRULE:" + ";".join(parts)


def _priority_label(priority: int) -> str:
    if priority == PRIORITY_LOW:
        return _("Low priority")
    if priority == PRIORITY_MEDIUM:
        return _("Medium priority")
    if priority == PRIORITY_HIGH:
        return _("High priority")
    return _("No priority")


def _cleanup_title(text: str, claimed: list[tuple[int, int]]) -> str:
    if not claimed:
        return re.sub(r"\s+", " ", text).strip()
    pieces: list[str] = []
    cursor = 0
    for start, end in sorted(claimed):
        if start > cursor:
            pieces.append(text[cursor:start])
        pieces.append(" ")
        cursor = max(cursor, end)
    if cursor < len(text):
        pieces.append(text[cursor:])
    cleaned = "".join(pieces)
    # Remove spaces directly before simple closing punctuation left by token extraction
    cleaned = re.sub(r"\s+([,;:!?])", r"\1", cleaned)
    # Collapse duplicate spaces and strip orphaned boundary commas/semicolons/dashes
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = re.sub(r"^[,;:\-–—\s]+|[,;:\-–—\s]+$", "", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def _first_rrule_occurrence(
    rrule_str: str,
    base_now: datetime,
    parsed_time: time,
    *,
    allow_today_start: bool = False,
) -> Optional[date]:
    """Find the first calendar date matching rrule_str at parsed_time >= base_now."""
    try:
        from dateutil.rrule import rrulestr
    except ImportError:
        return None
    rule_body = rrule_str.removeprefix("RRULE:")
    dtstart = datetime.combine(base_now.date(), parsed_time)
    if allow_today_start:
        lower = datetime.combine(base_now.date(), time(0, 0))
    else:
        lower = base_now.replace(tzinfo=None)
    try:
        rule = rrulestr(rule_body, dtstart=dtstart)
        candidate = rule.after(lower - timedelta(seconds=1), inc=True)
        return candidate.date() if candidate is not None else None
    except (ValueError, TypeError):
        return None


def parse_task_input(
    text: str,
    now: Optional[datetime] = None,
    locale: str = "en",
) -> ParsedTaskInput:
    """Parse natural-language task input into structured fields and token spans.

    Supported syntax (default ``en`` locale):
    - Dates: ``today``, ``tomorrow``, ``next monday``..``sunday``,
      ``monday``..``sunday``, ``in N minutes/hours/days/weeks/months``,
      ``Jan 15``, ``January 15``, ``2026-01-15``, ``01/15``.
    - Times and ranges: ``at 14:30``, ``at 2pm``, ``at 9:30am``,
      ``14:00-15:30``, ``2pm-3:30pm``.
    - Recurrences (RFC 5545 ``RRULE:...``): ``every day`` / ``daily``,
      ``every weekday`` / ``weekdays``, ``every week`` / ``weekly``,
      ``every month`` / ``monthly``, ``every year`` / ``yearly``,
      ``every monday`` (or comma/and-separated days), ``every N days/weeks/months``,
      ``every 15th``, ``every last friday``, plus ``... after completion``.
    - Metadata: ``#tag`` (multiple), ``*list`` (single), ``@place`` (single,
      supports quotes or hyphen/underscore names), ``!low|!medium|!high|!urgent|!1..4``,
      ``!!nag``.

    Weekday rule: both ``<weekday>`` and ``next <weekday>`` resolve to the
    strictly upcoming occurrence (1..7 days ahead).
    """
    kw = get_locale(locale)
    base_now = _resolve_now(now)
    tz = base_now.tzinfo

    claimed: list[tuple[int, int]] = []
    tokens: list[ParsedToken] = []

    def overlaps(start: int, end: int) -> bool:
        return any(not (end <= cs or start >= ce) for cs, ce in claimed)

    def claim(start: int, end: int, kind: str, label: str) -> None:
        claimed.append((start, end))
        tokens.append(ParsedToken(start=start, end=end, kind=kind, label=label))

    tags: list[str] = []
    tags_seen: set[str] = set()
    list_name: Optional[str] = None
    place_name: Optional[str] = None
    priority: Optional[int] = None
    nag_enabled = False
    rrule: Optional[str] = None
    recurrence_mode = "calendar"

    parsed_date: Optional[date] = None
    parsed_relative_dt: Optional[datetime] = None
    parsed_time_start: Optional[time] = None
    parsed_time_end: Optional[time] = None
    has_explicit_date = False
    has_explicit_time = False

    # 1. !!nag (must precede !priority)
    nag_alt = _alt_pattern(kw.nag_tokens)
    nag_re = re.compile(rf"(?:^|(?<=\s))(!!{nag_alt})\b", re.IGNORECASE)
    for m in nag_re.finditer(text):
        s, e = m.span(1)
        if not overlaps(s, e):
            nag_enabled = True
            claim(s, e, "nag", _("Nag"))
            break

    # 2. Inline metadata: #tag, *list, @place, !priority
    tag_re = re.compile(r"(?:^|(?<=\s))(#([\w-]+))")
    for m in tag_re.finditer(text):
        s, e = m.span(1)
        tag_val = m.group(2)
        if not overlaps(s, e):
            key = tag_val.lower()
            if key not in tags_seen:
                tags_seen.add(key)
                tags.append(tag_val)
            claim(s, e, "tag", f"#{tag_val}")

    list_re = re.compile(r'(?:^|(?<=\s))(\*("([^"]+)"|\'([^\']+)\'|([\w-]+)))')
    for m in list_re.finditer(text):
        s, e = m.span(1)
        if list_name is None and not overlaps(s, e):
            val = (m.group(3) or m.group(4) or m.group(5) or "").strip()
            if val:
                list_name = val
                claim(s, e, "list", f"*{val}")
                break

    place_re = re.compile(r'(?:^|(?<=\s))(@("([^"]+)"|\'([^\']+)\'|([\w-]+)))')
    for m in place_re.finditer(text):
        s, e = m.span(1)
        if place_name is None and not overlaps(s, e):
            val = (m.group(3) or m.group(4) or m.group(5) or "").strip()
            if val:
                place_name = val
                claim(s, e, "place", f"@{val}")
                break

    prio_alt = _alt_pattern(list(kw.priorities.keys()))
    prio_re = re.compile(rf"(?:^|(?<=\s))(!({prio_alt}))\b", re.IGNORECASE)
    for m in prio_re.finditer(text):
        s, e = m.span(1)
        if priority is None and not overlaps(s, e):
            val = kw.priorities[m.group(2).lower()]
            priority = max(0, min(3, val))
            claim(s, e, "priority", _priority_label(priority))
            break

    # 3. Recurrences (before standalone dates/times)
    every_alt = _alt_pattern(kw.every_word)
    last_alt = _alt_pattern(kw.last_word)
    wd_alt = _alt_pattern(list(kw.weekdays.keys()))
    wd_word_alt = _alt_pattern(kw.weekday_word)
    and_alt = _alt_pattern(kw.and_word)
    after_alt = _alt_pattern(kw.after_completion)
    after_opt = rf"(?:\s+(?P<after>{after_alt})\b)?"
    ord_alt = _alt_pattern(kw.ordinal_suffixes)
    adv_alt = _alt_pattern(list(kw.freq_adverbs.keys()))
    rec_unit_alt = _alt_pattern(
        [k for k, v in kw.freq_units.items() if v in ("DAY", "WEEK", "MONTH", "YEAR")]
    )
    unit_to_freq = {
        "DAY": "DAILY",
        "WEEK": "WEEKLY",
        "MONTH": "MONTHLY",
        "YEAR": "YEARLY",
    }

    def _apply_recurrence(m: re.Match[str], rule_val: str, label: str) -> None:
        nonlocal rrule, recurrence_mode
        s, e = m.span()
        rrule = rule_val
        after_txt = m.groupdict().get("after")
        if after_txt:
            recurrence_mode = "completion"
            full_label = _("{rule} after completion").format(rule=label)
        else:
            full_label = label
        claim(s, e, "recurrence", full_label)

    # 3a. every last <weekday>
    pat_last_wd = re.compile(
        rf"\b{every_alt}\s+{last_alt}\s+(?P<wd>{wd_alt})\b{after_opt}",
        re.IGNORECASE,
    )
    for m in pat_last_wd.finditer(text):
        if rrule is None and not overlaps(*m.span()):
            wd_idx = kw.weekdays[m.group("wd").lower()]
            rule_val = _format_rrule("MONTHLY", BYDAY=f"-1{_RRULE_DAYS[wd_idx]}")
            label = _("Every last {day}").format(day=_WEEKDAY_FULL[wd_idx])
            _apply_recurrence(m, rule_val, label)
            break

    # 3b. every <N>th (monthly day)
    if rrule is None:
        pat_monthday = re.compile(
            rf"\b{every_alt}\s+(?P<day>[1-9]|[12][0-9]|3[01])(?:{ord_alt})\b{after_opt}",
            re.IGNORECASE,
        )
        for m in pat_monthday.finditer(text):
            if not overlaps(*m.span()):
                day_num = int(m.group("day"))
                rule_val = _format_rrule("MONTHLY", BYMONTHDAY=str(day_num))
                label = _("Every {day}").format(day=m.group("day"))
                _apply_recurrence(m, rule_val, label)
                break

    # 3c. every <N> days/weeks/months/years
    _sing_labels = {"DAY": "day", "WEEK": "week", "MONTH": "month", "YEAR": "year"}
    _plur_labels = {"DAY": "days", "WEEK": "weeks", "MONTH": "months", "YEAR": "years"}
    if rrule is None:
        pat_every_n = re.compile(
            rf"\b{every_alt}\s+(?P<num>\d+)\s+(?P<unit>{rec_unit_alt})\b{after_opt}",
            re.IGNORECASE,
        )
        for m in pat_every_n.finditer(text):
            if not overlaps(*m.span()):
                interval = max(1, int(m.group("num")))
                unit_code = kw.freq_units[m.group("unit").lower()]
                freq = unit_to_freq[unit_code]
                rule_val = _format_rrule(freq, interval=interval)
                if interval == 1:
                    label = _("Every {unit}").format(unit=_sing_labels[unit_code])
                else:
                    label = _("Every {n} {unit}").format(n=interval, unit=_plur_labels[unit_code])
                _apply_recurrence(m, rule_val, label)
                break

    # 3d. every weekday / every weekdays
    if rrule is None:
        pat_every_wd_group = re.compile(
            rf"\b{every_alt}\s+{wd_word_alt}\b{after_opt}",
            re.IGNORECASE,
        )
        for m in pat_every_wd_group.finditer(text):
            if not overlaps(*m.span()):
                rule_val = _format_rrule("WEEKLY", BYDAY="MO,TU,WE,TH,FR")
                _apply_recurrence(m, rule_val, _("Every weekday"))
                break

    # 3e. every <weekday> (comma / and separated)
    if rrule is None:
        pat_every_days = re.compile(
            rf"\b{every_alt}\s+(?P<days>{wd_alt}(?:\s*(?:,|\s+{and_alt}\s+|,\s*{and_alt}\s+)\s*{wd_alt})*)\b{after_opt}",
            re.IGNORECASE,
        )
        for m in pat_every_days.finditer(text):
            if not overlaps(*m.span()):
                raw_days = re.findall(rf"\b({wd_alt})\b", m.group("days"), re.IGNORECASE)
                indices: list[int] = []
                for rd in raw_days:
                    idx = kw.weekdays[rd.lower()]
                    if idx not in indices:
                        indices.append(idx)
                if indices:
                    byday = ",".join(_RRULE_DAYS[i] for i in indices)
                    rule_val = _format_rrule("WEEKLY", BYDAY=byday)
                    if len(indices) == 1:
                        label = _("Every {day}").format(day=_WEEKDAY_FULL[indices[0]])
                    else:
                        names = ", ".join(_WEEKDAY_FULL[i][:3] for i in indices)
                        label = _("Every {days}").format(days=names)
                    _apply_recurrence(m, rule_val, label)
                    break

    # 3f. every day / week / month / year
    if rrule is None:
        sing_units = [
            k for k, v in kw.freq_units.items() if v in ("DAY", "WEEK", "MONTH", "YEAR")
        ]
        sing_alt = _alt_pattern(sing_units)
        pat_every_single = re.compile(
            rf"\b{every_alt}\s+(?P<unit>{sing_alt})\b{after_opt}",
            re.IGNORECASE,
        )
        for m in pat_every_single.finditer(text):
            if not overlaps(*m.span()):
                unit_code = kw.freq_units[m.group("unit").lower()]
                freq = unit_to_freq[unit_code]
                rule_val = _format_rrule(freq)
                label = _("Every {unit}").format(unit=m.group("unit").lower())
                _apply_recurrence(m, rule_val, label)
                break

    # 3g. Standalone adverbs: daily, weekly, monthly, yearly, weekdays
    if rrule is None:
        pat_weekday_standalone = re.compile(
            rf"\b{wd_word_alt}\b{after_opt}",
            re.IGNORECASE,
        )
        for m in pat_weekday_standalone.finditer(text):
            if not overlaps(*m.span()):
                rule_val = _format_rrule("WEEKLY", BYDAY="MO,TU,WE,TH,FR")
                _apply_recurrence(m, rule_val, _("Every weekday"))
                break

    if rrule is None:
        pat_adverb = re.compile(
            rf"\b(?P<adv>{adv_alt})\b{after_opt}",
            re.IGNORECASE,
        )
        for m in pat_adverb.finditer(text):
            if not overlaps(*m.span()):
                freq, interval = kw.freq_adverbs[m.group("adv").lower()]
                rule_val = _format_rrule(freq, interval=interval)
                _apply_recurrence(m, rule_val, m.group("adv").capitalize())
                break

    # 4. Relative expressions: in N minutes/min/hours/hr/days/weeks/months
    in_alt = _alt_pattern(kw.in_word)
    all_unit_alt = _alt_pattern(list(kw.freq_units.keys()))
    rel_re = re.compile(
        rf"\b{in_alt}\s+(?P<num>\d+)\s+(?P<unit>{all_unit_alt})\b",
        re.IGNORECASE,
    )
    for m in rel_re.finditer(text):
        if not overlaps(*m.span()):
            amount = int(m.group("num"))
            unit_code = kw.freq_units[m.group("unit").lower()]
            if unit_code == "SEC":
                parsed_relative_dt = base_now + timedelta(seconds=amount)
                has_explicit_time = True
                claim(*m.span(), "time", m.group(0).strip())
            elif unit_code == "MIN":
                parsed_relative_dt = base_now + timedelta(minutes=amount)
                has_explicit_time = True
                claim(*m.span(), "time", m.group(0).strip())
            elif unit_code == "HOUR":
                parsed_relative_dt = base_now + timedelta(hours=amount)
                has_explicit_time = True
                claim(*m.span(), "time", m.group(0).strip())
            elif unit_code == "DAY":
                parsed_date = base_now.date() + timedelta(days=amount)
                has_explicit_date = True
                claim(*m.span(), "date", parsed_date.isoformat())
            elif unit_code == "WEEK":
                parsed_date = base_now.date() + timedelta(weeks=amount)
                has_explicit_date = True
                claim(*m.span(), "date", parsed_date.isoformat())
            elif unit_code == "MONTH":
                parsed_date = base_now.date() + relativedelta(months=amount)
                has_explicit_date = True
                claim(*m.span(), "date", parsed_date.isoformat())
            elif unit_code == "YEAR":
                parsed_date = base_now.date() + relativedelta(years=amount)
                has_explicit_date = True
                claim(*m.span(), "date", parsed_date.isoformat())
            break

    # 5. Explicit dates
    if not has_explicit_date and parsed_relative_dt is None:
        # 5a. ISO YYYY-MM-DD
        iso_re = re.compile(r"\b(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})\b")
        for m in iso_re.finditer(text):
            if not overlaps(*m.span()):
                try:
                    d_val = date(int(m.group("y")), int(m.group("m")), int(m.group("d")))
                except ValueError:
                    continue
                parsed_date = d_val
                has_explicit_date = True
                claim(*m.span(), "date", d_val.isoformat())
                break

    if not has_explicit_date and parsed_relative_dt is None:
        # 5b. Month name + day (e.g. Jan 15, January 15th, Jan 15, 2026)
        mon_alt = _alt_pattern(list(kw.months.keys()))
        mon_day_re = re.compile(
            rf"\b(?P<mon>{mon_alt})\.?\s+(?P<day>[1-9]|[12][0-9]|3[01])(?:{ord_alt})?(?:,?\s+(?P<year>\d{{4}}))?\b",
            re.IGNORECASE,
        )
        for m in mon_day_re.finditer(text):
            if not overlaps(*m.span()):
                month_num = kw.months[m.group("mon").lower()]
                day_num = int(m.group("day"))
                year_num = int(m.group("year")) if m.group("year") else base_now.year
                try:
                    d_val = date(year_num, month_num, day_num)
                except ValueError:
                    continue
                if not m.group("year") and d_val < base_now.date():
                    try:
                        d_val = date(year_num + 1, month_num, day_num)
                    except ValueError:
                        pass
                parsed_date = d_val
                has_explicit_date = True
                claim(*m.span(), "date", d_val.isoformat())
                break

    if not has_explicit_date and parsed_relative_dt is None:
        # 5c. Numeric MM/DD or MM/DD/YYYY
        slash_re = re.compile(r"\b(?P<m>0?[1-9]|1[0-2])/(?P<d>0?[1-9]|[12][0-9]|3[01])(?:/(?P<y>\d{4}))?\b")
        for m in slash_re.finditer(text):
            if not overlaps(*m.span()):
                month_num = int(m.group("m"))
                day_num = int(m.group("d"))
                year_num = int(m.group("y")) if m.group("y") else base_now.year
                try:
                    d_val = date(year_num, month_num, day_num)
                except ValueError:
                    continue
                if not m.group("y") and d_val < base_now.date():
                    try:
                        d_val = date(year_num + 1, month_num, day_num)
                    except ValueError:
                        pass
                parsed_date = d_val
                has_explicit_date = True
                claim(*m.span(), "date", d_val.isoformat())
                break

    if not has_explicit_date and parsed_relative_dt is None:
        # 5d. today / tomorrow
        tomorrow_alt = _alt_pattern(kw.tomorrow)
        today_alt = _alt_pattern(kw.today)
        tom_re = re.compile(rf"\b{tomorrow_alt}\b", re.IGNORECASE)
        tod_re = re.compile(rf"\b{today_alt}\b", re.IGNORECASE)
        for m in tom_re.finditer(text):
            if not overlaps(*m.span()):
                parsed_date = base_now.date() + timedelta(days=1)
                has_explicit_date = True
                claim(*m.span(), "date", _("Tomorrow"))
                break
        if not has_explicit_date:
            for m in tod_re.finditer(text):
                if not overlaps(*m.span()):
                    parsed_date = base_now.date()
                    has_explicit_date = True
                    claim(*m.span(), "date", _("Today"))
                    break

    if not has_explicit_date and parsed_relative_dt is None:
        # 5e. next <weekday> / <weekday>
        next_alt = _alt_pattern(kw.next_word)
        next_wd_re = re.compile(rf"\b{next_alt}\s+(?P<wd>{wd_alt})\b", re.IGNORECASE)
        for m in next_wd_re.finditer(text):
            if not overlaps(*m.span()):
                wd_idx = kw.weekdays[m.group("wd").lower()]
                parsed_date = _next_weekday(base_now.date(), wd_idx)
                has_explicit_date = True
                claim(*m.span(), "date", parsed_date.isoformat())
                break
        if not has_explicit_date:
            bare_wd_re = re.compile(rf"\b(?P<wd>{wd_alt})\b", re.IGNORECASE)
            for m in bare_wd_re.finditer(text):
                if not overlaps(*m.span()):
                    wd_idx = kw.weekdays[m.group("wd").lower()]
                    parsed_date = _next_weekday(base_now.date(), wd_idx)
                    has_explicit_date = True
                    claim(*m.span(), "date", parsed_date.isoformat())
                    break

    # 6. Times & ranges (ranges before single times)
    at_alt = _alt_pattern(kw.at_word)
    from_alt = _alt_pattern(kw.from_word)
    to_alt = _alt_pattern(kw.to_word)
    prefix_opt = rf"(?:(?:{at_alt}|{from_alt})\s+)?"
    range_re = re.compile(
        rf"\b{prefix_opt}"
        rf"(?P<h1>\d{{1,2}})(?::(?P<m1>[0-5]\d))?\s*(?P<ap1>am|pm)?"
        rf"\s*(?:(?P<sep>[-–—])|\s+{to_alt}\s+)\s*"
        rf"(?P<h2>\d{{1,2}})(?::(?P<m2>[0-5]\d))?\s*(?P<ap2>am|pm)?\b",
        re.IGNORECASE,
    )
    if parsed_relative_dt is None:
        for m in range_re.finditer(text):
            if overlaps(*m.span()):
                continue
            h1, m1, ap1 = m.group("h1"), m.group("m1"), m.group("ap1")
            h2, m2, ap2 = m.group("h2"), m.group("m2"), m.group("ap2")
            sep = m.group("sep")
            has_time_cue_1 = bool(m1 is not None or ap1)
            has_time_cue_2 = bool(m2 is not None or ap2)
            # Avoid false positives like "buy 2-3 apples" or "move 1 to 2 boxes"
            if sep is None:
                if not (has_time_cue_1 and has_time_cue_2):
                    continue
            else:
                if not (has_time_cue_1 or has_time_cue_2):
                    continue
            h1_i, h2_i = int(h1), int(h2)
            eff_ap1 = ap1
            eff_ap2 = ap2
            if not ap1 and ap2 and 1 <= h1_i <= 12:
                ap2_l = ap2.lower()
                if h2_i == 12:
                    eff_ap1 = "am" if ap2_l == "pm" else "pm"
                elif h1_i < h2_i or h1_i == 12:
                    eff_ap1 = ap2_l
                else:
                    eff_ap1 = "am" if ap2_l == "pm" else "pm"
            elif ap1 and not ap2 and 1 <= h2_i <= 12:
                ap1_l = ap1.lower()
                if h2_i == 12:
                    eff_ap2 = "pm" if ap1_l == "am" else "am"
                elif h1_i < h2_i or h1_i == 12:
                    eff_ap2 = ap1_l
                else:
                    eff_ap2 = "pm" if ap1_l == "am" else "am"
            t1 = _parse_clock_parts(h1, m1, eff_ap1)
            t2 = _parse_clock_parts(h2, m2, eff_ap2)
            if t1 is None or t2 is None:
                continue
            parsed_time_start = t1
            parsed_time_end = t2
            has_explicit_time = True
            label = f"{t1.strftime('%H:%M')}–{t2.strftime('%H:%M')}"
            claim(*m.span(), "time", label)
            break

    if not has_explicit_time and parsed_relative_dt is None:
        # 6b. Single time: at 14:30, at 2pm, at 9:30am, 14:30, 2pm, 9:30am
        single_time_re = re.compile(
            rf"\b(?:{at_alt}\s+)?(?P<h>\d{{1,2}}):(?P<m>[0-5]\d)\s*(?P<ap>am|pm)?\b"
            rf"|\b(?:{at_alt}\s+)?(?P<h2_ap>\d{{1,2}})\s*(?P<ap2>am|pm)\b",
            re.IGNORECASE,
        )
        for m in single_time_re.finditer(text):
            if overlaps(*m.span()):
                continue
            if m.group("h") is not None:
                t_val = _parse_clock_parts(m.group("h"), m.group("m"), m.group("ap"))
            else:
                t_val = _parse_clock_parts(m.group("h2_ap"), None, m.group("ap2"))
            if t_val is None:
                continue
            parsed_time_start = t_val
            has_explicit_time = True
            claim(*m.span(), "time", t_val.strftime("%H:%M"))
            break

    # 7. Assemble due_at / end_at / all_day
    due_at: Optional[str] = None
    end_at: Optional[str] = None
    all_day = False

    if parsed_relative_dt is not None:
        due_at = parsed_relative_dt.replace(microsecond=0).isoformat()
        all_day = False
    elif has_explicit_date and parsed_date is not None:
        if has_explicit_time and parsed_time_start is not None:
            start_dt = datetime.combine(parsed_date, parsed_time_start, tzinfo=tz)
            due_at = start_dt.isoformat()
            all_day = False
            if parsed_time_end is not None:
                end_date = parsed_date
                if parsed_time_end <= parsed_time_start:
                    end_date = parsed_date + timedelta(days=1)
                end_dt = datetime.combine(end_date, parsed_time_end, tzinfo=tz)
                end_at = end_dt.isoformat()
        else:
            start_dt = datetime.combine(parsed_date, time(0, 0), tzinfo=tz)
            due_at = start_dt.isoformat()
            all_day = True
    elif has_explicit_time and parsed_time_start is not None:
        target_date = base_now.date()
        if rrule is not None:
            occ_date = _first_rrule_occurrence(rrule, base_now, parsed_time_start)
            if occ_date is not None:
                target_date = occ_date
        else:
            candidate_dt = datetime.combine(target_date, parsed_time_start, tzinfo=tz)
            if candidate_dt < base_now:
                target_date = target_date + timedelta(days=1)
        start_dt = datetime.combine(target_date, parsed_time_start, tzinfo=tz)
        due_at = start_dt.isoformat()
        all_day = False
        if parsed_time_end is not None:
            end_date = target_date
            if parsed_time_end <= parsed_time_start:
                end_date = target_date + timedelta(days=1)
            end_dt = datetime.combine(end_date, parsed_time_end, tzinfo=tz)
            end_at = end_dt.isoformat()
    elif rrule is not None:
        occ_date = _first_rrule_occurrence(rrule, base_now, time(0, 0), allow_today_start=True)
        if occ_date is None:
            occ_date = base_now.date()
        start_dt = datetime.combine(occ_date, time(0, 0), tzinfo=tz)
        due_at = start_dt.isoformat()
        all_day = True

    tokens.sort(key=lambda t: (t.start, t.end))
    title = _cleanup_title(text, claimed)

    return ParsedTaskInput(
        title=title,
        due_at=due_at,
        end_at=end_at,
        all_day=all_day,
        rrule=rrule,
        recurrence_mode=recurrence_mode,
        tags=tags,
        list_name=list_name,
        place_name=place_name,
        priority=priority,
        nag_enabled=nag_enabled,
        tokens=tokens,
    )
