"""Recurrence expansion, DST-safe advancement, RRULE descriptions, and habit streaks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Optional

from dateutil.relativedelta import relativedelta
from dateutil.rrule import rrulestr
from dateutil.tz import tzlocal

from .i18n import _, ngettext
from .models import HabitLog, Task

_DAY_NAMES = {
    "MO": "Monday",
    "TU": "Tuesday",
    "WE": "Wednesday",
    "TH": "Thursday",
    "FR": "Friday",
    "SA": "Saturday",
    "SU": "Sunday",
}

_DAY_SHORT = {
    "MO": "Mon",
    "TU": "Tue",
    "WE": "Wed",
    "TH": "Thu",
    "FR": "Fri",
    "SA": "Sat",
    "SU": "Sun",
}

_ORD_LABELS = {
    -1: "last",
    1: "first",
    2: "second",
    3: "third",
    4: "fourth",
    5: "fifth",
}


def _local_tz() -> tzinfo:
    return tzlocal()


def _is_dynamic_tz(tz: Optional[tzinfo]) -> bool:
    """Return True when ``tz`` is a DST-aware tzinfo rather than a fixed offset."""
    return tz is not None and not isinstance(tz, timezone)


def _resolve_effective_tz(
    due_dt: Optional[datetime],
    now_dt: datetime,
    explicit_tz: Optional[tzinfo],
) -> tzinfo:
    """Choose the best timezone for DST-safe wall-clock recurrence expansion."""
    if explicit_tz is not None:
        return explicit_tz
    if due_dt is None:
        return now_dt.tzinfo or _local_tz()
    due_tz = due_dt.tzinfo
    if _is_dynamic_tz(due_tz):
        return due_tz
    if due_tz == timezone.utc:
        return timezone.utc
    # ISO-8601 strings lose IANA zone names; recover DST-aware tzinfo when offset matches.
    candidates: list[tzinfo] = []
    if _is_dynamic_tz(now_dt.tzinfo):
        candidates.append(now_dt.tzinfo)
    local = _local_tz()
    if _is_dynamic_tz(local):
        candidates.append(local)
    due_offset = due_dt.utcoffset()
    for cand in candidates:
        if due_dt.astimezone(cand).utcoffset() == due_offset:
            return cand
    return due_tz or _local_tz()


def _parse_iso_aware(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_local_tz())
    return dt


def _normalize_rrule(rrule: str) -> str:
    text = rrule.strip()
    if text.upper().startswith("RRULE:"):
        text = text[6:]
    return text.upper()


_VALID_FREQS = frozenset({"YEARLY", "MONTHLY", "WEEKLY", "DAILY", "HOURLY", "MINUTELY"})


class InvalidRRuleError(ValueError):
    """Raised when an RRULE string is syntactically invalid or uses an unsupported FREQ."""


def validate_rrule(rrule: Optional[str]) -> Optional[str]:
    """Validate and normalize an RFC 5545 RRULE string.

    Returns ``None`` for ``None`` or blank strings, or ``"RRULE:<normalized>"``
    when valid. Raises :class:`InvalidRRuleError` for malformed rules.
    """
    if rrule is None:
        return None
    if not isinstance(rrule, str):
        raise InvalidRRuleError("Field 'rrule' must be a string.")
    if not rrule.strip():
        return None
    body = _normalize_rrule(rrule)
    params = _parse_rrule_params(body)
    freq = params.get("FREQ", "")
    if freq not in _VALID_FREQS:
        raise InvalidRRuleError(f"Unsupported or missing RRULE FREQ: {rrule!r}")
    try:
        rrulestr(body, dtstart=datetime(2026, 1, 1, 9, 0))
    except (ValueError, TypeError) as exc:
        raise InvalidRRuleError(f"Invalid RRULE: {rrule!r}") from exc
    return rrule.strip()


def _parse_rrule_params(rrule: str) -> dict[str, str]:
    body = _normalize_rrule(rrule)
    params: dict[str, str] = {}
    for part in body.split(";"):
        if "=" in part:
            key, val = part.split("=", 1)
            params[key.strip().upper()] = val.strip().upper()
    return params


def _ordinal(n: int) -> str:
    if 11 <= (abs(n) % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(abs(n) % 10, "th")
    return f"{n}{suffix}"


def _delta_for_completion(freq: str, interval: int) -> Optional[relativedelta]:
    if freq == "DAILY":
        return relativedelta(days=interval)
    if freq == "WEEKLY":
        return relativedelta(weeks=interval)
    if freq == "MONTHLY":
        return relativedelta(months=interval)
    if freq == "YEARLY":
        return relativedelta(years=interval)
    if freq == "HOURLY":
        return relativedelta(hours=interval)
    if freq == "MINUTELY":
        return relativedelta(minutes=interval)
    return None


def _attach_tz(naive_dt: datetime, tz) -> datetime:
    """Re-attach ``tz`` to a naive wall-clock datetime, preserving local clock time across DST."""
    return naive_dt.replace(tzinfo=tz, microsecond=0)


def compute_next_occurrence(
    task: Task,
    completed_at: Optional[datetime] = None,
    skipped: bool = False,
    tz: Optional[tzinfo] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Compute ``(next_due_at, next_end_at)`` ISO strings for a recurring task.

    Compatible with ``peektabdo.db.NextDueFn``.

    Behavior:
    - ``recurrence_mode == "calendar"``: expands ``task.rrule`` in the wall-clock
      timezone of ``task.due_at`` (so 09:00 stays 09:00 across DST transitions)
      and returns the first occurrence strictly after ``due_at`` (or anchored on
      ``completed_at`` if ``due_at`` is absent).
    - ``recurrence_mode == "completion"``: advances ``completed_at`` by the
      RRULE ``FREQ``/``INTERVAL`` (using ``relativedelta`` for month/year safety),
      preserving wall-clock time-of-day when ``task.all_day`` is True.
    - ``skipped`` is accepted for ``NextDueFn`` compatibility; skipping advances
      to the next scheduled occurrence without modifying streak semantics.
    - ``tz`` optionally supplies a DST-aware ``tzinfo`` (e.g. ``ZoneInfo``) when
      the task's ISO-8601 ``due_at`` only carries a numeric UTC offset. When
      omitted, a matching dynamic tz from ``completed_at`` or ``tzlocal()`` is
      used automatically for non-UTC offsets.
    - If ``task.end_at`` is set after ``task.due_at``, the wall-clock duration
      ``end_at - due_at`` is preserved on the next occurrence.
    """
    if not task.rrule:
        return (None, None)

    normalized = validate_rrule(task.rrule)
    if normalized is None:
        return (None, None)
    rule_body = _normalize_rrule(normalized)
    params = _parse_rrule_params(rule_body)

    due_dt = _parse_iso_aware(task.due_at)
    end_dt = _parse_iso_aware(task.end_at)

    if completed_at is None:
        now_dt = datetime.now(_local_tz()).replace(microsecond=0)
    elif completed_at.tzinfo is None:
        now_dt = completed_at.replace(
            tzinfo=(tz or (due_dt.tzinfo if due_dt else _local_tz())),
            microsecond=0,
        )
    else:
        now_dt = completed_at.replace(microsecond=0)

    eff_tz = _resolve_effective_tz(due_dt, now_dt, tz)

    # Compute wall-clock duration so DST transitions preserve e.g. 09:00-10:00
    duration: Optional[timedelta] = None
    if due_dt is not None and end_dt is not None:
        due_naive = due_dt.astimezone(eff_tz).replace(tzinfo=None)
        end_naive = end_dt.astimezone(eff_tz).replace(tzinfo=None)
        if end_naive > due_naive:
            duration = end_naive - due_naive

    next_naive: Optional[datetime] = None

    if task.recurrence_mode == "completion":
        freq = params.get("FREQ", "")
        try:
            interval = max(1, int(params.get("INTERVAL", "1")))
        except ValueError:
            interval = 1

        base_local = now_dt.astimezone(eff_tz)
        base_naive = base_local.replace(tzinfo=None)
        if task.all_day:
            if due_dt is not None:
                base_naive = datetime.combine(base_naive.date(), due_dt.astimezone(eff_tz).time())
            else:
                base_naive = datetime.combine(base_naive.date(), datetime.min.time())

        if freq == "WEEKLY" and "BYDAY" in params and interval == 1:
            try:
                rule = rrulestr(rule_body, dtstart=base_naive)
                next_naive = rule.after(base_naive, inc=False)
            except (ValueError, TypeError):
                next_naive = None
        else:
            delta = _delta_for_completion(freq, interval)
            if delta is not None:
                next_naive = base_naive + delta
            else:
                try:
                    rule = rrulestr(rule_body, dtstart=base_naive)
                    next_naive = rule.after(base_naive, inc=False)
                except (ValueError, TypeError):
                    next_naive = None
    else:
        anchor = due_dt.astimezone(eff_tz) if due_dt is not None else now_dt.astimezone(eff_tz)
        anchor_naive = anchor.replace(tzinfo=None)
        if completed_at is not None and not skipped:
            cutoff_naive = max(anchor_naive, now_dt.astimezone(eff_tz).replace(tzinfo=None))
        else:
            cutoff_naive = anchor_naive
        try:
            rule = rrulestr(rule_body, dtstart=anchor_naive)
            next_naive = rule.after(cutoff_naive, inc=False)
        except (ValueError, TypeError) as exc:
            raise InvalidRRuleError(f"Invalid RRULE: {task.rrule!r}") from exc

    if next_naive is None:
        return (None, None)

    next_due = _attach_tz(next_naive, eff_tz)
    next_end_iso: Optional[str] = None
    if duration is not None:
        next_end = _attach_tz(next_naive + duration, eff_tz)
        next_end_iso = next_end.isoformat()

    return (next_due.isoformat(), next_end_iso)


