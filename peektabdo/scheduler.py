"""Reminder scheduler with Nag mode, snooze helpers, and daily maintenance."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Optional

from dateutil.tz import tzlocal

from .api.schema import EVENT_REMINDER_TRIGGERED
from .config import normalize_snooze_spec
from .db import Database, _parse_iso, clamp_nag_interval_min, clamp_remind_offset_min

_log = logging.getLogger(__name__)

ConfigGetter = Callable[[], dict[str, Any]]
EventCallback = Callable[[str, dict[str, Any]], None]
ClockFn = Callable[[], datetime]


def _ensure_aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def compute_snooze_until(action_or_spec: str, now: datetime) -> datetime:
    """Compute target snooze timestamp from an action key, shorthand, or ISO-8601 string."""
    ref = _ensure_aware(now)
    spec = (action_or_spec or "").strip()
    norm = normalize_snooze_spec(spec)
    if norm == "tomorrow":
        if now.tzinfo is None or (isinstance(now.tzinfo, timezone) and now.tzinfo != timezone.utc):
            local_tz = tzlocal()
            local_ref = ref.astimezone(local_tz)
            next_day = local_ref.date() + timedelta(days=1)
            return datetime.combine(next_day, time(hour=9, minute=0, second=0), tzinfo=local_tz)
        next_day = ref.date() + timedelta(days=1)
        return datetime.combine(next_day, time(hour=9, minute=0, second=0), tzinfo=ref.tzinfo)
    if norm == "tonight":
        if now.tzinfo is None or (isinstance(now.tzinfo, timezone) and now.tzinfo != timezone.utc):
            local_tz = tzlocal()
            local_ref = ref.astimezone(local_tz)
            candidate = datetime.combine(local_ref.date(), time(hour=18, minute=0, second=0), tzinfo=local_tz)
            if candidate <= local_ref:
                candidate = datetime.combine(
                    local_ref.date() + timedelta(days=1),
                    time(hour=18, minute=0, second=0),
                    tzinfo=local_tz,
                )
            return candidate
        candidate = datetime.combine(ref.date(), time(hour=18, minute=0, second=0), tzinfo=ref.tzinfo)
        if candidate <= ref:
            candidate = datetime.combine(
                ref.date() + timedelta(days=1),
                time(hour=18, minute=0, second=0),
                tzinfo=ref.tzinfo,
            )
        return candidate
    if norm is not None:
        if norm.endswith("m"):
            return ref + timedelta(minutes=int(norm[:-1]))
        if norm.endswith("h"):
            return ref + timedelta(hours=int(norm[:-1]))
        if norm.endswith("d"):
            return ref + timedelta(days=int(norm[:-1]))

    parsed = _parse_iso(spec)
    if parsed is None:
        raise ValueError(f"Unsupported snooze specification: {action_or_spec!r}")
    return parsed


class Scheduler:
    """Periodic reminder, nag-mode, trash purge, and backup scheduler."""

    def __init__(
        self,
        db: Database,
        config_getter: ConfigGetter,
        notifier: Any,
        on_event: Optional[EventCallback] = None,
        clock: Optional[ClockFn] = None,
    ) -> None:
        self.db = db
        self.config_getter = config_getter
        self.notifier = notifier
        self.on_event = on_event
        self._clock: ClockFn = clock or (lambda: datetime.now(timezone.utc))
        self._last_maintenance_date: Optional[date] = None

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(event_type, payload)

    def _get_config(self) -> dict[str, Any]:
        return self.config_getter() if self.config_getter is not None else {}

    def tick(self) -> dict[str, Any]:
        """Run a single synchronous reminder and daily maintenance cycle."""
        now = _ensure_aware(self._clock())
        now_iso = now.replace(microsecond=0).isoformat()
        cfg = self._get_config()
        notif_cfg = cfg.get("notifications") if isinstance(cfg.get("notifications"), dict) else {}
        snooze_presets = notif_cfg.get("snooze_presets")
        nag_resume = bool(notif_cfg.get("nag_resume_after_snooze", True))
        notify_kwargs: dict[str, Any] = (
            {"snooze_presets": snooze_presets} if snooze_presets is not None else {}
        )

        notified: list[str] = []
        nagged: list[str] = []

        tasks = self.db.list_tasks()
        for task in tasks:
            if task.status != "active" or not task.due_at:
                continue

            try:
                due_dt = _parse_iso(task.due_at)
                if due_dt is None:
                    continue

                remind_min = clamp_remind_offset_min(task.remind_offset_min)
                trigger_at = due_dt - timedelta(minutes=remind_min)
                snoozed_dt = _parse_iso(task.snoozed_until)
                if snoozed_dt is not None and now < snoozed_dt:
                    continue

                if now < trigger_at:
                    continue

                last_dt = _parse_iso(task.last_notified_at)
                snooze_expired = (
                    snoozed_dt is not None
                    and now >= snoozed_dt
                    and (last_dt is None or last_dt < snoozed_dt)
                )

                if last_dt is None or snooze_expired:
                    resume_nag = bool(task.nag_enabled) and (not snooze_expired or nag_resume)
                    urgent = resume_nag
                    reason = "nag" if resume_nag else "due"
                    if self.notifier is not None:
                        self.notifier.notify_task(task, urgent=urgent, reason=reason, **notify_kwargs)
                    updates: dict[str, Any] = {"last_notified_at": now_iso}
                    if snooze_expired:
                        updates["snoozed_until"] = None
                        if task.nag_enabled and not nag_resume:
                            updates["nag_enabled"] = False
                    self.db.update_task(task.id, **updates)
                    self._emit(
                        EVENT_REMINDER_TRIGGERED,
                        {
                            "task_id": task.id,
                            "title": task.title,
                            "reason": reason,
                            "urgent": urgent,
                            "triggered_at": now_iso,
                        },
                    )
                    notified.append(task.id)
                elif task.nag_enabled:
                    interval_min = clamp_nag_interval_min(task.nag_interval_min)
                    if now - last_dt >= timedelta(minutes=interval_min):
                        if self.notifier is not None:
                            self.notifier.notify_task(task, urgent=True, reason="nag", **notify_kwargs)
                        self.db.update_task(task.id, last_notified_at=now_iso)
                        self._emit(
                            EVENT_REMINDER_TRIGGERED,
                            {
                                "task_id": task.id,
                                "title": task.title,
                                "reason": "nag",
                                "urgent": True,
                                "triggered_at": now_iso,
                            },
                        )
                        nagged.append(task.id)
            except Exception:
                _log.exception("Scheduler failed processing task %s", task.id)

        maintenance_ran = False
        purged_count = 0
        backup_path: Optional[str] = None
        if self._last_maintenance_date != now.date():
            try:
                retention_days = int(cfg.get("trash_retention_days", 30))
                backup_keep = int(cfg.get("backup_keep_count", 7))
                purged_count = self.db.purge_expired_trash(retention_days, now=now)
                bp = self.db.backup_database(keep=backup_keep)
                backup_path = str(bp)
                self._last_maintenance_date = now.date()
                maintenance_ran = True
            except Exception:
                _log.exception("Scheduler daily maintenance failed")

        return {
            "notified": notified,
            "nagged": nagged,
            "maintenance_ran": maintenance_ran,
            "purged_count": purged_count,
            "backup_path": backup_path,
        }

    async def run(self, stop_event: asyncio.Event, interval_sec: float = 5.0) -> None:
        """Continuously run scheduler ticks until stop_event is set."""
        wait_sec = max(0.1, float(interval_sec))
        while not stop_event.is_set():
            try:
                await asyncio.to_thread(self.tick)
            except Exception:
                _log.exception("Scheduler tick failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                continue
