"""Slide-in Task Editor view with description URL chips, checklist, recurrence, and attachments.

Author: AtomicDonuts
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse
from urllib.request import url2pathname

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # type: ignore

from ..app_meta import LAYER_SHELL_SO
from ..i18n import _
from ..recurrence import InvalidRRuleError, validate_rrule
from .client import ApiClient

_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)

_RRULE_PRESETS: list[tuple[str, str]] = [
    (_("None"), ""),
    (_("Daily"), "RRULE:FREQ=DAILY"),
    (_("Weekdays"), "RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"),
    (_("Weekly"), "RRULE:FREQ=WEEKLY"),
    (_("Monthly"), "RRULE:FREQ=MONTHLY"),
    (_("Yearly"), "RRULE:FREQ=YEARLY"),
    (_("Custom RRULE"), "__custom__"),
]

_PRIORITIES = [_("None"), _("Low"), _("Medium"), _("High")]
_REC_MODES = [("calendar", _("On calendar schedule")), ("completion", _("After completion"))]
_PLACE_TRIGGERS = [("enter", _("On Enter")), ("leave", _("On Leave")), ("both", _("Both"))]
NEW_TASK_DRAFT_ID = "__new__"


_DANGEROUS_SUFFIXES = {
    ".desktop",
    ".sh",
    ".bash",
    ".zsh",
    ".py",
    ".pl",
    ".rb",
    ".appimage",
    ".bin",
    ".run",
    ".exe",
    ".msi",
}


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _build_sanitized_launch_context() -> Gio.AppLaunchContext:
    """Create an AppLaunchContext with libgtk4-layer-shell.so.0 stripped from LD_PRELOAD."""
    ctx = Gio.AppLaunchContext.new()
    ld_preload = os.environ.get("LD_PRELOAD", "")
    if ld_preload:
        layer_base = os.path.basename(LAYER_SHELL_SO)
        parts = [
            p
            for p in ld_preload.split(":")
            if p and p != LAYER_SHELL_SO and os.path.basename(p) != layer_base
        ]
        if parts:
            ctx.setenv("LD_PRELOAD", ":".join(parts))
        else:
            ctx.unsetenv("LD_PRELOAD")
    return ctx


def _is_dangerous_local_file(path: Path) -> bool:
    if path.is_dir():
        return False
    if path.suffix.lower() in _DANGEROUS_SUFFIXES:
        return True
    return os.access(path, os.X_OK)


def _open_uri_safely(
    parent: Optional[Gtk.Window],
    target: str,
    kind: str,
    on_toast: Optional[Callable[[str], None]] = None,
) -> None:
    """Open http/https URLs and safe local files without leaking LD_PRELOAD."""
    del parent
    raw = (target or "").strip()
    if not raw or _has_control_chars(raw):
        if on_toast:
            on_toast(_("Invalid link or path"))
        return

    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    ctx = _build_sanitized_launch_context()

    if kind == "file" or scheme == "file" or raw.startswith("/"):
        if scheme == "file":
            if parsed.netloc.lower() not in ("", "localhost"):
                if on_toast:
                    on_toast(_("Refusing to open non-local file URI"))
                return
            path = Path(url2pathname(parsed.path)).expanduser()
        elif not scheme and raw.startswith("/"):
            path = Path(raw).expanduser()
        else:
            if on_toast:
                on_toast(_("Unsupported file link"))
            return
        if not path.exists():
            if on_toast:
                on_toast(_("File not found"))
            return
        try:
            if _is_dangerous_local_file(path):
                Gio.AppInfo.launch_default_for_uri(path.parent.as_uri(), ctx)
                if on_toast:
                    on_toast(_("Opened containing folder instead of executing file"))
            else:
                Gio.AppInfo.launch_default_for_uri(path.as_uri(), ctx)
        except Exception:
            if on_toast:
                on_toast(_("Failed to open file"))
        return

    if scheme in ("http", "https") and parsed.netloc:
        try:
            Gio.AppInfo.launch_default_for_uri(raw, ctx)
        except Exception:
            if on_toast:
                on_toast(_("Failed to open link"))
        return

    if on_toast:
        on_toast(_("Unsupported link scheme"))


def _split_iso(value: Optional[str], *, all_day: bool = False) -> tuple[str, str]:
    if not value:
        return ("", "")
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return (str(value)[:10], "")
    if not all_day and dt.tzinfo is not None:
        dt = dt.astimezone()
    return (dt.date().isoformat(), dt.strftime("%H:%M"))


def _parse_date_time_inputs(
    date_str: str,
    time_str: str,
    end_time_str: str,
    all_day: bool,
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate and combine date/start/end fields into ISO-8601 strings."""
    ds = date_str.strip()
    ts = time_str.strip()
    ets = end_time_str.strip()
    if not ds:
        if ts or ets:
            return (None, None, _("Enter a due date before setting a time"))
        return (None, None, None)

    try:
        d = date.fromisoformat(ds)
    except ValueError:
        return (None, None, _("Invalid due date (use YYYY-MM-DD)"))

    tz = datetime.now().astimezone().tzinfo
    if all_day:
        due_dt = datetime(d.year, d.month, d.day, 0, 0, tzinfo=tz)
        return (due_dt.isoformat(), None, None)

    if ts:
        try:
            t_start = time.fromisoformat(ts)
        except ValueError:
            return (None, None, _("Invalid start time (use HH:MM)"))
    else:
        t_start = time(0, 0)

    due_dt = datetime(d.year, d.month, d.day, t_start.hour, t_start.minute, t_start.second, tzinfo=tz)
    end_iso: Optional[str] = None
    if ets:
        try:
            t_end = time.fromisoformat(ets)
        except ValueError:
            return (None, None, _("Invalid end time (use HH:MM)"))
        end_dt = datetime(d.year, d.month, d.day, t_end.hour, t_end.minute, t_end.second, tzinfo=tz)
        if end_dt <= due_dt:
            end_dt = end_dt + timedelta(days=1)
        end_iso = end_dt.isoformat()

    return (due_dt.isoformat(), end_iso, None)