def expand_occurrences(
    task: Task,
    count: int = 1,
    tz: Optional[tzinfo] = None,
) -> list[tuple[datetime, Optional[datetime]]]:
    """Return up to ``count`` scheduled ``(start_dt, end_dt)`` occurrences for a task.

    Always returns ``[(due_dt, end_dt)]`` as the first entry when ``task.due_at`` is
    set and parseable. Additional occurrences (up to ``30`` total) are expanded only
    when ``count > 1``, ``task.rrule`` is present, and ``task.recurrence_mode == "calendar"``.
    Wall-clock duration ``end_dt - due_dt`` is preserved across DST transitions.
    """
    due_dt = _parse_iso_aware(task.due_at)
    if due_dt is None:
        return []
    end_dt = _parse_iso_aware(task.end_at)
    if end_dt is not None and end_dt <= due_dt:
        end_dt = None

    limit = max(1, min(30, int(count)))
    occurrences: list[tuple[datetime, Optional[datetime]]] = [(due_dt, end_dt)]
    if limit <= 1 or not task.rrule or task.recurrence_mode != "calendar":
        return occurrences

    eff_tz = _resolve_effective_tz(due_dt, due_dt, tz)
    anchor_naive = due_dt.astimezone(eff_tz).replace(tzinfo=None)

    duration: Optional[timedelta] = None
    if end_dt is not None:
        end_naive = end_dt.astimezone(eff_tz).replace(tzinfo=None)
        if end_naive > anchor_naive:
            duration = end_naive - anchor_naive

    rule_body = _normalize_rrule(task.rrule)
    try:
        rule = rrulestr(rule_body, dtstart=anchor_naive)
    except (ValueError, TypeError):
        return occurrences

    cursor = anchor_naive
    for _i in range(limit - 1):
        try:
            nxt = rule.after(cursor, inc=False)
        except (ValueError, TypeError):
            break
        if nxt is None:
            break
        nxt_due = _attach_tz(nxt, eff_tz)
        nxt_end = _attach_tz(nxt + duration, eff_tz) if duration is not None else None
        occurrences.append((nxt_due, nxt_end))
        cursor = nxt

    return occurrences


