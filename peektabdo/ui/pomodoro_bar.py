"""Compact bottom Pomodoro status bar with live countdown.

Author: AtomicDonuts
"""

from __future__ import annotations

from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk, Pango  # type: ignore

from ..i18n import _


class PomodoroBar(Gtk.Box):
    """Displays active/paused Pomodoro phase, timer countdown, and controls."""

    def __init__(
        self,
        *,
        on_pause: Callable[[], None],
        on_resume: Callable[[], None],
        on_skip: Callable[[], None],
        on_stop: Callable[[], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.add_css_class("edge-pomodoro-bar")
        self.set_visible(False)

        self._on_pause = on_pause
        self._on_resume = on_resume
        self._on_skip = on_skip
        self._on_stop = on_stop

        self._phase = "idle"
        self._paused = False
        self._remaining_sec = 0
        self._tick_source: Optional[int] = None

        self._icon = Gtk.Image.new_from_icon_name("alarm-symbolic")
        self.append(self._icon)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        text_box.set_hexpand(True)

        self._phase_label = Gtk.Label(xalign=0.0)
        self._phase_label.add_css_class("caption-heading")
        text_box.append(self._phase_label)

        self._task_label = Gtk.Label(xalign=0.0)
        self._task_label.add_css_class("caption")
        self._task_label.add_css_class("dim-label")
        self._task_label.set_ellipsize(Pango.EllipsizeMode.END)
        text_box.append(self._task_label)

        self.append(text_box)

        self._time_label = Gtk.Label(label="00:00")
        self._time_label.add_css_class("edge-pomodoro-time")
        self.append(self._time_label)

        self._toggle_btn = Gtk.Button.new_from_icon_name("media-playback-pause-symbolic")
        self._toggle_btn.add_css_class("flat")
        self._toggle_btn.add_css_class("circular")
        self._toggle_btn.set_tooltip_text(_("Pause timer"))
        self._toggle_btn.connect("clicked", self._on_toggle_clicked)
        self.append(self._toggle_btn)

        skip_btn = Gtk.Button.new_from_icon_name("media-skip-forward-symbolic")
        skip_btn.add_css_class("flat")
        skip_btn.add_css_class("circular")
        skip_btn.set_tooltip_text(_("Skip phase"))
        skip_btn.connect("clicked", lambda _b: self._on_skip())
        self.append(skip_btn)

        stop_btn = Gtk.Button.new_from_icon_name("media-playback-stop-symbolic")
        stop_btn.add_css_class("flat")
        stop_btn.add_css_class("circular")
        stop_btn.set_tooltip_text(_("Stop timer"))
        stop_btn.connect("clicked", lambda _b: self._on_stop())
        self.append(stop_btn)

        self.connect("destroy", self._on_destroy)

    def _on_destroy(self, *_args: Any) -> None:
        self._stop_tick()

    def _stop_tick(self) -> None:
        if self._tick_source is not None:
            GLib.source_remove(self._tick_source)
            self._tick_source = None

    def _start_tick(self) -> None:
        self._stop_tick()
        self._tick_source = GLib.timeout_add_seconds(1, self._on_tick)

    def _on_tick(self) -> bool:
        if self._phase == "idle" or self._paused:
            self._tick_source = None
            return False
        if self._remaining_sec > 0:
            self._remaining_sec -= 1
        self._update_time_label()
        return True

    def _on_toggle_clicked(self, *_args: Any) -> None:
        if self._paused:
            self._on_resume()
        else:
            self._on_pause()

    def _phase_display_name(self, phase: str) -> str:
        if phase == "work":
            return _("Focus")
        if phase == "short_break":
            return _("Short Break")
        if phase == "long_break":
            return _("Long Break")
        return _("Idle")

    def _update_time_label(self) -> None:
        mins, secs = divmod(max(0, int(self._remaining_sec)), 60)
        self._time_label.set_label(f"{mins:02d}:{secs:02d}")

    def update_state(self, status: dict[str, Any], task_title: str = "") -> None:
        """Apply a Pomodoro status snapshot from the daemon."""
        self._phase = str(status.get("phase") or "idle")
        self._paused = bool(status.get("paused", False))
        self._remaining_sec = max(0, int(status.get("remaining_sec") or 0))

        if self._phase == "idle":
            self._stop_tick()
            self.set_visible(False)
            return

        self.set_visible(True)
        cycle = int(status.get("cycle") or 0)
        cycles_total = max(1, int(status.get("cycles_before_long") or 4))
        display_cycle = (
            min(cycle + 1, cycles_total)
            if self._phase == "work"
            else min(max(cycle, 1), cycles_total)
        )
        phase_text = self._phase_display_name(self._phase)
        if self._paused:
            phase_text = _("{phase} (Paused)").format(phase=phase_text)
        self._phase_label.set_label(f"{phase_text} · {display_cycle}/{cycles_total}")

        if task_title:
            self._task_label.set_label(task_title)
            self._task_label.set_visible(True)
        else:
            self._task_label.set_label("")
            self._task_label.set_visible(False)

        if self._paused:
            self._toggle_btn.set_icon_name("media-playback-start-symbolic")
            self._toggle_btn.set_tooltip_text(_("Resume timer"))
            self._stop_tick()
        else:
            self._toggle_btn.set_icon_name("media-playback-pause-symbolic")
            self._toggle_btn.set_tooltip_text(_("Pause timer"))
            self._start_tick()

        self._update_time_label()

    @property
    def is_active(self) -> bool:
        return self._phase != "idle"