class TaskEditor(Gtk.Box):
    """Full-detail slide-in editor page for creating/editing a task."""

    def __init__(
        self,
        client: ApiClient,
        *,
        on_back: Callable[[], None],
        on_saved: Callable[[dict[str, Any]], None],
        on_toast: Callable[[str], None],
        on_start_pomodoro: Callable[[dict[str, Any]], None],
        on_trash_task: Callable[[dict[str, Any]], None],
        on_restore_task: Callable[[dict[str, Any]], None],
        on_delete_permanent: Callable[[dict[str, Any]], None],
        parent_window_getter: Callable[[], Optional[Gtk.Window]],
        on_external_attach: Optional[Callable[[str], None]] = None,
        on_draft_cleared: Optional[Callable[[str], None]] = None,
        on_created: Optional[Callable[[dict[str, Any], bool], None]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._client = client
        self._on_back = on_back
        self._on_saved = on_saved
        self._on_toast = on_toast
        self._on_start_pomodoro = on_start_pomodoro
        self._on_trash_task = on_trash_task
        self._on_restore_task = on_restore_task
        self._on_delete_permanent = on_delete_permanent
        self._get_window = parent_window_getter
        self._on_external_attach = on_external_attach
        self._on_draft_cleared = on_draft_cleared
        self._on_created = on_created

        self._task: dict[str, Any] = {}
        self._lists: list[dict[str, Any]] = []
        self._dropdown_lists: list[dict[str, Any]] = []
        self._tags: list[dict[str, Any]] = []
        self._places: list[dict[str, Any]] = []
        self._selected_tag_names: set[str] = set()
        self._loading = False
        self._updating_checklist = False
        self._create_mode = False
        self._from_quick_add = False

        self._build_ui()

    def _build_ui(self) -> None:
        # Header bar
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.add_css_class("edge-drawer-header")

        back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        back_btn.add_css_class("flat")
        back_btn.set_tooltip_text(_("Back to tasks"))
        back_btn.connect("clicked", lambda _b: self._on_back())
        header.append(back_btn)

        self._hdr_title = Gtk.Label(label=_("Task Details"), xalign=0.0)
        self._hdr_title.add_css_class("edge-drawer-title")
        self._hdr_title.set_hexpand(True)
        header.append(self._hdr_title)

        self._save_btn = Gtk.Button(label=_("Save"))
        self._save_btn.add_css_class("suggested-action")
        self._save_btn.connect("clicked", self._on_save_clicked)
        header.append(self._save_btn)
        hdr_handle = Gtk.WindowHandle()
        hdr_handle.set_child(header)
        self.append(hdr_handle)

        # Scrollable form body
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.add_css_class("edge-editor-box")

        # Title
        self._title_entry = Gtk.Entry()
        self._title_entry.set_placeholder_text(_("Task title"))
        self._title_entry.add_css_class("title-4")
        body.append(self._title_entry)

        # Description + live URL chips
        desc_hdr = Gtk.Label(label=_("Description / Notes"), xalign=0.0)
        desc_hdr.add_css_class("heading")
        body.append(desc_hdr)

        self._desc_view = Gtk.TextView()
        self._desc_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._desc_view.add_css_class("edge-editor-textview")
        self._desc_buffer = self._desc_view.get_buffer()
        self._desc_buffer.connect("changed", self._refresh_url_chips)
        body.append(self._desc_view)

        self._url_chips_box = Gtk.FlowBox()
        self._url_chips_box.set_selection_mode(Gtk.SelectionMode.NONE)
        self._url_chips_box.set_column_spacing(4)
        self._url_chips_box.set_row_spacing(4)
        self._url_chips_box.set_visible(False)
        body.append(self._url_chips_box)

        # Checklist section
        cl_hdr = Gtk.Label(label=_("Checklist"), xalign=0.0)
        cl_hdr.add_css_class("heading")
        body.append(cl_hdr)

        self._checklist_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        body.append(self._checklist_box)

        cl_add_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._cl_entry = Gtk.Entry()
        self._cl_entry.set_placeholder_text(_("Add checklist item..."))
        self._cl_entry.set_hexpand(True)
        self._cl_entry.connect("activate", self._on_add_checklist)
        cl_add_row.append(self._cl_entry)

        cl_add_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        cl_add_btn.set_tooltip_text(_("Add item"))
        cl_add_btn.connect("clicked", self._on_add_checklist)
        cl_add_row.append(cl_add_btn)
        body.append(cl_add_row)

        # Organization group
        org_group = Adw.PreferencesGroup(title=_("Organization"))

        self._list_row = Adw.ComboRow(title=_("List"))
        org_group.add(self._list_row)

        self._prio_row = Adw.ComboRow(title=_("Priority"))
        self._prio_row.set_model(Gtk.StringList.new(_PRIORITIES))
        org_group.add(self._prio_row)

        self._pin_row = Adw.SwitchRow(title=_("Pin to top"))
        org_group.add(self._pin_row)

        body.append(org_group)

        # Tags chips + add
        tag_hdr = Gtk.Label(label=_("Tags"), xalign=0.0)
        tag_hdr.add_css_class("heading")
        body.append(tag_hdr)

        self._tags_flow = Gtk.FlowBox()
        self._tags_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self._tags_flow.set_column_spacing(4)
        self._tags_flow.set_row_spacing(4)
        body.append(self._tags_flow)

        tag_add_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._tag_entry = Gtk.Entry()
        self._tag_entry.set_placeholder_text(_("Add tag name..."))
        self._tag_entry.set_hexpand(True)
        self._tag_entry.connect("activate", self._on_add_tag)
        tag_add_row.append(self._tag_entry)

        tag_add_btn = Gtk.Button(label=_("Add"))
        tag_add_btn.connect("clicked", self._on_add_tag)
        tag_add_row.append(tag_add_btn)
        body.append(tag_add_row)

        # Schedule group
        sched_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Time & Schedule")))

        date_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._due_date_entry = Gtk.Entry()
        self._due_date_entry.set_placeholder_text("YYYY-MM-DD")
        self._due_date_entry.set_hexpand(True)
        date_box.append(self._due_date_entry)

        cal_btn = Gtk.MenuButton()
        cal_btn.set_icon_name("x-office-calendar-symbolic")
        cal_btn.set_tooltip_text(_("Pick due date"))
        cal_pop = Gtk.Popover()
        self._date_picker = Gtk.Calendar()
        self._date_picker.connect("day-selected", self._on_calendar_picked, cal_pop)
        cal_pop.set_child(self._date_picker)
        cal_btn.set_popover(cal_pop)
        date_box.append(cal_btn)

        due_date_row = Adw.ActionRow(title=_("Due date"))
        due_date_row.add_suffix(date_box)
        sched_group.add(due_date_row)

        self._all_day_row = Adw.SwitchRow(title=_("All day"))
        self._all_day_row.connect("notify::active", self._on_all_day_toggled)
        sched_group.add(self._all_day_row)

        self._due_time_entry = Gtk.Entry()
        self._due_time_entry.set_placeholder_text("HH:MM")
        self._due_time_entry.set_width_chars(7)
        self._due_time_row = Adw.ActionRow(title=_("Start time"))
        self._due_time_row.add_suffix(self._due_time_entry)
        sched_group.add(self._due_time_row)

        self._end_time_entry = Gtk.Entry()
        self._end_time_entry.set_placeholder_text("HH:MM")
        self._end_time_entry.set_width_chars(7)
        self._end_time_row = Adw.ActionRow(title=_("End time"))
        self._end_time_row.add_suffix(self._end_time_entry)
        sched_group.add(self._end_time_row)

        self._remind_row = Adw.SpinRow.new_with_range(0, 1440, 5)
        self._remind_row.set_title(_("Reminder offset (min before)"))
        sched_group.add(self._remind_row)

        body.append(sched_group)

        # Recurrence & Habits group
        rec_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Recurrence & Habits")))

        self._rec_preset_row = Adw.ComboRow(title=_("Repeat"))
        self._rec_preset_row.set_model(Gtk.StringList.new([lbl for lbl, _ in _RRULE_PRESETS]))
        self._rec_preset_row.connect("notify::selected", self._on_rec_preset_changed)
        rec_group.add(self._rec_preset_row)

        self._rrule_entry = Adw.EntryRow(title=_("Custom RRULE"))
        self._rrule_entry.set_visible(False)
        rec_group.add(self._rrule_entry)

        self._rec_mode_row = Adw.ComboRow(title=_("Repeat mode"))
        self._rec_mode_row.set_model(Gtk.StringList.new([lbl for _, lbl in _REC_MODES]))
        self._rec_mode_row.connect("notify::selected", self._on_rec_mode_changed)
        rec_group.add(self._rec_mode_row)

        self._cal_occ_row = Adw.SpinRow.new_with_range(1, 30, 1)
        self._cal_occ_row.set_title(_("Occurrences in Calendar"))
        self._cal_occ_row.set_subtitle(
            _("1 = show next occurrence only after completing the current one")
        )
        self._cal_occ_row.set_value(1)
        self._cal_occ_row.set_visible(False)
        rec_group.add(self._cal_occ_row)

        self._habit_row = Adw.SwitchRow(title=_("Track as Habit"))
        rec_group.add(self._habit_row)

        self._streak_row = Adw.ActionRow(title=_("Habit streak"))
        self._skip_btn = Gtk.Button(label=_("Skip occurrence"))
        self._skip_btn.set_valign(Gtk.Align.CENTER)
        self._skip_btn.connect("clicked", self._on_skip_occurrence)
        self._streak_row.add_suffix(self._skip_btn)
        rec_group.add(self._streak_row)

        body.append(rec_group)

        # Nag group
        nag_group = Adw.PreferencesGroup(title=_("Persistent Nag Alerts"))
        self._nag_row = Adw.SwitchRow(title=_("Enable Nag mode"))
        nag_group.add(self._nag_row)

        self._nag_interval_row = Adw.SpinRow.new_with_range(1, 1440, 1)
        self._nag_interval_row.set_title(_("Repeat interval (minutes)"))
        nag_group.add(self._nag_interval_row)
        body.append(nag_group)

        # Place / Wi-Fi group
        place_group = Adw.PreferencesGroup(title=_("Place / Wi-Fi Trigger"))
        self._place_row = Adw.ComboRow(title=_("Place"))
        place_group.add(self._place_row)

        self._place_trigger_row = Adw.ComboRow(title=_("Trigger when"))
        self._place_trigger_row.set_model(Gtk.StringList.new([lbl for _, lbl in _PLACE_TRIGGERS]))
        place_group.add(self._place_trigger_row)
        body.append(place_group)

        # Attachments section
        att_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        att_lbl = Gtk.Label(label=_("Attachments"), xalign=0.0)
        att_lbl.add_css_class("heading")
        att_lbl.set_hexpand(True)
        att_hdr.append(att_lbl)

        add_file_btn = Gtk.Button(label=_("Add File"))
        add_file_btn.add_css_class("flat")
        add_file_btn.connect("clicked", self._on_add_file_attachment)
        att_hdr.append(add_file_btn)

        add_url_btn = Gtk.MenuButton(label=_("Add URL"))
        add_url_btn.add_css_class("flat")
        url_pop = Gtk.Popover()
        url_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        url_box.set_margin_start(8)
        url_box.set_margin_end(8)
        url_box.set_margin_top(8)
        url_box.set_margin_bottom(8)
        url_entry = Gtk.Entry()
        url_entry.set_placeholder_text("https://example.com")
        url_label_entry = Gtk.Entry()
        url_label_entry.set_placeholder_text(_("Optional label"))
        url_submit = Gtk.Button(label=_("Attach URL"))
        url_submit.add_css_class("suggested-action")
        url_submit.connect(
            "clicked",
            lambda _b: self._on_submit_url_attachment(url_entry, url_label_entry, url_pop),
        )
        url_box.append(url_entry)
        url_box.append(url_label_entry)
        url_box.append(url_submit)
        url_pop.set_child(url_box)
        add_url_btn.set_popover(url_pop)
        att_hdr.append(add_url_btn)
        body.append(att_hdr)

        self._attachments_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        body.append(self._attachments_box)

        # Action buttons footer
        actions_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        actions_box.set_margin_top(8)

        row_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._tmpl_btn = Gtk.Button(label=_("Save as Template"))
        self._tmpl_btn.set_hexpand(True)
        self._tmpl_btn.connect("clicked", self._on_save_as_template)
        row_top.append(self._tmpl_btn)

        self._pomo_btn = Gtk.Button(label=_("Start Pomodoro"))
        self._pomo_btn.set_hexpand(True)
        self._pomo_btn.connect("clicked", lambda _b: self._on_start_pomodoro(self._task))
        row_top.append(self._pomo_btn)
        actions_box.append(row_top)

        self._trash_btn = Gtk.Button(label=_("Move to Trash"))
        self._trash_btn.add_css_class("destructive-action")
        self._trash_btn.connect("clicked", lambda _b: self._on_trash_task(self._task))
        actions_box.append(self._trash_btn)

        self._trash_actions_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        restore_btn = Gtk.Button(label=_("Restore"))
        restore_btn.set_hexpand(True)
        restore_btn.connect("clicked", lambda _b: self._on_restore_task(self._task))
        self._trash_actions_row.append(restore_btn)

        del_perm_btn = Gtk.Button(label=_("Delete Permanently"))
        del_perm_btn.add_css_class("destructive-action")
        del_perm_btn.set_hexpand(True)
        del_perm_btn.connect("clicked", lambda _b: self._on_delete_permanent(self._task))
        self._trash_actions_row.append(del_perm_btn)
        actions_box.append(self._trash_actions_row)

        body.append(actions_box)
        scroll.set_child(body)
        self.append(scroll)

    def load_task(
        self,
        task: dict[str, Any],
        *,
        lists: list[dict[str, Any]],
        tags: list[dict[str, Any]],
        places: list[dict[str, Any]],
    ) -> None:
        self._loading = True
        self._create_mode = False
        self._from_quick_add = False
        self._hdr_title.set_label(_("Task Details"))
        self._save_btn.set_label(_("Save"))
        self._streak_row.set_visible(True)
        self._tmpl_btn.set_visible(True)
        self._task = dict(task)
        self._lists = list(lists)
        self._tags = list(tags)
        self._places = list(places)

        self._title_entry.set_text(str(task.get("title") or ""))
        self._desc_buffer.set_text(str(task.get("description") or ""))
        self._refresh_url_chips()

        # Lists dropdown (show real default Inbox once instead of duplicating it)
        default_lists = [lst for lst in self._lists if lst.get("is_default")]
        other_lists = [lst for lst in self._lists if not lst.get("is_default")]
        self._dropdown_lists = default_lists + other_lists
        if self._dropdown_lists:
            list_names = [
                _("{name} (Default)").format(name=str(lst.get("name") or _("Inbox")))
                if lst.get("is_default")
                else str(lst.get("name") or "")
                for lst in self._dropdown_lists
            ]
        else:
            list_names = [_("Inbox (Default)")]
        self._list_row.set_model(Gtk.StringList.new(list_names))
        selected_list_idx = 0
        cur_list_id = task.get("list_id")
        if cur_list_id and self._dropdown_lists:
            for idx, lst in enumerate(self._dropdown_lists):
                if lst.get("id") == cur_list_id:
                    selected_list_idx = idx
                    break
        self._list_row.set_selected(selected_list_idx)

        self._prio_row.set_selected(max(0, min(3, int(task.get("priority") or 0))))
        self._pin_row.set_active(bool(task.get("pinned", False)))

        # Tags
        self._selected_tag_names = set()
        for t in task.get("tags") or []:
            tname = t.get("name") if isinstance(t, dict) else str(t)
            if tname:
                self._selected_tag_names.add(tname)
        self._render_tags()

        # Dates & times
        is_all_day = bool(task.get("all_day", False))
        d_str, t_str = _split_iso(task.get("due_at"), all_day=is_all_day)
        _ed_str, et_str = _split_iso(task.get("end_at"), all_day=False)
        self._due_date_entry.set_text(d_str)
        self._due_time_entry.set_text("" if is_all_day else t_str)
        self._end_time_entry.set_text(et_str)
        self._all_day_row.set_active(is_all_day)
        self._on_all_day_toggled()
        self._remind_row.set_value(float(task.get("remind_offset_min") or 0))
        if d_str:
            try:
                parsed_d = date.fromisoformat(d_str)
                gdt = GLib.DateTime.new_local(parsed_d.year, parsed_d.month, parsed_d.day, 0, 0, 0)
                if gdt is not None:
                    self._date_picker.select_day(gdt)
            except ValueError:
                pass

        # Recurrence
        rrule = str(task.get("rrule") or "").strip()
        preset_idx = 0
        if rrule:
            rrule_norm = rrule.upper().removeprefix("RRULE:")
            preset_idx = len(_RRULE_PRESETS) - 1
            for i, (_lbl, rule_val) in enumerate(_RRULE_PRESETS):
                if rule_val and rule_val != "__custom__" and rule_val.upper().removeprefix("RRULE:") == rrule_norm:
                    preset_idx = i
                    break
        self._rec_preset_row.set_selected(preset_idx)
        self._rrule_entry.set_text(rrule)
        self._rrule_entry.set_visible(preset_idx == len(_RRULE_PRESETS) - 1)

        rec_mode = str(task.get("recurrence_mode") or "calendar")
        self._rec_mode_row.set_selected(1 if rec_mode == "completion" else 0)
        cal_occ = max(1, min(30, int(task.get("calendar_occurrences") or 1)))
        self._cal_occ_row.set_value(float(cal_occ))
        self._update_calendar_occurrences_visibility()
        self._habit_row.set_active(bool(task.get("is_habit", False)))

        cur_streak = int(task.get("streak_current") or 0)
        best_streak = int(task.get("streak_best") or 0)
        self._streak_row.set_subtitle(
            _("Current: {cur} · Best: {best}").format(cur=cur_streak, best=best_streak)
        )
        self._skip_btn.set_sensitive(bool(rrule))

        # Nag
        self._nag_row.set_active(bool(task.get("nag_enabled", False)))
        self._nag_interval_row.set_value(float(task.get("nag_interval_min") or 10))

        # Places
        place_names = [_("None")] + [str(p.get("name") or "") for p in self._places]
        self._place_row.set_model(Gtk.StringList.new(place_names))
        selected_place_idx = 0
        cur_place_id = task.get("place_id")
        if cur_place_id:
            for idx, p in enumerate(self._places):
                if p.get("id") == cur_place_id:
                    selected_place_idx = idx + 1
                    break
        self._place_row.set_selected(selected_place_idx)

        trig = str(task.get("place_trigger") or "enter")
        trig_idx = 0
        for i, (code, _lbl) in enumerate(_PLACE_TRIGGERS):
            if code == trig:
                trig_idx = i
                break
        self._place_trigger_row.set_selected(trig_idx)

        is_trashed = task.get("status") == "trashed"
        self._trash_btn.set_visible(not is_trashed)
        self._trash_actions_row.set_visible(is_trashed)
        self._pomo_btn.set_visible(not is_trashed)

        self._render_checklist()
        self._render_attachments()
        self._loading = False

    def load_new_task(
        self,
        initial: Optional[dict[str, Any]] = None,
        *,
        lists: list[dict[str, Any]],
        tags: list[dict[str, Any]],
        places: list[dict[str, Any]],
        from_quick_add: bool = False,
    ) -> None:
        """Open the editor in full-detail create mode without saving until Create is clicked."""
        draft: dict[str, Any] = {
            "id": "",
            "title": "",
            "description": "",
            "status": "active",
            "list_id": None,
            "priority": 0,
            "pinned": False,
            "due_at": None,
            "end_at": None,
            "all_day": False,
            "remind_offset_min": 0,
            "rrule": None,
            "recurrence_mode": "calendar",
            "calendar_occurrences": 1,
            "is_habit": False,
            "nag_enabled": False,
            "nag_interval_min": 10,
            "place_id": None,
            "place_trigger": "enter",
            "checklist": [],
            "tags": [],
            "attachments": [],
        }
        if isinstance(initial, dict):
            for key, val in initial.items():
                if key == "id":
                    continue
                if key in ("checklist", "tags", "attachments") and val is not None:
                    draft[key] = [dict(it) if isinstance(it, dict) else it for it in val]
                else:
                    draft[key] = val
        self.load_task(draft, lists=lists, tags=tags, places=places)
        self._create_mode = True
        self._from_quick_add = bool(from_quick_add)
        self._hdr_title.set_label(_("New Task"))
        self._save_btn.set_label(_("Create"))
        self._streak_row.set_visible(False)
        self._tmpl_btn.set_visible(False)
        self._pomo_btn.set_visible(False)
        self._trash_btn.set_visible(False)
        self._trash_actions_row.set_visible(False)

    def focus_title(self) -> None:
        self._title_entry.grab_focus()

    def add_pending_file_attachment(self, target: str, label: str) -> None:
        """Append a picked file attachment in-memory while creating a new task."""
        if not target:
            return
        atts = list(self._task.get("attachments") or [])
        atts.append(
            {
                "id": f"new-{uuid.uuid4().hex}",
                "kind": "file",
                "target": target,
                "label": label or target,
            }
        )
        self._task["attachments"] = atts
        self._render_attachments()

    def export_editor_state(self) -> dict[str, Any]:
        """Serialize current form state so it survives window swap or file picker reopen."""
        start, end = self._desc_buffer.get_bounds()
        description = self._desc_buffer.get_text(start, end, False)
        list_idx = int(self._list_row.get_selected())
        list_id = (
            self._dropdown_lists[list_idx].get("id")
            if 0 <= list_idx < len(self._dropdown_lists)
            else None
        )
        place_idx = int(self._place_row.get_selected())
        place_id = (
            self._places[place_idx - 1].get("id") if 0 < place_idx <= len(self._places) else None
        )
        preset_idx = int(self._rec_preset_row.get_selected())
        if 0 <= preset_idx < len(_RRULE_PRESETS):
            _lbl, rule_val = _RRULE_PRESETS[preset_idx]
            rrule = self._rrule_entry.get_text().strip() if rule_val == "__custom__" else rule_val
        else:
            rrule = self._rrule_entry.get_text().strip()

        if rrule:
            try:
                rrule = validate_rrule(rrule) or ""
            except InvalidRRuleError:
                self._on_toast(_("Invalid recurrence rule (RRULE)"))
                return
        rec_mode_idx = int(self._rec_mode_row.get_selected())
        rec_mode = _REC_MODES[rec_mode_idx][0] if 0 <= rec_mode_idx < len(_REC_MODES) else "calendar"
        trig_idx = int(self._place_trigger_row.get_selected())
        place_trigger = (
            _PLACE_TRIGGERS[trig_idx][0] if 0 <= trig_idx < len(_PLACE_TRIGGERS) else "enter"
        )
        return {
            "create_mode": self._create_mode,
            "from_quick_add": self._from_quick_add,
            "task": dict(self._task),
            "title": self._title_entry.get_text(),
            "description": description,
            "checklist_draft": self._cl_entry.get_text(),
            "list_id": list_id,
            "priority": int(self._prio_row.get_selected()),
            "pinned": bool(self._pin_row.get_active()),
            "tags": sorted(self._selected_tag_names),
            "due_date": self._due_date_entry.get_text(),
            "due_time": self._due_time_entry.get_text(),
            "end_time": self._end_time_entry.get_text(),
            "all_day": bool(self._all_day_row.get_active()),
            "remind_offset_min": int(self._remind_row.get_value()),
            "rrule": rrule,
            "recurrence_mode": rec_mode,
            "calendar_occurrences": int(self._cal_occ_row.get_value()),
            "is_habit": bool(self._habit_row.get_active()),
            "nag_enabled": bool(self._nag_row.get_active()),
            "nag_interval_min": int(self._nag_interval_row.get_value()),
            "place_id": place_id,
            "place_trigger": place_trigger,
            "checklist": [dict(it) for it in (self._task.get("checklist") or [])],
            "attachments": [dict(a) for a in (self._task.get("attachments") or [])],
        }

    def restore_editor_state(
        self,
        state: dict[str, Any],
        *,
        lists: list[dict[str, Any]],
        tags: list[dict[str, Any]],
        places: list[dict[str, Any]],
    ) -> None:
        """Restore a state produced by export_editor_state()."""
        base = dict(state.get("task") or {})
        base["checklist"] = [dict(it) for it in (state.get("checklist") or [])]
        base["attachments"] = [dict(a) for a in (state.get("attachments") or [])]
        base["list_id"] = state.get("list_id")
        base["priority"] = state.get("priority", 0)
        base["pinned"] = state.get("pinned", False)
        base["tags"] = [{"name": t} for t in (state.get("tags") or [])]
        base["all_day"] = state.get("all_day", False)
        base["remind_offset_min"] = state.get("remind_offset_min", 0)
        base["rrule"] = state.get("rrule") or None
        base["recurrence_mode"] = state.get("recurrence_mode") or "calendar"
        base["calendar_occurrences"] = state.get("calendar_occurrences", 1)
        base["is_habit"] = state.get("is_habit", False)
        base["nag_enabled"] = state.get("nag_enabled", False)
        base["nag_interval_min"] = state.get("nag_interval_min", 10)
        base["place_id"] = state.get("place_id")
        base["place_trigger"] = state.get("place_trigger") or "enter"
        if state.get("create_mode"):
            self.load_new_task(
                base,
                lists=lists,
                tags=tags,
                places=places,
                from_quick_add=bool(state.get("from_quick_add", False)),
            )
        else:
            self.load_task(base, lists=lists, tags=tags, places=places)
        self._loading = True
        try:
            self._title_entry.set_text(str(state.get("title") or ""))
            self._desc_buffer.set_text(str(state.get("description") or ""))
            self._refresh_url_chips()
            self._cl_entry.set_text(str(state.get("checklist_draft") or ""))
            self._due_date_entry.set_text(str(state.get("due_date") or ""))
            self._due_time_entry.set_text(str(state.get("due_time") or ""))
            self._end_time_entry.set_text(str(state.get("end_time") or ""))
            self._on_all_day_toggled()
        finally:
            self._loading = False

    def get_draft_snapshot(self) -> Optional[tuple[str, dict[str, str]]]:
        """Return unsaved title/description/checklist input changes, if any."""
        task_id = NEW_TASK_DRAFT_ID if self._create_mode else str(self._task.get("id") or "")
        if not task_id:
            return None
        cur_title = self._title_entry.get_text()
        start, end = self._desc_buffer.get_bounds()
        cur_desc = self._desc_buffer.get_text(start, end, False)
        cur_cl = self._cl_entry.get_text()
        orig_title = str(self._task.get("title") or "")
        orig_desc = str(self._task.get("description") or "")
        if (
            cur_title == orig_title
            and cur_desc == orig_desc
            and cur_cl == ""
            and not (self._create_mode and (self._task.get("checklist") or self._task.get("attachments")))
        ):
            return None
        return (
            task_id,
            {
                "title": cur_title,
                "description": cur_desc,
                "checklist_draft": cur_cl,
            },
        )

    def apply_draft(self, draft: dict[str, str]) -> None:
        """Restore unsaved title/description/checklist draft text."""
        self._loading = True
        try:
            if "title" in draft:
                self._title_entry.set_text(str(draft["title"]))
            if "description" in draft:
                self._desc_buffer.set_text(str(draft["description"]))
                self._refresh_url_chips()
            if "checklist_draft" in draft:
                self._cl_entry.set_text(str(draft["checklist_draft"]))
        finally:
            self._loading = False

    def _clear_box(self, box: Gtk.Widget) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            if isinstance(box, Gtk.FlowBox):
                box.remove(child)
            elif isinstance(box, Gtk.Box):
                box.remove(child)
            child = nxt

    def _refresh_url_chips(self, *_args: Any) -> None:
        self._clear_box(self._url_chips_box)
        start, end = self._desc_buffer.get_bounds()
        text = self._desc_buffer.get_text(start, end, False)
        urls = list(dict.fromkeys(_URL_RE.findall(text)))
        if not urls:
            self._url_chips_box.set_visible(False)
            return
        self._url_chips_box.set_visible(True)
        for url in urls[:6]:
            display = url.replace("https://", "").replace("http://", "")
            if len(display) > 32:
                display = display[:29] + "..."
            btn = Gtk.Button(label=f"🔗 {display}")
            btn.add_css_class("edge-url-chip")
            btn.set_tooltip_text(url)
            btn.connect(
                "clicked",
                lambda _b, u=url: _open_uri_safely(self._get_window(), u, "url", self._on_toast),
            )
            self._url_chips_box.append(btn)

    def _render_tags(self) -> None:
        self._clear_box(self._tags_flow)
        all_names: list[str] = []
        seen: set[str] = set()
        for t in self._tags:
            name = str(t.get("name") or "").strip()
            if name and name not in seen:
                seen.add(name)
                all_names.append(name)
        for name in sorted(self._selected_tag_names):
            if name not in seen:
                seen.add(name)
                all_names.append(name)

        for name in all_names:
            toggle = Gtk.ToggleButton(label=f"#{name}")
            toggle.add_css_class("edge-view-pill")
            toggle.set_active(name in self._selected_tag_names)
            toggle.connect("toggled", self._on_tag_toggled, name)
            self._tags_flow.append(toggle)

    def _on_tag_toggled(self, btn: Gtk.ToggleButton, name: str) -> None:
        if btn.get_active():
            self._selected_tag_names.add(name)
        else:
            self._selected_tag_names.discard(name)

    def _on_add_tag(self, *_args: Any) -> None:
        name = self._tag_entry.get_text().strip().lstrip("#")
        if not name:
            return
        self._tag_entry.set_text("")
        self._selected_tag_names.add(name)
        self._render_tags()

    def _render_checklist(self) -> None:
        self._clear_box(self._checklist_box)
        items: list[dict[str, Any]] = list(self._task.get("checklist") or [])
        for idx, item in enumerate(items):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            cb = Gtk.CheckButton(label=str(item.get("text") or ""))
            cb.set_active(bool(item.get("checked")))
            cb.set_hexpand(True)
            cb.connect(
                "toggled",
                lambda btn, it=item: self._on_toggle_checklist_item(btn, it, bool(btn.get_active())),
            )
            row.append(cb)

            up_btn = Gtk.Button.new_from_icon_name("go-up-symbolic")
            up_btn.add_css_class("flat")
            up_btn.set_sensitive(idx > 0)
            up_btn.connect("clicked", lambda _b, i=idx: self._on_move_checklist(i, -1))
            row.append(up_btn)

            dn_btn = Gtk.Button.new_from_icon_name("go-down-symbolic")
            dn_btn.add_css_class("flat")
            dn_btn.set_sensitive(idx < len(items) - 1)
            dn_btn.connect("clicked", lambda _b, i=idx: self._on_move_checklist(i, 1))
            row.append(dn_btn)

            rm_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
            rm_btn.add_css_class("flat")
            rm_btn.set_tooltip_text(_("Remove item"))
            rm_btn.connect("clicked", lambda _b, it=item: self._on_delete_checklist_item(it))
            row.append(rm_btn)

            self._checklist_box.append(row)

    def _on_add_checklist(self, *_args: Any) -> None:
        text = self._cl_entry.get_text().strip()
        if not text:
            return
        if self._create_mode:
            self._cl_entry.set_text("")
            items = list(self._task.get("checklist") or [])
            items.append({"id": f"new-{uuid.uuid4().hex}", "text": text, "checked": False})
            self._task["checklist"] = items
            self._render_checklist()
            return
        task_id = str(self._task.get("id") or "")
        if not task_id:
            return
        self._cl_entry.set_text("")

        def _done(res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._on_toast(_("Failed to add checklist item"))
                return
            items = list(self._task.get("checklist") or [])
            if isinstance(res, dict):
                items.append(res)
                self._task["checklist"] = items
            self._render_checklist()

        self._client.add_checklist_item(task_id, text, _done)

    def _on_toggle_checklist_item(
        self,
        btn: Gtk.CheckButton,
        item: dict[str, Any],
        checked: bool,
    ) -> None:
        if self._updating_checklist:
            return
        if self._create_mode:
            item["checked"] = checked
            return
        item_id = str(item.get("id") or "")
        if not item_id:
            return
        prev = bool(item.get("checked"))
        item["checked"] = checked

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                item["checked"] = prev
                self._updating_checklist = True
                try:
                    btn.set_active(prev)
                finally:
                    self._updating_checklist = False
                self._on_toast(_("Failed to update checklist item"))

        self._client.update_checklist_item(item_id, {"checked": checked}, _done)

    def _on_move_checklist(self, idx: int, delta: int) -> None:
        items = list(self._task.get("checklist") or [])
        new_idx = idx + delta
        if new_idx < 0 or new_idx >= len(items):
            return
        items[idx], items[new_idx] = items[new_idx], items[idx]
        self._task["checklist"] = items
        self._render_checklist()
        if self._create_mode:
            return
        task_id = str(self._task.get("id") or "")
        item_ids = [str(it.get("id")) for it in items if it.get("id")]
        if task_id and item_ids:
            self._client.reorder_checklist(task_id, item_ids)

    def _on_delete_checklist_item(self, item: dict[str, Any]) -> None:
        item_id = str(item.get("id") or "")
        if not item_id:
            return
        if self._create_mode:
            self._task["checklist"] = [
                it for it in (self._task.get("checklist") or []) if it.get("id") != item_id
            ]
            self._render_checklist()
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._on_toast(_("Failed to remove checklist item"))
                return
            self._task["checklist"] = [
                it for it in (self._task.get("checklist") or []) if it.get("id") != item_id
            ]
            self._render_checklist()

        self._client.delete_checklist_item(item_id, _done)

    def _render_attachments(self) -> None:
        self._clear_box(self._attachments_box)
        atts = list(self._task.get("attachments") or [])
        if not atts:
            lbl = Gtk.Label(label=_("No attachments"), xalign=0.0)
            lbl.add_css_class("dim-label")
            lbl.add_css_class("caption")
            self._attachments_box.append(lbl)
            return

        for att in atts:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            kind = str(att.get("kind") or "url")
            icon = "text-x-generic-symbolic" if kind == "file" else "web-browser-symbolic"
            btn = Gtk.Button()
            btn.add_css_class("flat")
            btn.set_hexpand(True)
            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            btn_box.append(Gtk.Image.new_from_icon_name(icon))
            lbl = Gtk.Label(label=str(att.get("label") or att.get("target") or ""), xalign=0.0)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            btn_box.append(lbl)
            btn.set_child(btn_box)
            target = str(att.get("target") or "")
            btn.set_tooltip_text(target)
            btn.connect(
                "clicked",
                lambda _b, t=target, k=kind: _open_uri_safely(
                    self._get_window(), t, k, self._on_toast
                ),
            )
            row.append(btn)

            rm_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
            rm_btn.add_css_class("flat")
            rm_btn.connect("clicked", lambda _b, a=att: self._on_delete_attachment(a))
            row.append(rm_btn)
            self._attachments_box.append(row)

    def _on_add_file_attachment(self, *_args: Any) -> None:
        task_id = NEW_TASK_DRAFT_ID if self._create_mode else str(self._task.get("id") or "")
        if not task_id:
            return
        if self._on_external_attach is not None:
            self._on_external_attach(task_id)
            return
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Attach File"))
        dialog.open(self._get_window(), None, self._on_file_dialog_done, task_id)

    def _on_file_dialog_done(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, task_id: str) -> None:
        try:
            gfile = dialog.open_finish(result)
        except Exception:
            return
        if gfile is None:
            return
        path = gfile.get_path()
        uri = gfile.get_uri()
        target = uri or path or ""
        label = Path(path).name if path else target
        if not target:
            return
        if self._create_mode or task_id == NEW_TASK_DRAFT_ID:
            self.add_pending_file_attachment(target, label)
            return

        def _done(res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._on_toast(_("Failed to attach file"))
                return
            atts = list(self._task.get("attachments") or [])
            if isinstance(res, dict):
                atts.append(res)
                self._task["attachments"] = atts
            self._render_attachments()

        self._client.add_attachment(task_id, "file", target, label, _done)

    def _on_submit_url_attachment(
        self,
        url_entry: Gtk.Entry,
        label_entry: Gtk.Entry,
        popover: Gtk.Popover,
    ) -> None:
        url = url_entry.get_text().strip()
        label = label_entry.get_text().strip()
        task_id = NEW_TASK_DRAFT_ID if self._create_mode else str(self._task.get("id") or "")
        if not url or not task_id:
            return
        if _has_control_chars(url):
            self._on_toast(_("Invalid URL"))
            return
        # Reject unexpected schemes instead of blindly prepending https://
        parsed_raw = urlparse(url)
        first_sep = min(
            [pos for ch in ("/", "?", "#") if (pos := url.find(ch)) != -1],
            default=len(url),
        )
        colon_pos = url.find(":")
        has_scheme = colon_pos != -1 and colon_pos < first_sep and bool(parsed_raw.scheme)
        if has_scheme:
            if parsed_raw.scheme.lower() not in ("http", "https"):
                self._on_toast(_("Only http:// and https:// URLs are allowed"))
                return
        else:
            url = f"https://{url}"
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            self._on_toast(_("Invalid URL"))
            return
        url_entry.set_text("")
        label_entry.set_text("")
        popover.popdown()
        if self._create_mode:
            atts = list(self._task.get("attachments") or [])
            atts.append(
                {
                    "id": f"new-{uuid.uuid4().hex}",
                    "kind": "url",
                    "target": url,
                    "label": label or url,
                }
            )
            self._task["attachments"] = atts
            self._render_attachments()
            return

        def _done(res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._on_toast(_("Failed to attach URL"))
                return
            atts = list(self._task.get("attachments") or [])
            if isinstance(res, dict):
                atts.append(res)
                self._task["attachments"] = atts
            self._render_attachments()

        self._client.add_attachment(task_id, "url", url, label or url, _done)

    def _on_delete_attachment(self, att: dict[str, Any]) -> None:
        att_id = str(att.get("id") or "")
        if not att_id:
            return
        if self._create_mode:
            self._task["attachments"] = [
                a for a in (self._task.get("attachments") or []) if a.get("id") != att_id
            ]
            self._render_attachments()
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._on_toast(_("Failed to remove attachment"))
                return
            self._task["attachments"] = [
                a for a in (self._task.get("attachments") or []) if a.get("id") != att_id
            ]
            self._render_attachments()

        self._client.delete_attachment(att_id, _done)

    def _on_all_day_toggled(self, *_args: Any) -> None:
        is_all_day = bool(self._all_day_row.get_active())
        self._due_time_row.set_visible(not is_all_day)
        self._end_time_row.set_visible(not is_all_day)

    def _on_calendar_picked(self, cal: Gtk.Calendar, popover: Gtk.Popover) -> None:
        if self._loading:
            return
        dt = cal.get_date()
        self._due_date_entry.set_text(f"{dt.get_year():04d}-{dt.get_month():02d}-{dt.get_day_of_month():02d}")
        popover.popdown()

    def _on_rec_preset_changed(self, *_args: Any) -> None:
        if self._loading:
            return
        idx = self._rec_preset_row.get_selected()
        if idx < 0 or idx >= len(_RRULE_PRESETS):
            return
        _lbl, val = _RRULE_PRESETS[idx]
        if val == "__custom__":
            self._rrule_entry.set_visible(True)
        else:
            self._rrule_entry.set_visible(False)
            self._rrule_entry.set_text(val)
        self._update_calendar_occurrences_visibility()

    def _on_rec_mode_changed(self, *_args: Any) -> None:
        if self._loading:
            return
        self._update_calendar_occurrences_visibility()

    def _update_calendar_occurrences_visibility(self) -> None:
        preset_idx = int(self._rec_preset_row.get_selected())
        rec_mode_idx = int(self._rec_mode_row.get_selected())
        rec_mode = _REC_MODES[rec_mode_idx][0] if 0 <= rec_mode_idx < len(_REC_MODES) else "calendar"
        self._cal_occ_row.set_visible(preset_idx != 0 and rec_mode == "calendar")

    def _on_skip_occurrence(self, *_args: Any) -> None:
        task_id = str(self._task.get("id") or "")
        if not task_id:
            return

        def _done(res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._on_toast(_("Failed to skip occurrence"))
                return
            self._on_toast(_("Skipped occurrence"))
            if isinstance(res, dict):
                self.load_task(res, lists=self._lists, tags=self._tags, places=self._places)

        self._client.skip_task(task_id, _done)

    def _on_save_as_template(self, *_args: Any) -> None:
        task_id = str(self._task.get("id") or "")
        name = self._title_entry.get_text().strip() or str(self._task.get("title") or "")
        if not task_id:
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._on_toast(_("Failed to save template"))
                return
            self._on_toast(_("Saved as template"))

        self._client.save_template_from_task(task_id, name=name, callback=_done)

    def _on_save_clicked(self, *_args: Any) -> None:
        task_id = str(self._task.get("id") or "")
        title = self._title_entry.get_text().strip()
        if not title:
            self._on_toast(_("Task title cannot be empty"))
            return

        start, end = self._desc_buffer.get_bounds()
        description = self._desc_buffer.get_text(start, end, False)

        list_idx = int(self._list_row.get_selected())
        list_id = (
            self._dropdown_lists[list_idx].get("id")
            if 0 <= list_idx < len(self._dropdown_lists)
            else None
        )

        place_idx = int(self._place_row.get_selected())
        place_id = (
            self._places[place_idx - 1].get("id") if 0 < place_idx <= len(self._places) else None
        )

        all_day = bool(self._all_day_row.get_active())
        due_at, end_at, date_err = _parse_date_time_inputs(
            self._due_date_entry.get_text(),
            self._due_time_entry.get_text(),
            self._end_time_entry.get_text(),
            all_day,
        )
        if date_err is not None:
            self._on_toast(date_err)
            return

        preset_idx = int(self._rec_preset_row.get_selected())
        if 0 <= preset_idx < len(_RRULE_PRESETS):
            _lbl, rule_val = _RRULE_PRESETS[preset_idx]
            rrule = self._rrule_entry.get_text().strip() if rule_val == "__custom__" else rule_val
        else:
            rrule = self._rrule_entry.get_text().strip()

        if rrule:
            try:
                rrule = validate_rrule(rrule) or ""
            except InvalidRRuleError:
                self._on_toast(_("Invalid recurrence rule (RRULE)"))
                return

        rec_mode_idx = int(self._rec_mode_row.get_selected())
        rec_mode = _REC_MODES[rec_mode_idx][0] if 0 <= rec_mode_idx < len(_REC_MODES) else "calendar"

        trig_idx = int(self._place_trigger_row.get_selected())
        place_trigger = (
            _PLACE_TRIGGERS[trig_idx][0] if 0 <= trig_idx < len(_PLACE_TRIGGERS) else "enter"
        )

        payload: dict[str, Any] = {
            "title": title,
            "description": description,
            "list_id": list_id,
            "priority": int(self._prio_row.get_selected()),
            "pinned": bool(self._pin_row.get_active()),
            "tags": sorted(self._selected_tag_names),
            "due_at": due_at,
            "end_at": end_at,
            "all_day": all_day,
            "remind_offset_min": int(self._remind_row.get_value()),
            "rrule": rrule or None,
            "recurrence_mode": rec_mode,
            "calendar_occurrences": int(self._cal_occ_row.get_value()),
            "is_habit": bool(self._habit_row.get_active()),
            "nag_enabled": bool(self._nag_row.get_active()),
            "nag_interval_min": int(self._nag_interval_row.get_value()),
            "place_id": place_id,
            "place_trigger": place_trigger,
        }

        if self._create_mode:
            payload["checklist"] = [
                {
                    "text": str(it.get("text") or "").strip(),
                    "checked": bool(it.get("checked", False)),
                }
                for it in (self._task.get("checklist") or [])
                if str(it.get("text") or "").strip()
            ]
            payload["attachments"] = [
                {
                    "kind": str(a.get("kind") or "url"),
                    "target": str(a.get("target") or "").strip(),
                    "label": str(a.get("label") or a.get("target") or "").strip(),
                }
                for a in (self._task.get("attachments") or [])
                if str(a.get("target") or "").strip()
            ]
            from_qa = self._from_quick_add

            def _created(res: Any, err: Optional[Exception]) -> None:
                if err is not None:
                    self._on_toast(_("Failed to create task"))
                    return
                if self._on_draft_cleared is not None:
                    self._on_draft_cleared(NEW_TASK_DRAFT_ID)
                self._on_toast(_("Task created"))
                if isinstance(res, dict):
                    self._task = res
                    if self._on_created is not None:
                        self._on_created(res, from_qa)
                    else:
                        self._on_saved(res)
                self._create_mode = False
                self._from_quick_add = False
                self._on_back()

            self._client.create_task(payload, _created)
            return

        def _done(res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._on_toast(_("Failed to save task"))
                return
            if self._on_draft_cleared is not None and task_id:
                self._on_draft_cleared(task_id)
            self._on_toast(_("Task saved"))
            if isinstance(res, dict):
                self._task = res
                self._on_saved(res)
            self._on_back()

        self._client.update_task(task_id, payload, _done)