def _log_sort_key(log: HabitLog) -> tuple[int, float, str]:
    dt = _parse_iso_aware(log.occurred_at)
    if dt is not None:
        return (0, dt.timestamp(), log.id)
    return (1, 0.0, log.occurred_at)


def calculate_streaks(
    logs: list[HabitLog], rrule: Optional[str] = None
) -> tuple[int, int]:
    """Calculate ``(streak_current, streak_best)`` from habit completion logs.

    Skipped entries (``skipped=True``) neither increment nor break a streak,
    and missed periods reset ``streak_current`` while preserving ``streak_best``.
    """
    if not logs:
        return (0, 0)

    rule_body: Optional[str] = None
    if rrule:
        try:
            validated = validate_rrule(rrule)
            if validated is not None:
                rule_body = _normalize_rrule(validated)
        except InvalidRRuleError:
            rule_body = None

    ordered = sorted(logs, key=_log_sort_key)
    current = 0
    best = 0
    prev_dt: Optional[datetime] = None

    for entry in ordered:
        curr_dt = _parse_iso_aware(entry.occurred_at)
        if prev_dt is not None and curr_dt is not None:
            missed = False
            if rule_body is not None:
                eff_tz = prev_dt.tzinfo or _local_tz()
                prev_naive = prev_dt.astimezone(eff_tz).replace(tzinfo=None)
                curr_naive = curr_dt.astimezone(eff_tz).replace(tzinfo=None)
                try:
                    rule = rrulestr(rule_body, dtstart=prev_naive)
                    expected_next = rule.after(prev_naive, inc=False)
                    missed_cutoff = (
                        rule.after(expected_next, inc=False)
                        if expected_next is not None
                        else None
                    )
                    if missed_cutoff is not None and curr_naive >= missed_cutoff:
                        missed = True
                except (ValueError, TypeError):
                    if (curr_dt.date() - prev_dt.date()).days > 1:
                        missed = True
            elif (curr_dt.date() - prev_dt.date()).days > 1:
                missed = True
            if missed:
                current = 0

        if curr_dt is not None:
            prev_dt = curr_dt

        if entry.skipped:
            continue
        current += 1
        if current > best:
            best = current
    return (current, best)


