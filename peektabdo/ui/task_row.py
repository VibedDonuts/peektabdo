"""Task row widget with inline checklist expansion and drag-and-drop reorder.

Author: AtomicDonuts
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gtk, Pango  # type: ignore

from ..i18n import _
from ..recurrence import describe_rrule


def _format_snooze_badge(task: dict[str, Any]) -> str:
    """Return a short snoozed badge string while snoozed_until is in the future."""
    if task.get("status") != "active":
        return ""
    raw = task.get("snoozed_until")
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(str(raw))
    except ValueError:
        return ""
    now = datetime.now().astimezone()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=now.tzinfo)
    else:
        dt = dt.astimezone(now.tzinfo)
    if dt <= now:
        return ""
    today = now.date()
    if dt.date() == today:
        return f"💤 {dt.strftime('%H:%M')}"
    if (dt.date() - today).days == 1:
        return f"💤 {_('Tom')} {dt.strftime('%H:%M')}"
    return f"💤 {dt.strftime('%b %d %H:%M')}"


def _format_due_badge(task: dict[str, Any]) -> tuple[str, bool]:
    """Return ``(badge_text, is_overdue)`` for a task due date."""
    due = task.get("due_at")
    if not due:
        return ("", False)
    try:
        dt = datetime.fromisoformat(str(due))
    except ValueError:
        return (str(due), False)
    all_day = bool(task.get("all_day"))
    if not all_day and dt.tzinfo is not None:
        dt = dt.astimezone()
    now = datetime.now().astimezone()
    if all_day:
        today = now.date()
        due_date = dt.date()
        is_overdue = task.get("status") == "active" and due_date < today
    else:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=now.tzinfo)
        today = now.date()
        due_date = dt.date()
        is_overdue = task.get("status") == "active" and dt < now
    if due_date == today:
        label = _("Today") if all_day else dt.strftime("%H:%M")
    elif (due_date - today).days == 1:
        label = _("Tomorrow") if all_day else f"{_('Tom')} {dt.strftime('%H:%M')}"
    else:
        fmt = "%b %d" if all_day else "%b %d %H:%M"
        label = dt.strftime(fmt)
    return (label, is_overdue)


class TaskRow(Gtk.Box):
    """Adwaita-styled interactive task card with inline checklist & DnD."""

    def __init__(
        self,
        task: dict[str, Any],
        *,
        is_trash: bool = False,
        places_by_id: Optional[dict[str, dict[str, Any]]] = None,
        on_toggle_complete: Callable[[dict[str, Any], bool], None],
        on_open_editor: Callable[[dict[str, Any]], None],
        on_toggle_checklist: Callable[[dict[str, Any], dict[str, Any], bool], None],
        on_start_pomodoro: Callable[[dict[str, Any]], None],
        on_restore: Callable[[dict[str, Any]], None],
        on_delete_permanent: Callable[[dict[str, Any]], None],
        on_reorder_drop: Callable[[str, str], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add_css_class("edge-task-row")
        self.task = task
        self.task_id = str(task.get("id") or "")
        self._is_trash = is_trash
        self._places_by_id = places_by_id or {}
        self._on_toggle_complete = on_toggle_complete
        self._on_open_editor = on_open_editor
        self._on_toggle_checklist = on_toggle_checklist
        self._on_start_pomodoro = on_start_pomodoro
        self._on_restore = on_restore
        self._on_delete_permanent = on_delete_permanent
        self._on_reorder_drop = on_reorder_drop
        self._updating_check = False
        self._dragging = False
        self._click: Optional[Gtk.GestureClick] = None

        self._build_ui()

    def _build_ui(self) -> None:
        main_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        # Priority accent bar
        prio = int(self.task.get("priority") or 0)
        prio_bar = Gtk.Box()
        prio_bar.add_css_class("edge-priority-bar")
        if prio in (1, 2, 3):
            prio_bar.add_css_class(f"p{prio}")
        main_row.append(prio_bar)

        # Drag handle & completion checkbox (hidden in Trash view)
        if not self._is_trash:
            grip = Gtk.Image.new_from_icon_name("list-drag-handle-symbolic")
            grip.set_pixel_size(14)
            grip.add_css_class("dim-label")
            grip.add_css_class("edge-drag-handle")
            grip.set_valign(Gtk.Align.CENTER)
            grip.set_tooltip_text(_("Drag vertically to reorder"))
            main_row.append(grip)

            check = Gtk.CheckButton()
            check.set_valign(Gtk.Align.START)
            check.set_margin_top(2)
            self._updating_check = True
            check.set_active(self.task.get("status") == "completed")
            self._updating_check = False
            check.connect("toggled", self._on_check_toggled)
            main_row.append(check)

        # Center clickable content
        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        content_box.set_hexpand(True)

        title_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        if self.task.get("pinned"):
            pin_icon = Gtk.Image.new_from_icon_name("view-pin-symbolic")
            pin_icon.set_pixel_size(12)
            pin_icon.add_css_class("dim-label")
            title_line.append(pin_icon)

        title_lbl = Gtk.Label(label=str(self.task.get("title") or ""), xalign=0.0)
        title_lbl.add_css_class("edge-task-title")
        title_lbl.set_hexpand(True)
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        if self.task.get("status") == "completed":
            title_lbl.add_css_class("completed")
        title_line.append(title_lbl)
        content_box.append(title_line)

        # 1-line description snippet when non-empty
        desc = str(self.task.get("description") or "").strip()
        if desc:
            snippet = " ".join(desc.splitlines())
            desc_lbl = Gtk.Label(label=snippet, xalign=0.0)
            desc_lbl.add_css_class("edge-task-desc")
            desc_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            desc_lbl.set_max_width_chars(46)
            content_box.append(desc_lbl)

        # Badges flow box
        badges = self._build_badges()
        if badges is not None:
            content_box.append(badges)

        # Click on content area opens TaskEditor
        self._click = Gtk.GestureClick.new()
        self._click.set_button(1)
        self._click.connect("released", self._on_content_click_released)
        content_box.add_controller(self._click)

        main_row.append(content_box)

        # Trailing action buttons
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        actions.set_valign(Gtk.Align.START)

        if self._is_trash:
            restore_btn = Gtk.Button.new_from_icon_name("edit-undo-symbolic")
            restore_btn.add_css_class("flat")
            restore_btn.add_css_class("circular")
            restore_btn.set_tooltip_text(_("Restore task"))
            restore_btn.connect("clicked", lambda _b: self._on_restore(self.task))
            actions.append(restore_btn)

            del_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
            del_btn.add_css_class("flat")
            del_btn.add_css_class("circular")
            del_btn.add_css_class("destructive-action")
            del_btn.set_tooltip_text(_("Delete permanently"))
            del_btn.connect("clicked", lambda _b: self._on_delete_permanent(self.task))
            actions.append(del_btn)
        else:
            checklist = self.task.get("checklist") or []
            self._checklist_revealer: Optional[Gtk.Revealer] = None
            if checklist:
                expand_btn = Gtk.Button.new_from_icon_name("pan-down-symbolic")
                expand_btn.add_css_class("flat")
                expand_btn.add_css_class("circular")
                expand_btn.set_tooltip_text(_("Toggle checklist"))
                expand_btn.connect("clicked", self._on_toggle_expand_checklist, expand_btn)
                actions.append(expand_btn)

            pomo_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic")
            pomo_btn.add_css_class("flat")
            pomo_btn.add_css_class("circular")
            pomo_btn.set_tooltip_text(_("Start Pomodoro timer"))
            pomo_btn.connect("clicked", lambda _b: self._on_start_pomodoro(self.task))
            actions.append(pomo_btn)

        main_row.append(actions)
        self.append(main_row)

        # Inline expandable checklist with progress bar
        checklist = self.task.get("checklist") or []
        if checklist and not self._is_trash:
            done_count = sum(1 for item in checklist if item.get("checked"))
            total_count = len(checklist)

            prog_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            prog_row.set_margin_top(4)
            prog_row.set_margin_start(32)

            pbar = Gtk.ProgressBar()
            pbar.add_css_class("edge-mini-progress")
            pbar.set_fraction(done_count / total_count if total_count else 0.0)
            pbar.set_hexpand(True)
            pbar.set_valign(Gtk.Align.CENTER)
            prog_row.append(pbar)

            count_lbl = Gtk.Label(label=f"{done_count}/{total_count}")
            count_lbl.add_css_class("caption")
            count_lbl.add_css_class("dim-label")
            prog_row.append(count_lbl)
            self.append(prog_row)

            revealer = Gtk.Revealer()
            revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
            revealer.set_reveal_child(False)

            cl_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            cl_box.add_css_class("edge-checklist-inline")
            cl_box.set_margin_start(32)

            for item in checklist:
                cb = Gtk.CheckButton(label=str(item.get("text") or ""))
                cb.set_active(bool(item.get("checked")))
                cb.connect(
                    "toggled",
                    lambda btn, it=item: self._on_toggle_checklist(
                        self.task, it, bool(btn.get_active())
                    ),
                )
                cl_box.append(cb)

            revealer.set_child(cl_box)
            self.append(revealer)
            self._checklist_revealer = revealer

    def _build_badges(self) -> Optional[Gtk.FlowBox]:
        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_column_spacing(4)
        flow.set_row_spacing(3)
        flow.set_max_children_per_line(8)
        has_any = False

        def add_badge(text: str, css_extra: str = "") -> None:
            nonlocal has_any
            lbl = Gtk.Label(label=text)
            lbl.add_css_class("edge-badge")
            if css_extra:
                lbl.add_css_class(css_extra)
            flow.append(lbl)
            has_any = True

        due_text, overdue = _format_due_badge(self.task)
        if due_text:
            add_badge(due_text, "overdue" if overdue else "")

        snooze_text = _format_snooze_badge(self.task)
        if snooze_text:
            add_badge(snooze_text, "snoozed")

        rrule = self.task.get("rrule")
        if rrule:
            desc = describe_rrule(rrule, str(self.task.get("recurrence_mode") or "calendar"))
            if desc:
                add_badge(f"↻ {desc}")

        if self.task.get("is_habit") or int(self.task.get("streak_current") or 0) > 0:
            streak = int(self.task.get("streak_current") or 0)
            add_badge(f"🔥 {streak}", "streak")

        place_id = self.task.get("place_id")
        if place_id:
            place = self._places_by_id.get(str(place_id))
            place_name = str(place.get("name")) if place else _("Place")
            add_badge(f"@{place_name}", "place")

        if self.task.get("nag_enabled"):
            add_badge(_("Nag"), "nag")

        atts = self.task.get("attachments") or []
        if atts:
            add_badge(f"📎 {len(atts)}")

        tags = self.task.get("tags") or []
        for tag in tags[:3]:
            tname = tag.get("name") if isinstance(tag, dict) else str(tag)
            if tname:
                add_badge(f"#{tname}")

        if self._is_trash:
            reason = self.task.get("trashed_reason")
            add_badge(_("Completed") if reason == "completed" else _("Deleted"))

        return flow if has_any else None

    def _on_check_toggled(self, btn: Gtk.CheckButton) -> None:
        if self._updating_check:
            return
        self._on_toggle_complete(self.task, bool(btn.get_active()))

    def _on_toggle_expand_checklist(self, _btn: Gtk.Button, icon_btn: Gtk.Button) -> None:
        if self._checklist_revealer is None:
            return
        revealed = not self._checklist_revealer.get_reveal_child()
        self._checklist_revealer.set_reveal_child(revealed)
        icon_btn.set_icon_name("pan-up-symbolic" if revealed else "pan-down-symbolic")

    def _on_content_click_released(self, *_args: Any) -> None:
        if not self._dragging:
            self._on_open_editor(self.task)

    def cancel_click(self) -> None:
        self._dragging = True
        if self._click is not None:
            self._click.set_state(Gtk.EventSequenceState.DENIED)

    def set_dragging(self, active: bool) -> None:
        self._dragging = bool(active)
        if active:
            self.add_css_class("dragging")
        else:
            self.remove_css_class("dragging")

    def set_drop_target(self, active: bool) -> None:
        if active:
            self.add_css_class("drop-target")
        else:
            self.remove_css_class("drop-target")
