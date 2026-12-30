"""Pomodoro focus timer engine with DB session persistence."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Callable, Optional

from .api.schema import EVENT_POMODORO_CHANGED
from .db import Database
from .i18n import _
from .models import PomodoroSession, utc_now_iso

PHASE_IDLE = "idle"
PHASE_WORK = "work"
PHASE_SHORT_BREAK = "short_break"
PHASE_LONG_BREAK = "long_break"

ConfigGetter = Callable[[], dict[str, Any]]
EventCallback = Callable[[str, dict[str, Any]], None]
ClockFn = Callable[[], float | int | datetime]


def _clock_to_seconds(value: float | int | datetime) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    return float(value)


class PomodoroEngine:
    """State machine managing work, short break, and long break focus phases."""

    def __init__(
        self,
        db: Database,
        config_getter: ConfigGetter,
        on_event: Optional[EventCallback] = None,
        notifier: Any = None,
        clock: Optional[ClockFn] = None,
    ) -> None:
        self.db = db
        self.config_getter = config_getter
        self.on_event = on_event
        self.notifier = notifier
        self._clock: ClockFn = clock or time.monotonic
        self._lock = threading.RLock()

        self.phase: str = PHASE_IDLE
        self.paused: bool = False
        self.task_id: Optional[str] = None
        self.cycle: int = 0
        self.duration_sec: int = 0
        self.remaining_sec: float = 0.0
        self._last_tick_ts: Optional[float] = None
        self._started_at_iso: Optional[str] = None

    def _now(self) -> float:
        return _clock_to_seconds(self._clock())

    def _pomo_cfg(self) -> dict[str, Any]:
        cfg = self.config_getter() if self.config_getter is not None else {}
        pomo = cfg.get("pomodoro") if isinstance(cfg, dict) else None
        pomo = pomo if isinstance(pomo, dict) else {}
        return {
            "work_min": max(1, int(pomo.get("work_min", 25))),
            "short_break_min": max(1, int(pomo.get("short_break_min", 5))),
            "long_break_min": max(1, int(pomo.get("long_break_min", 15))),
            "cycles_before_long": max(1, int(pomo.get("cycles_before_long", 4))),
        }

    def _phase_duration_sec(self, phase: str) -> int:
        pcfg = self._pomo_cfg()
        if phase == PHASE_WORK:
            return pcfg["work_min"] * 60
        if phase == PHASE_SHORT_BREAK:
            return pcfg["short_break_min"] * 60
        if phase == PHASE_LONG_BREAK:
            return pcfg["long_break_min"] * 60
        return 0

    def _current_remaining(self) -> float:
        if self.phase == PHASE_IDLE:
            return 0.0
        if self.paused or self._last_tick_ts is None:
            return max(0.0, self.remaining_sec)
        elapsed = max(0.0, self._now() - self._last_tick_ts)
        return max(0.0, self.remaining_sec - elapsed)

    def _emit_status(self) -> dict[str, Any]:
        st = self.status()
        if self.on_event is not None:
            self.on_event(EVENT_POMODORO_CHANGED, st)
        return st

    def _notify(self, title: str, body: str) -> None:
        if self.notifier is not None:
            self.notifier.notify_simple(title, body, urgent=False)

    def _enter_phase(self, phase: str, now_ts: float) -> None:
        self.phase = phase
        self.paused = False
        self.duration_sec = self._phase_duration_sec(phase)
        self.remaining_sec = float(self.duration_sec)
        self._last_tick_ts = now_ts if phase != PHASE_IDLE else None
        self._started_at_iso = utc_now_iso() if phase != PHASE_IDLE else None

    def start(self, task_id: Optional[str] = None) -> dict[str, Any]:
        """Start a new Pomodoro work session."""
        with self._lock:
            now_ts = self._now()
            self.task_id = task_id
            self._enter_phase(PHASE_WORK, now_ts)
            st = self._status_unlocked()
        if self.on_event is not None:
            self.on_event(EVENT_POMODORO_CHANGED, st)
        return st

    def pause(self) -> dict[str, Any]:
        """Pause the currently running phase."""
        with self._lock:
            if self.phase == PHASE_IDLE or self.paused:
                return self._status_unlocked()
            self.remaining_sec = self._current_remaining()
            self.paused = True
            self._last_tick_ts = None
            st = self._status_unlocked()
        if self.on_event is not None:
            self.on_event(EVENT_POMODORO_CHANGED, st)
        return st

    def resume(self) -> dict[str, Any]:
        """Resume a paused phase."""
        with self._lock:
            if self.phase == PHASE_IDLE or not self.paused:
                return self._status_unlocked()
            self.paused = False
            self._last_tick_ts = self._now()
            st = self._status_unlocked()
        if self.on_event is not None:
            self.on_event(EVENT_POMODORO_CHANGED, st)
        return st

    def stop(self, record_partial: bool = False) -> dict[str, Any]:
        """Stop the timer and return to idle, optionally logging partial work."""
        session_to_record: Optional[PomodoroSession] = None
        with self._lock:
            if self.phase == PHASE_WORK and record_partial:
                elapsed = max(0, int(round(self.duration_sec - self._current_remaining())))
                if elapsed > 0:
                    session_to_record = PomodoroSession(
                        task_id=self.task_id,
                        phase=PHASE_WORK,
                        duration_sec=elapsed,
                        completed=False,
                        started_at=self._started_at_iso or utc_now_iso(),
                        ended_at=utc_now_iso(),
                    )
            self.phase = PHASE_IDLE
            self.paused = False
            self.task_id = None
            self.cycle = 0
            self.duration_sec = 0
            self.remaining_sec = 0.0
            self._last_tick_ts = None
            self._started_at_iso = None
            st = self._status_unlocked()
        if session_to_record is not None:
            self.db.record_pomodoro_session(session_to_record)
        if self.on_event is not None:
            self.on_event(EVENT_POMODORO_CHANGED, st)
        return st

    def skip_phase(self) -> dict[str, Any]:
        """Skip the current phase without recording a completed session."""
        with self._lock:
            if self.phase == PHASE_IDLE:
                return self._status_unlocked()
            now_ts = self._now()
            if self.phase == PHASE_WORK:
                self._enter_phase(PHASE_SHORT_BREAK, now_ts)
            else:
                if self.phase == PHASE_LONG_BREAK:
                    self.cycle = 0
                self._enter_phase(PHASE_WORK, now_ts)
            st = self._status_unlocked()
        if self.on_event is not None:
            self.on_event(EVENT_POMODORO_CHANGED, st)
        return st

    def tick(self) -> dict[str, Any]:
        """Advance timer state based on elapsed time and handle phase completion."""
        session_to_record: Optional[PomodoroSession] = None
        notify_msg: Optional[tuple[str, str]] = None
        with self._lock:
            if self.phase == PHASE_IDLE or self.paused or self._last_tick_ts is None:
                return self._status_unlocked()

            now_ts = self._now()
            elapsed = max(0.0, now_ts - self._last_tick_ts)
            self._last_tick_ts = now_ts
            self.remaining_sec -= elapsed

            if self.remaining_sec > 0.0:
                return self._status_unlocked()

            pcfg = self._pomo_cfg()
            if self.phase == PHASE_WORK:
                session_to_record = PomodoroSession(
                    task_id=self.task_id,
                    phase=PHASE_WORK,
                    duration_sec=self.duration_sec,
                    completed=True,
                    started_at=self._started_at_iso or utc_now_iso(),
                    ended_at=utc_now_iso(),
                )
                self.cycle += 1
                if self.cycle >= pcfg["cycles_before_long"]:
                    self._enter_phase(PHASE_LONG_BREAK, now_ts)
                    notify_msg = (
                        _("Pomodoro complete"),
                        _("Great focus! Time for a long break."),
                    )
                else:
                    self._enter_phase(PHASE_SHORT_BREAK, now_ts)
                    notify_msg = (
                        _("Pomodoro complete"),
                        _("Focus session finished. Time for a short break."),
                    )
            else:
                if self.phase == PHASE_LONG_BREAK:
                    self.cycle = 0
                self._enter_phase(PHASE_WORK, now_ts)
                notify_msg = (
                    _("Break is over"),
                    _("Ready to start your next focus session."),
                )
            st = self._status_unlocked()
        if session_to_record is not None:
            self.db.record_pomodoro_session(session_to_record)
        if notify_msg is not None:
            self._notify(notify_msg[0], notify_msg[1])
        if self.on_event is not None:
            self.on_event(EVENT_POMODORO_CHANGED, st)
        return st

    def _status_unlocked(self) -> dict[str, Any]:
        pcfg = self._pomo_cfg()
        return {
            "phase": self.phase,
            "paused": self.paused,
            "task_id": self.task_id,
            "cycle": self.cycle,
            "cycles_before_long": pcfg["cycles_before_long"],
            "duration_sec": int(self.duration_sec),
            "remaining_sec": max(0, int(round(self._current_remaining()))),
            "running": self.phase != PHASE_IDLE and not self.paused,
            "started_at": self._started_at_iso,
        }

    def status(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the timer state."""
        with self._lock:
            return self._status_unlocked()