def describe_rrule(rrule: Optional[str], mode: str = "calendar") -> str:
    """Return a concise English human-readable description of an RRULE."""
    if not rrule:
        return ""
    params = _parse_rrule_params(rrule)
    freq = params.get("FREQ", "")
    try:
        interval = max(1, int(params.get("INTERVAL", "1")))
    except ValueError:
        interval = 1

    byday = params.get("BYDAY", "")
    bymonthday = params.get("BYMONTHDAY", "")

    desc = ""

    if freq == "DAILY":
        if interval == 1:
            desc = _("Every day")
        else:
            desc = ngettext("Every {n} day", "Every {n} days", interval).format(n=interval)

    elif freq == "WEEKLY":
        days = [d.strip() for d in byday.split(",") if d.strip()] if byday else []
        if set(days) == {"MO", "TU", "WE", "TH", "FR"} and interval == 1:
            desc = _("Every weekday")
        elif set(days) == {"SA", "SU"} and interval == 1:
            desc = _("Every weekend")
        elif not days:
            if interval == 1:
                desc = _("Every week")
            else:
                desc = ngettext("Every {n} week", "Every {n} weeks", interval).format(n=interval)
        elif len(days) == 1 and days[0] in _DAY_NAMES:
            day_label = _(_DAY_NAMES[days[0]])
            if interval == 1:
                desc = _("Every {day}").format(day=day_label)
            else:
                desc = _("Every {n} weeks on {day}").format(n=interval, day=day_label)
        else:
            formatted = ", ".join(_(_DAY_SHORT[d]) if d in _DAY_SHORT else d for d in days)
            if interval == 1:
                desc = _("Every {days}").format(days=formatted)
            else:
                desc = _("Every {n} weeks on {days}").format(n=interval, days=formatted)

    elif freq == "MONTHLY":
        if byday and byday[-2:] in _DAY_NAMES and len(byday) > 2:
            ord_str = byday[:-2]
            day_code = byday[-2:]
            try:
                ord_num = int(ord_str)
                ord_word = _(_ORD_LABELS[ord_num]) if ord_num in _ORD_LABELS else _ordinal(ord_num)
            except ValueError:
                ord_word = ord_str.lower()
            day_label = _(_DAY_NAMES[day_code])
            if interval == 1:
                desc = _("Every {ord} {day}").format(ord=ord_word, day=day_label)
            else:
                desc = _("Every {n} months on the {ord} {day}").format(
                    n=interval, ord=ord_word, day=day_label
                )
        elif bymonthday:
            try:
                dom = int(bymonthday)
                dom_label = _ordinal(dom)
            except ValueError:
                dom_label = bymonthday
            if interval == 1:
                desc = _("Every {day}").format(day=dom_label)
            else:
                desc = _("Every {n} months on the {day}").format(n=interval, day=dom_label)
        else:
            if interval == 1:
                desc = _("Every month")
            else:
                desc = ngettext("Every {n} month", "Every {n} months", interval).format(n=interval)

    elif freq == "YEARLY":
        if interval == 1:
            desc = _("Every year")
        else:
            desc = ngettext("Every {n} year", "Every {n} years", interval).format(n=interval)

    elif freq == "HOURLY":
        if interval == 1:
            desc = _("Every hour")
        else:
            desc = ngettext("Every {n} hour", "Every {n} hours", interval).format(n=interval)

    elif freq == "MINUTELY":
        if interval == 1:
            desc = _("Every minute")
        else:
            desc = ngettext("Every {n} minute", "Every {n} minutes", interval).format(n=interval)

    else:
        desc = _normalize_rrule(rrule)

    if mode == "completion":
        return _("{desc} after completion").format(desc=desc)
    return desc
