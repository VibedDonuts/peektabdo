"""Edge Panel DrawerWindow and transparent click-catcher BackdropWindow.

Author: AtomicDonuts
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gtk  # type: ignore

from ..config import atomic_write_text
from ..i18n import _
from ..nlp import parse_task_input
from . import layer_shell
from .client import ApiClient
from .guide_dialog import GuideView
from .places_dialog import PlacesView
from .pomodoro_bar import PomodoroBar
from .settings_dialog import SettingsView
from .task_editor import NEW_TASK_DRAFT_ID, TaskEditor
from .task_row import TaskRow
from .templates_dialog import TemplatesView

_SMART_VIEWS: list[tuple[str, str]] = [
    ("today", _("Today")),
    ("upcoming", _("Upcoming")),
    ("inbox", _("Inbox")),
    ("places", _("Places")),
    ("habits", _("Habits")),
    ("lists", _("Lists")),
    ("completed", _("Completed")),
    ("trash", _("Trash")),
]

_TRASH_FILTERS: list[tuple[str, str]] = [
    ("all", _("All")),
    ("completed", _("Completed")),
    ("deleted", _("Deleted")),
]

_PRIO_FILTERS: list[tuple[Optional[int], str]] = [
    (None, _("Any Priority")),
    (3, _("High")),
    (2, _("Medium")),
    (1, _("Low")),
]


class _SlideBin(Adw.Bin):
    """Translates and fades its child during GPU snapshot without CSS layout stalls."""

    def __init__(self) -> None:
        super().__init__()
        self._offset_x = 0.0
        self._offset_y = 0.0
        self._alpha = 1.0
        self.set_overflow(Gtk.Overflow.HIDDEN)

    def set_slide(self, dx: float, dy: float, alpha: float) -> None:
        self._offset_x = float(dx)
        self._offset_y = float(dy)
        self._alpha = max(0.0, min(1.0, float(alpha)))
        self.queue_draw()

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        child = self.get_child()
        if child is None or self._alpha <= 0.001:
            return
        snapshot.save()
        if self._alpha < 0.999:
            snapshot.push_opacity(self._alpha)
        if abs(self._offset_x) > 0.01 or abs(self._offset_y) > 0.01:
            pt = Graphene.Point()
            pt.init(self._offset_x, self._offset_y)
            snapshot.translate(pt)
        self.snapshot_child(child, snapshot)
        if self._alpha < 0.999:
            snapshot.pop()
        snapshot.restore()


class BackdropWindow(Gtk.Window):
    """Transparent fullscreen click-catcher shown beneath the open Drawer."""

    def __init__(
        self,
        app: Gtk.Application,
        on_clicked: Callable[[], None],
        config: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(application=app)
        self.set_decorated(False)
        self.set_resizable(True)
        self.set_default_size(0, 0)
        self.add_css_class("edge-transparent")
        self.add_css_class("edge-backdrop")

        catcher = Gtk.Box()
        catcher.set_hexpand(True)
        catcher.set_vexpand(True)
        click_child = Gtk.GestureClick.new()
        click_child.set_button(0)  # any button
        click_child.connect("pressed", lambda *_a: on_clicked())
        catcher.add_controller(click_child)
        self.set_child(catcher)

        self.reconfigure(config or {})

    def reconfigure(self, config: dict[str, Any]) -> None:
        layer_shell.configure_edge_window(
            self,
            "right",
            layer=layer_shell.Layer.TOP,
            keyboard_mode=layer_shell.KeyboardMode.NONE,
            namespace="peektabdo-backdrop",
            anchor_all=True,
            monitor=layer_shell.pick_monitor(config),
        )


class DrawerWindow(Adw.ApplicationWindow):
    """Slide-in task drawer window with Quick Add NLP, smart views, and editor."""

    def __init__(
        self,
        app: Gtk.Application,
        client: ApiClient,
        config: dict[str, Any],
        *,
        on_close: Callable[[], None],
        on_config_updated: Callable[[dict[str, Any]], None],
        on_indicators_changed: Callable[[bool, bool], None],
        on_hidden: Optional[Callable[[], None]] = None,
        on_external_io: Optional[Callable[[str, str], None]] = None,
        on_external_attach: Optional[Callable[[str], None]] = None,
        on_handle_preview_changed: Optional[Callable[[bool], None]] = None,
        on_indicator_preview_changed: Optional[Callable[[Optional[str]], None]] = None,
        on_pinned_changed: Optional[Callable[[bool], None]] = None,
        quick_draft: Optional[dict[str, Any]] = None,
        on_quick_draft_changed: Optional[Callable[[dict[str, Any]], None]] = None,
        editor_drafts: Optional[dict[str, dict[str, str]]] = None,
        on_editor_draft_cleared: Optional[Callable[[str], None]] = None,
        initial_view: str = "today",
        connected: bool = False,
        pomodoro_state: Optional[dict[str, Any]] = None,
        detached: bool = False,
    ) -> None:
        super().__init__(application=app)
        self._client = client
        self._config = dict(config)
        self._on_close = on_close
        self._on_config_updated = on_config_updated
        self._on_indicators_changed = on_indicators_changed
        self._on_hidden = on_hidden
        self._on_external_io = on_external_io
        self._on_external_attach = on_external_attach
        self._on_handle_preview_changed = on_handle_preview_changed
        self._on_indicator_preview_changed = on_indicator_preview_changed
        self._on_pinned_changed = on_pinned_changed
        self._quick_draft: dict[str, Any] = dict(quick_draft or {})
        self._on_quick_draft_changed = on_quick_draft_changed
        self._editor_drafts: dict[str, dict[str, str]] = editor_drafts if editor_drafts is not None else {}
        self._on_editor_draft_cleared = on_editor_draft_cleared
        self._handle_preview = False
        self._detached = bool(detached)
        self._pinned = bool(detached)
        self._setting_pin = False
        self._suppress_hidden = False
        self._subview_return_page = "main"
        self._slide_progress = 1.0 if self._detached else 0.0
        self._slide_anim: Optional[Adw.TimedAnimation] = None
        self._slide_anim_gen = 0
        self._hidden_emitted = False
        self._restoring_draft = False
        self._drag_source_row: Optional[TaskRow] = None
        self._drag_target_row: Optional[TaskRow] = None
        self._drag_start_y = 0.0
        self._drag_active = False

        self._active_view = initial_view if initial_view in dict(_SMART_VIEWS) else "today"
        self._selected_list_id: Optional[str] = None
        self._selected_tag: Optional[str] = None
        self._selected_priority: Optional[int] = None
        self._trash_filter = "all"
        self._search_query = ""
        self._search_timer: Optional[int] = None
        self._nlp_timer: Optional[int] = None
        self._hide_timer: Optional[int] = None
        self._open_anim_timer: Optional[int] = None
        self._connected = bool(connected)
        self._is_open = False
        self._destroyed = False
        self._quick_submitting = False
        self._updating_filters = False
        self._settings_view: Optional[SettingsView] = None
        self._places_view: Optional[PlacesView] = None
        self._templates_view: Optional[TemplatesView] = None
        self._guide_view: Optional[GuideView] = None

        self._tasks: list[dict[str, Any]] = []
        self._lists: list[dict[str, Any]] = []
        self._tags: list[dict[str, Any]] = []
        self._tag_names: list[str] = []
        self._places: list[dict[str, Any]] = []
        self._pomodoro_state: dict[str, Any] = dict(pomodoro_state) if isinstance(pomodoro_state, dict) else {"phase": "idle"}

        self.set_title(_("PeekTabDo"))
        if self._detached:
            self.set_decorated(True)
            self.set_resizable(True)
            width = max(320, min(900, int(self._config.get("drawer_width", 430))))
            height = max(320, min(1200, int(self._config.get("drawer_height", 560))))
            self.set_default_size(width, height)
            self.connect("close-request", self._on_window_close_request)
        else:
            self.set_decorated(False)
            self.set_resizable(False)
            self.add_css_class("edge-transparent")

        self._build_ui()
        self._restore_quick_draft()
        if self._detached:
            self._shell.add_css_class("edge-detached")
            self._shell.set_size_request(320, 320)
            self._shell.set_hexpand(True)
            self._shell.set_vexpand(True)
            self._frame_box.set_hexpand(True)
            self._frame_box.set_vexpand(True)
            self._frame_box.set_slide(0.0, 0.0, 1.0)
            self._setting_pin = True
            try:
                self._pin_btn.set_active(True)
                self._pin_btn.set_tooltip_text(_("Unpin and return to screen edge"))
            finally:
                self._setting_pin = False
        if self._active_view in self._view_buttons:
            self._view_buttons[self._active_view].set_active(True)
        self._pomodoro_bar.update_state(self._pomodoro_state)
        self._setup_keys()
        if not self._detached:
            self._apply_layer_config()
        self.connect("destroy", self._on_destroy)

    def _on_window_close_request(self, *_args: Any) -> bool:
        GLib.idle_add(lambda: (self._on_close(), False)[1])
        return True

    def suppress_hidden_callback(self) -> None:
        """Prevent on_hidden from firing when destroying this window during a pin swap."""
        self._suppress_hidden = True
        self._hidden_emitted = True

    @property
    def is_detached(self) -> bool:
        return self._detached

    @property
    def active_view(self) -> str:
        return self._active_view

    @property
    def is_pinned(self) -> bool:
        return self._pinned

    def _on_destroy(self, *_args: Any) -> None:
        self._destroyed = True
        self._slide_anim_gen += 1
        if self._slide_anim is not None:
            self._slide_anim.pause()
            self._slide_anim = None
        for attr in ("_hide_timer", "_open_anim_timer", "_nlp_timer", "_search_timer"):
            src = getattr(self, attr, None)
            if src is not None:
                GLib.source_remove(src)
                setattr(self, attr, None)

    def _build_ui(self) -> None:
        self._frame_box = _SlideBin()

        self._shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._shell.add_css_class("edge-drawer-shell")

        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_vexpand(True)

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self._stack.set_transition_duration(180)
        self._stack.set_vexpand(True)
        self._stack.connect("notify::visible-child-name", self._on_stack_page_changed)

        # Page 1: main task list
        self._main_page = self._build_main_page()
        self._stack.add_named(self._main_page, "main")

        # Page 2: slide-in task editor
        self._editor = TaskEditor(
            self._client,
            on_back=self._show_main_page,
            on_saved=lambda _t: self.refresh_all(),
            on_toast=self.show_toast,
            on_start_pomodoro=self._start_pomodoro,
            on_trash_task=self._trash_task,
            on_restore_task=self._restore_task,
            on_delete_permanent=self._delete_permanent,
            parent_window_getter=lambda: self if self._detached else None,
            on_external_attach=self._on_external_attach,
            on_draft_cleared=self._on_editor_draft_cleared,
            on_created=self._on_task_created_from_editor,
        )
        self._stack.add_named(self._editor, "editor")

        main_and_pomo = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        main_and_pomo.append(self._stack)

        self._pomodoro_bar = PomodoroBar(
            on_pause=lambda: self._client.pomodoro_pause(self._on_pomodoro_response),
            on_resume=lambda: self._client.pomodoro_resume(self._on_pomodoro_response),
            on_skip=lambda: self._client.pomodoro_skip(self._on_pomodoro_response),
            on_stop=lambda: self._client.pomodoro_stop(self._on_pomodoro_response),
        )
        main_and_pomo.append(self._pomodoro_bar)

        self._toast_overlay.set_child(main_and_pomo)
        self._shell.append(self._toast_overlay)
        self._frame_box.set_child(self._shell)
        self.set_content(self._frame_box)

    def _build_main_page(self) -> Gtk.Box:
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Header
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        header.add_css_class("edge-drawer-header")

        title = Gtk.Label(label=_("PeekTabDo"), xalign=0.0)
        title.add_css_class("edge-drawer-title")
        title.set_hexpand(True)
        header.append(title)

        guide_btn = Gtk.Button.new_from_icon_name("help-about-symbolic")
        guide_btn.add_css_class("flat")
        guide_btn.set_tooltip_text(_("Features & Guide"))
        guide_btn.connect("clicked", lambda _b: self._open_guide_dialog())
        header.append(guide_btn)

        settings_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        settings_btn.add_css_class("flat")
        settings_btn.set_tooltip_text(_("Settings"))
        settings_btn.connect("clicked", lambda _b: self._open_settings_dialog())
        header.append(settings_btn)

        self._pin_btn = Gtk.ToggleButton()
        self._pin_btn.set_icon_name("view-pin-symbolic")
        self._pin_btn.add_css_class("flat")
        self._pin_btn.add_css_class("edge-pin-btn")
        self._pin_btn.set_tooltip_text(_("Pin panel open (interact with other windows)"))
        self._pin_btn.connect("toggled", self._on_pin_toggled)
        header.append(self._pin_btn)

        close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_btn.add_css_class("flat")
        close_btn.set_tooltip_text(_("Close drawer (Esc)"))
        close_btn.connect("clicked", lambda _b: self._on_close())
        header.append(close_btn)

        hdr_handle = Gtk.WindowHandle()
        hdr_handle.set_child(header)
        page.append(hdr_handle)

        # Daemon offline banner
        self._offline_banner = Gtk.Label(
            label=_("Connecting to PeekTabDo daemon..."),
            xalign=0.0,
        )
        self._offline_banner.add_css_class("edge-status-banner")
        self._offline_banner.set_visible(not self._connected)
        page.append(self._offline_banner)

        # Quick Add NLP bar
        qa_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        qa_box.add_css_class("edge-quick-add")

        qa_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._quick_entry = Gtk.Entry()
        self._quick_entry.set_placeholder_text(_("Add task... (e.g. Call Alex tomorrow 3pm #work !high)"))
        self._quick_entry.set_hexpand(True)
        self._quick_entry.connect("changed", self._on_quick_changed)
        self._quick_entry.connect("activate", self._on_quick_submit)
        qa_row.append(self._quick_entry)

        self._quick_clear_btn = Gtk.MenuButton()
        self._quick_clear_btn.set_icon_name("edit-clear-symbolic")
        self._quick_clear_btn.add_css_class("flat")
        self._quick_clear_btn.set_tooltip_text(_("Clear unsaved text"))
        self._quick_clear_btn.set_popover(self._build_clear_confirm_popover())
        self._quick_clear_btn.set_visible(False)
        qa_row.append(self._quick_clear_btn)

        self._desc_toggle = Gtk.ToggleButton()
        self._desc_toggle.set_icon_name("document-edit-symbolic")
        self._desc_toggle.add_css_class("flat")
        self._desc_toggle.set_tooltip_text(_("Add description"))
        self._desc_toggle.connect("toggled", self._on_desc_toggle_changed)
        qa_row.append(self._desc_toggle)

        qa_tmpl_btn = Gtk.Button.new_from_icon_name("insert-object-symbolic")
        qa_tmpl_btn.add_css_class("flat")
        qa_tmpl_btn.set_tooltip_text(_("New from template"))
        qa_tmpl_btn.connect("clicked", lambda _b: self._open_templates_dialog(return_to="main"))
        qa_row.append(qa_tmpl_btn)

        qa_add_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        qa_add_btn.add_css_class("suggested-action")
        qa_add_btn.set_tooltip_text(_("Add task"))
        qa_add_btn.connect("clicked", self._on_quick_submit)
        qa_row.append(qa_add_btn)

        qa_detail_btn = Gtk.Button.new_from_icon_name("document-new-symbolic")
        qa_detail_btn.add_css_class("flat")
        qa_detail_btn.set_tooltip_text(_("New detailed task (full editor)"))
        qa_detail_btn.connect("clicked", lambda _b: self._open_new_task_editor())
        qa_row.append(qa_detail_btn)
        qa_box.append(qa_row)

        # Expandable description inside Quick Add
        self._quick_desc_revealer = Gtk.Revealer()
        self._quick_desc_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self._quick_desc_entry = Gtk.Entry()
        self._quick_desc_entry.set_placeholder_text(_("Optional description or notes..."))
        self._quick_desc_entry.connect("changed", self._on_quick_desc_changed)
        self._quick_desc_entry.connect("activate", self._on_quick_submit)
        self._quick_desc_revealer.set_child(self._quick_desc_entry)
        qa_box.append(self._quick_desc_revealer)

        # Live NLP token preview chips
        self._token_flow = Gtk.FlowBox()
        self._token_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self._token_flow.set_column_spacing(4)
        self._token_flow.set_row_spacing(3)
        self._token_flow.set_visible(False)
        qa_box.append(self._token_flow)

        page.append(qa_box)

        # Smart Views bar (scrollable horizontally with mouse wheel)
        self._view_scroll = Gtk.ScrolledWindow()
        self._view_scroll.add_css_class("edge-view-scroll")
        self._view_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self._view_scroll.set_propagate_natural_height(True)
        wheel_ctrl = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL | Gtk.EventControllerScrollFlags.HORIZONTAL
        )
        wheel_ctrl.connect("scroll", self._on_view_bar_scroll)
        self._view_scroll.add_controller(wheel_ctrl)

        self._view_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._view_bar.add_css_class("edge-view-bar")
        self._view_buttons: dict[str, Gtk.ToggleButton] = {}
        self._rebuild_view_bar()

        self._view_scroll.set_child(self._view_bar)
        page.append(self._view_scroll)

        # Search + filter bar
        filter_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        filter_bar.add_css_class("edge-filter-bar")

        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text(_("Search tasks..."))
        self._search_entry.set_hexpand(True)
        self._search_entry.connect("search-changed", self._on_search_changed)
        filter_bar.append(self._search_entry)

        self._prio_dropdown = Gtk.DropDown.new_from_strings([lbl for _, lbl in _PRIO_FILTERS])
        self._prio_dropdown.connect("notify::selected", self._on_filter_changed)
        filter_bar.append(self._prio_dropdown)

        self._tag_dropdown = Gtk.DropDown.new_from_strings([_("All Tags")])
        self._tag_dropdown.connect("notify::selected", self._on_filter_changed)
        filter_bar.append(self._tag_dropdown)

        page.append(filter_bar)

        # Contextual Lists bar (only visible in Lists view)
        self._lists_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._lists_bar.set_margin_start(10)
        self._lists_bar.set_margin_end(10)
        self._lists_bar.set_margin_top(4)
        self._lists_bar.set_visible(False)
        self._lists_dropdown = Gtk.DropDown.new_from_strings([_("All Lists")])
        self._lists_dropdown.set_hexpand(True)
        self._lists_dropdown.connect("notify::selected", self._on_list_filter_changed)
        self._lists_bar.append(self._lists_dropdown)

        new_list_btn = Gtk.MenuButton(label=_("+ List"))
        new_list_btn.add_css_class("flat")
        nl_pop = Gtk.Popover()
        nl_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        nl_box.set_margin_start(6)
        nl_box.set_margin_end(6)
        nl_box.set_margin_top(6)
        nl_box.set_margin_bottom(6)
        nl_entry = Gtk.Entry()
        nl_entry.set_placeholder_text(_("New list name"))
        nl_ok = Gtk.Button(label=_("Create"))
        nl_ok.add_css_class("suggested-action")
        nl_ok.connect("clicked", lambda _b: self._on_create_list(nl_entry, nl_pop))
        nl_entry.connect("activate", lambda _e: self._on_create_list(nl_entry, nl_pop))
        nl_box.append(nl_entry)
        nl_box.append(nl_ok)
        nl_pop.set_child(nl_box)
        new_list_btn.set_popover(nl_pop)
        self._lists_bar.append(new_list_btn)
        page.append(self._lists_bar)

        # Contextual Trash bar (only visible in Trash view)
        self._trash_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self._trash_bar.set_margin_start(10)
        self._trash_bar.set_margin_end(10)
        self._trash_bar.set_margin_top(6)
        self._trash_bar.set_visible(False)

        self._trash_buttons: dict[str, Gtk.ToggleButton] = {}
        first_tf: Optional[Gtk.ToggleButton] = None
        for code, lbl in _TRASH_FILTERS:
            tb = Gtk.ToggleButton(label=lbl)
            tb.add_css_class("edge-view-pill")
            tb.add_css_class("flat")
            if first_tf is not None:
                tb.set_group(first_tf)
            else:
                first_tf = tb
                tb.set_active(True)
            tb.connect("toggled", self._on_trash_filter_toggled, code)
            self._trash_buttons[code] = tb
            self._trash_bar.append(tb)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        self._trash_bar.append(spacer)

        empty_trash_btn = Gtk.Button(label=_("Empty Trash"))
        empty_trash_btn.add_css_class("destructive-action")
        empty_trash_btn.connect("clicked", self._on_empty_trash)
        self._trash_bar.append(empty_trash_btn)
        page.append(self._trash_bar)

        # Task list scroll container
        list_scroll = Gtk.ScrolledWindow()
        list_scroll.set_vexpand(True)
        list_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._tasks_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._tasks_box.add_css_class("edge-task-list")
        self._tasks_box.set_margin_top(4)
        self._tasks_box.set_margin_bottom(8)
        list_drag = Gtk.GestureDrag.new()
        list_drag.set_button(1)
        list_drag.connect("drag-begin", self._on_list_drag_begin)
        list_drag.connect("drag-update", self._on_list_drag_update)
        list_drag.connect("drag-end", self._on_list_drag_end)
        self._tasks_box.add_controller(list_drag)
        list_scroll.set_child(self._tasks_box)
        page.append(list_scroll)
        self._lists_bar.set_visible(self._active_view == "lists")
        self._trash_bar.set_visible(self._active_view == "trash")
        return page

    def _build_clear_confirm_popover(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        lbl = Gtk.Label(label=_("Clear all unsaved text?"))
        box.append(lbl)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_row.set_halign(Gtk.Align.END)

        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.add_css_class("flat")
        cancel_btn.connect("clicked", lambda _b: pop.popdown())
        btn_row.append(cancel_btn)

        clear_btn = Gtk.Button(label=_("Clear"))
        clear_btn.add_css_class("destructive-action")
        clear_btn.connect("clicked", lambda _b: (pop.popdown(), self._clear_quick_add()))
        btn_row.append(clear_btn)

        box.append(btn_row)
        pop.set_child(box)
        return pop

    def _on_view_bar_scroll(
        self,
        _ctrl: Gtk.EventControllerScroll,
        _dx: float,
        dy: float,
    ) -> bool:
        if dy == 0.0:
            return False
        hadj = self._view_scroll.get_hadjustment()
        if hadj is None or hadj.get_upper() <= hadj.get_page_size():
            return False
        hadj.set_value(hadj.get_value() + dy * 48.0)
        return True

    def _rebuild_view_bar(self) -> None:
        child = self._view_bar.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._view_bar.remove(child)
            child = nxt
        labels = dict(_SMART_VIEWS)
        raw_visible = self._config.get("visible_views")
        visible_codes: list[str] = []
        if isinstance(raw_visible, list):
            for c in raw_visible:
                if isinstance(c, str) and c in labels and c not in visible_codes:
                    visible_codes.append(c)
        if not visible_codes:
            visible_codes = [c for c, _l in _SMART_VIEWS]

        if self._active_view not in visible_codes:
            self._active_view = visible_codes[0]

        self._view_buttons = {}
        first_btn: Optional[Gtk.ToggleButton] = None
        for code in visible_codes:
            btn = Gtk.ToggleButton(label=labels[code])
            btn.add_css_class("edge-view-pill")
            btn.add_css_class("flat")
            if first_btn is not None:
                btn.set_group(first_btn)
            else:
                first_btn = btn
            if code == self._active_view:
                btn.set_active(True)
            btn.connect("toggled", self._on_view_toggled, code)
            self._view_buttons[code] = btn
            self._view_bar.append(btn)

    def _on_pin_toggled(self, btn: Gtk.ToggleButton) -> None:
        if self._setting_pin:
            return
        new_pinned = bool(btn.get_active())
        self._pinned = new_pinned
        btn.set_tooltip_text(
            _("Unpin and return to screen edge")
            if new_pinned
            else _("Pin panel open (movable & resizable window)")
        )
        if self._on_pinned_changed is not None:
            self._on_pinned_changed(new_pinned)

    def _setup_keys(self) -> None:
        key_ctrl = Gtk.EventControllerKey.new()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

    def _on_key_pressed(self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, _state: Any) -> bool:
        if keyval == Gdk.KEY_Escape:
            cur = self._stack.get_visible_child_name()
            if cur in ("places", "templates"):
                self._return_from_subview()
            elif cur != "main":
                self._show_main_page()
            elif not self._pinned:
                self._on_close()
            return True
        return False

    def _apply_layer_config(self) -> None:
        edge = str(self._config.get("edge") or "right").lower()
        if edge not in ("right", "left", "top", "bottom"):
            edge = "right"
        for name in ("right", "left", "top", "bottom"):
            self._shell.remove_css_class(f"edge-{name}")
        self._shell.add_css_class(f"edge-{edge}")

        width = max(320, min(900, int(self._config.get("drawer_width", 430))))
        height = max(320, min(1200, int(self._config.get("drawer_height", 560))))
        pos = str(self._config.get("drawer_position") or "center").lower()
        if pos not in ("center", "start", "end", "fill", "custom"):
            pos = "center"
        offset_pct = max(0, min(100, int(self._config.get("drawer_offset_pct", 50))))

        monitor = layer_shell.pick_monitor(self._config)
        geom = monitor.get_geometry() if monitor is not None else None
        handle_thickness = max(3, int(self._config.get("handle_thickness", 6)))
        edge_margin = max(20, handle_thickness + 16) if self._handle_preview else 6
        margins: dict[layer_shell.Edge, int] = {layer_shell.parse_edge(edge): edge_margin}
        anchor_cross_start = False
        anchor_cross_end = False

        if edge in ("left", "right"):
            self._shell.set_hexpand(False)
            self._frame_box.set_hexpand(False)
            if pos == "fill":
                anchor_cross_start = True
                anchor_cross_end = True
                margins[layer_shell.Edge.TOP] = 8
                margins[layer_shell.Edge.BOTTOM] = 8
                self._shell.set_size_request(width, -1)
                self._shell.set_vexpand(True)
                self._frame_box.set_vexpand(True)
                self.set_resizable(True)
            else:
                self.set_resizable(False)
                self._shell.set_vexpand(False)
                self._frame_box.set_vexpand(False)
                self._shell.set_size_request(width, height)
                if pos == "start":
                    anchor_cross_start = True
                    margins[layer_shell.Edge.TOP] = 10
                elif pos == "end":
                    anchor_cross_end = True
                    margins[layer_shell.Edge.BOTTOM] = 10
                elif pos == "custom" and geom is not None and geom.height > 0:
                    anchor_cross_start = True
                    total_h = height + 16
                    max_top = max(6, geom.height - total_h - 6)
                    top = int((geom.height - total_h) * (offset_pct / 100.0))
                    margins[layer_shell.Edge.TOP] = max(6, min(max_top, top))
        else:
            self._shell.set_vexpand(False)
            self._frame_box.set_vexpand(False)
            if pos == "fill":
                anchor_cross_start = True
                anchor_cross_end = True
                margins[layer_shell.Edge.LEFT] = 8
                margins[layer_shell.Edge.RIGHT] = 8
                self._shell.set_size_request(-1, height)
                self._shell.set_hexpand(True)
                self._frame_box.set_hexpand(True)
                self.set_resizable(True)
            else:
                self.set_resizable(False)
                self._shell.set_hexpand(False)
                self._frame_box.set_hexpand(False)
                self._shell.set_size_request(width, height)
                if pos == "start":
                    anchor_cross_start = True
                    margins[layer_shell.Edge.LEFT] = 10
                elif pos == "end":
                    anchor_cross_end = True
                    margins[layer_shell.Edge.RIGHT] = 10
                elif pos == "custom" and geom is not None and geom.width > 0:
                    anchor_cross_start = True
                    total_w = width + 16
                    max_left = max(6, geom.width - total_w - 6)
                    left = int((geom.width - total_w) * (offset_pct / 100.0))
                    margins[layer_shell.Edge.LEFT] = max(6, min(max_left, left))

        layer_shell.configure_edge_window(
            self,
            edge,
            layer=layer_shell.Layer.OVERLAY,
            keyboard_mode=(
                layer_shell.KeyboardMode.ON_DEMAND
                if self._pinned
                else layer_shell.KeyboardMode.EXCLUSIVE
            ),
            namespace="peektabdo-drawer",
            margins=margins,
            anchor_cross_start=anchor_cross_start,
            anchor_cross_end=anchor_cross_end,
            monitor=monitor,
        )
        self.queue_resize()

    def _on_stack_page_changed(self, *_args: Any) -> None:
        preview = self._is_open and (self._stack.get_visible_child_name() == "settings")
        if preview == self._handle_preview:
            return
        self._handle_preview = preview
        if not preview and self._on_indicator_preview_changed is not None:
            self._on_indicator_preview_changed(None)
        if not self._detached:
            self._apply_layer_config()
        if self._on_handle_preview_changed is not None:
            self._on_handle_preview_changed(preview)

    def reconfigure(self, config: dict[str, Any]) -> None:
        prev_view = self._active_view
        self._config = dict(config)
        self._rebuild_view_bar()
        if not self._detached:
            self._apply_layer_config()
        if self._active_view != prev_view:
            self._lists_bar.set_visible(self._active_view == "lists")
            self._trash_bar.set_visible(self._active_view == "trash")
            self.refresh_tasks()

    def set_connected(self, connected: bool) -> None:
        self._connected = connected
        self._offline_banner.set_visible(not connected)
        if self._settings_view is not None:
            self._settings_view.update_status(connected)
        if connected:
            self.refresh_all()

    def _apply_slide_progress(self, progress: float) -> None:
        self._slide_progress = max(0.0, min(1.0, float(progress)))
        rem = 1.0 - self._slide_progress
        edge = str(self._config.get("edge") or "right").lower()
        w = max(self._frame_box.get_width(), max(320, int(self._config.get("drawer_width", 430))) + 16)
        h = max(self._frame_box.get_height(), max(320, int(self._config.get("drawer_height", 560))) + 16)
        dx = 0.0
        dy = 0.0
        if edge == "right":
            dx = (w + 16) * rem
        elif edge == "left":
            dx = -(w + 16) * rem
        elif edge == "top":
            dy = -(h + 16) * rem
        elif edge == "bottom":
            dy = (h + 16) * rem
        alpha = 0.0 if self._slide_progress <= 0.001 else min(1.0, (self._slide_progress ** 0.55) * 1.12)
        self._frame_box.set_slide(dx, dy, alpha)

    def _start_slide_animation(
        self,
        *,
        target_progress: float,
        duration_ms: int,
        easing: Adw.Easing,
        on_done: Optional[Callable[[], None]] = None,
    ) -> None:
        self._slide_anim_gen += 1
        gen = self._slide_anim_gen
        if self._slide_anim is not None:
            self._slide_anim.pause()
            self._slide_anim = None

        target = Adw.CallbackAnimationTarget.new(self._apply_slide_progress)
        anim = Adw.TimedAnimation.new(
            self._frame_box,
            self._slide_progress,
            target_progress,
            duration_ms,
            target,
        )
        anim.set_easing(easing)

        def _done(_anim: Adw.Animation) -> None:
            if gen != self._slide_anim_gen:
                return
            self._slide_anim = None
            if on_done is not None:
                on_done()

        anim.connect("done", _done)
        self._slide_anim = anim
        anim.play()

    def _trigger_open_anim(self) -> bool:
        self._open_anim_timer = None
        if self._is_open:
            self._start_slide_animation(
                target_progress=1.0,
                duration_ms=240,
                easing=Adw.Easing.EASE_OUT_CUBIC,
            )
        return False

    def open_drawer(
        self,
        *,
        focus_quick_add: bool = False,
        view: Optional[str] = None,
        task_id: Optional[str] = None,
        skip_anim: bool = False,
    ) -> None:
        if self._hide_timer is not None:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = None
        if self._open_anim_timer is not None:
            GLib.source_remove(self._open_anim_timer)
            self._open_anim_timer = None
        if not self._detached and not layer_shell.is_layer_window(self):
            self._apply_layer_config()
        if view and view in self._view_buttons:
            self._view_buttons[view].set_active(True)
        self._lists_bar.set_visible(self._active_view == "lists")
        self._trash_bar.set_visible(self._active_view == "trash")
        was_open = self._is_open
        self._is_open = True
        self._hidden_emitted = False
        self._show_main_page()
        if self._detached or skip_anim:
            self._apply_slide_progress(1.0)
            self.present()
        else:
            if not was_open and self._slide_progress <= 0.001:
                self._apply_slide_progress(0.0)
            self.present()
            self._open_anim_timer = GLib.timeout_add(16, self._trigger_open_anim)
        self.refresh_all()
        if task_id:
            self._open_task_by_id(task_id)
        elif focus_quick_add:
            GLib.idle_add(lambda: (self._quick_entry.grab_focus(), False)[1])

    def _open_task_by_id(self, task_id: str) -> None:
        for existing in self._tasks:
            if existing.get("id") == task_id:
                self._open_editor(existing)
                return

        def _loaded(res: Any, err: Optional[Exception]) -> None:
            if self._destroyed:
                return
            if err is not None or not isinstance(res, dict):
                self.show_toast(_("Task not found"))
                return
            if self._is_open:
                self._open_editor(res)

        self._client.get_task(task_id, _loaded)

    def close_drawer(self) -> None:
        if not self._is_open and self._hide_timer is not None:
            return
        self._is_open = False
        if self._open_anim_timer is not None:
            GLib.source_remove(self._open_anim_timer)
            self._open_anim_timer = None
        if self._hide_timer is not None:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = None
        if self._detached:
            self._finish_hide()
            return
        self._start_slide_animation(
            target_progress=0.0,
            duration_ms=230,
            easing=Adw.Easing.EASE_IN_OUT_CUBIC,
            on_done=self._finish_hide,
        )
        self._hide_timer = GLib.timeout_add(360, self._finish_hide)

    def _finish_hide(self) -> bool:
        if self._hide_timer is not None:
            GLib.source_remove(self._hide_timer)
            self._hide_timer = None
        if not self._is_open and not self._hidden_emitted and not self._suppress_hidden:
            self._hidden_emitted = True
            if self._on_hidden is not None:
                self._on_hidden()
        return False

    def show_toast(self, message: str, *, undo_callback: Optional[Callable[[], None]] = None) -> None:
        toast = Adw.Toast(title=message, timeout=5)
        if undo_callback is not None:
            toast.set_button_label(_("Undo"))
            toast.connect("button-clicked", lambda *_a: undo_callback())
        self._toast_overlay.add_toast(toast)

    def _show_main_page(self) -> None:
        self._stack.set_visible_child_name("main")

    def _open_editor(self, task: dict[str, Any]) -> None:
        self._editor.load_task(task, lists=self._lists, tags=self._tags, places=self._places)
        task_id = str(task.get("id") or "")
        if task_id and task_id in self._editor_drafts:
            self._editor.apply_draft(self._editor_drafts[task_id])
            self.show_toast(_("Restored unsaved draft"))
        self._stack.set_visible_child_name("editor")

    def _open_new_task_editor(self) -> None:
        raw_text = self._quick_entry.get_text().strip()
        raw_desc = self._quick_desc_entry.get_text().strip()
        initial: dict[str, Any] = {"description": raw_desc}
        if raw_text:
            parsed = parse_task_input(raw_text)
            initial["title"] = parsed.title or raw_text
            if parsed.due_at:
                initial["due_at"] = parsed.due_at
                initial["all_day"] = parsed.all_day
            if parsed.end_at:
                initial["end_at"] = parsed.end_at
            if parsed.rrule:
                initial["rrule"] = parsed.rrule
                initial["recurrence_mode"] = parsed.recurrence_mode
            if parsed.tags:
                initial["tags"] = [{"name": t} for t in parsed.tags]
            if parsed.priority is not None:
                initial["priority"] = parsed.priority
            if parsed.nag_enabled:
                initial["nag_enabled"] = True
            if parsed.list_name:
                target_list = parsed.list_name.lower()
                for lst in self._lists:
                    if str(lst.get("name") or "").lower() == target_list:
                        initial["list_id"] = lst.get("id")
                        break
            if parsed.place_name:
                target_place = parsed.place_name.lower()
                for pl in self._places:
                    if str(pl.get("name") or "").lower() == target_place:
                        initial["place_id"] = pl.get("id")
                        break
        elif self._active_view == "lists" and self._selected_list_id:
            initial["list_id"] = self._selected_list_id

        self._editor.load_new_task(
            initial,
            lists=self._lists,
            tags=self._tags,
            places=self._places,
            from_quick_add=bool(raw_text or raw_desc),
        )
        if not raw_text and not raw_desc and NEW_TASK_DRAFT_ID in self._editor_drafts:
            self._editor.apply_draft(self._editor_drafts[NEW_TASK_DRAFT_ID])
            self.show_toast(_("Restored unsaved draft"))
        self._stack.set_visible_child_name("editor")
        GLib.idle_add(lambda: (self._editor.focus_title(), False)[1])

    def _on_task_created_from_editor(self, _task: dict[str, Any], from_quick_add: bool) -> None:
        if from_quick_add:
            self._clear_quick_add()
        self.refresh_all()

    def add_pending_file_attachment(self, target: str, label: str) -> None:
        self._editor.add_pending_file_attachment(target, label)

    def export_ui_state(self) -> dict[str, Any]:
        """Snapshot active view, filters, drafts, and current stack page for window swap."""
        cur_page = self._stack.get_visible_child_name() or "main"
        return {
            "active_view": self._active_view,
            "stack_page": cur_page,
            "subview_return_page": self._subview_return_page,
            "editor_state": self._editor.export_editor_state() if cur_page == "editor" else None,
            "quick_draft": self.get_quick_draft(),
            "search_query": self._search_query,
            "selected_priority": self._selected_priority,
            "selected_tag": self._selected_tag,
            "selected_list_id": self._selected_list_id,
            "trash_filter": self._trash_filter,
            "lists": list(self._lists),
            "tags": list(self._tags),
            "places": list(self._places),
        }

    def restore_ui_state(self, state: dict[str, Any]) -> None:
        """Restore a state produced by export_ui_state()."""
        if state.get("lists"):
            self._lists = list(state["lists"])
        if state.get("tags"):
            self._tags = list(state["tags"])
        if state.get("places"):
            self._places = list(state["places"])
        if isinstance(state.get("quick_draft"), dict):
            self._quick_draft = dict(state["quick_draft"])
            self._restore_quick_draft()
        self._selected_list_id = state.get("selected_list_id")
        self._selected_tag = state.get("selected_tag")
        self._selected_priority = state.get("selected_priority")
        self._trash_filter = str(state.get("trash_filter") or "all")
        self._search_query = str(state.get("search_query") or "")
        self._subview_return_page = str(state.get("subview_return_page") or "main")
        self._updating_filters = True
        try:
            prio_idx = 0
            for idx, (val, _lbl) in enumerate(_PRIO_FILTERS):
                if val == self._selected_priority:
                    prio_idx = idx
                    break
            self._prio_dropdown.set_selected(prio_idx)
            if self._trash_filter in self._trash_buttons:
                self._trash_buttons[self._trash_filter].set_active(True)
        finally:
            self._updating_filters = False
        if self._search_query:
            self._search_entry.set_text(self._search_query)

        view = str(state.get("active_view") or self._active_view)
        if view in self._view_buttons:
            self._view_buttons[view].set_active(True)
        self._lists_bar.set_visible(self._active_view == "lists")
        self._trash_bar.set_visible(self._active_view == "trash")

        page = str(state.get("stack_page") or "main")
        if page == "editor" and isinstance(state.get("editor_state"), dict):
            self._editor.restore_editor_state(
                state["editor_state"],
                lists=self._lists,
                tags=self._tags,
                places=self._places,
            )
            self._stack.set_visible_child_name("editor")
        elif page == "settings":
            self._open_settings_dialog()
        elif page == "guide":
            self._open_guide_dialog()
        elif page == "places":
            self._open_places_dialog(return_to=self._subview_return_page)
        elif page == "templates":
            self._open_templates_dialog(return_to=self._subview_return_page)
        else:
            self._show_main_page()

    # ------------------------------------------------------------------
    # Data Refresh
    # ------------------------------------------------------------------

    def refresh_all(self) -> None:
        self.refresh_metadata()
        self.refresh_tasks()
        self._client.pomodoro_status(self._on_pomodoro_response)

    def refresh_metadata(self) -> None:
        self._client.list_lists(self._on_lists_loaded)
        self._client.list_tags(self._on_tags_loaded)
        self._client.list_places(self._on_places_loaded)

    def refresh_tasks(self) -> None:
        view_param: Optional[str] = self._active_view
        list_id = self._selected_list_id if self._active_view == "lists" else None
        if self._active_view == "lists":
            view_param = None

        self._client.list_tasks(
            self._on_tasks_loaded,
            view=view_param,
            list_id=list_id,
            tag=self._selected_tag,
            query=self._search_query or None,
            priority=self._selected_priority,
            trash_filter=self._trash_filter if self._active_view == "trash" else None,
        )

    def _on_lists_loaded(self, data: Any, err: Optional[Exception]) -> None:
        if self._destroyed or err is not None:
            return
        self._lists = data if isinstance(data, list) else (data or {}).get("lists", [])
        names = [_("All Lists")] + [str(lst.get("name") or "") for lst in self._lists]
        prev = self._selected_list_id
        self._updating_filters = True
        try:
            self._lists_dropdown.set_model(Gtk.StringList.new(names))
            idx = 0
            if prev:
                for i, lst in enumerate(self._lists):
                    if lst.get("id") == prev:
                        idx = i + 1
                        break
            if idx == 0:
                self._selected_list_id = None
            self._lists_dropdown.set_selected(idx)
        finally:
            self._updating_filters = False

    def _on_tags_loaded(self, data: Any, err: Optional[Exception]) -> None:
        if self._destroyed or err is not None:
            return
        self._tags = data if isinstance(data, list) else (data or {}).get("tags", [])
        self._tag_names = [str(t.get("name")) for t in self._tags if t.get("name")]
        names = [_("All Tags")] + [f"#{n}" for n in self._tag_names]
        prev = self._selected_tag
        self._updating_filters = True
        try:
            self._tag_dropdown.set_model(Gtk.StringList.new(names))
            idx = 0
            if prev and prev in self._tag_names:
                idx = self._tag_names.index(prev) + 1
            else:
                self._selected_tag = None
            self._tag_dropdown.set_selected(idx)
        finally:
            self._updating_filters = False

    def _on_places_loaded(self, data: Any, err: Optional[Exception]) -> None:
        if self._destroyed or err is not None:
            return
        self._places = data if isinstance(data, list) else (data or {}).get("places", [])

    def _on_tasks_loaded(self, data: Any, err: Optional[Exception]) -> None:
        if self._destroyed or err is not None:
            return
        self._tasks = data if isinstance(data, list) else (data or {}).get("tasks", [])
        self._render_tasks()
        self._emit_indicators()

    def _on_pomodoro_response(self, data: Any, err: Optional[Exception]) -> None:
        if self._destroyed or err is not None or not isinstance(data, dict):
            return
        self.apply_pomodoro_status(data)

    def apply_pomodoro_status(self, status: dict[str, Any]) -> None:
        self._pomodoro_state = status
        task_id = status.get("task_id")
        task_title = ""
        if task_id:
            for t in self._tasks:
                if t.get("id") == task_id:
                    task_title = str(t.get("title") or "")
                    break
        self._pomodoro_bar.update_state(status, task_title=task_title)
        self._emit_indicators()

    def _emit_indicators(self) -> None:
        now = datetime.now().astimezone()
        local_today = now.date()
        urgent = False
        for t in self._tasks:
            if t.get("status") != "active":
                continue
            if t.get("nag_enabled"):
                urgent = True
                break
            due = t.get("due_at")
            if due:
                try:
                    dt = datetime.fromisoformat(str(due))
                    if t.get("all_day"):
                        if dt.date() < local_today:
                            urgent = True
                            break
                    else:
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=now.tzinfo)
                        else:
                            dt = dt.astimezone()
                        if dt < now:
                            urgent = True
                            break
                except ValueError:
                    pass
        pomo_active = self._pomodoro_state.get("phase", "idle") != "idle"
        self._on_indicators_changed(urgent, pomo_active)

    def _render_tasks(self) -> None:
        child = self._tasks_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._tasks_box.remove(child)
            child = nxt

        if not self._tasks:
            msg = (
                _("Trash is empty.")
                if self._active_view == "trash"
                else _("No tasks here yet. Add one above!")
            )
            empty = Gtk.Label(label=msg)
            empty.add_css_class("edge-empty-label")
            self._tasks_box.append(empty)
            return

        places_by_id = {str(p.get("id")): p for p in self._places if p.get("id")}
        is_trash = self._active_view == "trash"

        for task in self._tasks:
            row = TaskRow(
                task,
                is_trash=is_trash,
                places_by_id=places_by_id,
                on_toggle_complete=self._toggle_task_complete,
                on_open_editor=self._open_editor,
                on_toggle_checklist=self._toggle_checklist_item,
                on_start_pomodoro=self._start_pomodoro,
                on_restore=self._restore_task,
                on_delete_permanent=self._delete_permanent,
                on_reorder_drop=self._reorder_drop,
            )
            self._tasks_box.append(row)

    # ------------------------------------------------------------------
    # Quick Add NLP & Draft Persistence
    # ------------------------------------------------------------------

    def get_quick_draft(self) -> dict[str, Any]:
        return {
            "text": self._quick_entry.get_text(),
            "description": self._quick_desc_entry.get_text(),
            "desc_open": bool(self._desc_toggle.get_active()),
        }

    def get_editor_draft_snapshot(self) -> Optional[tuple[str, dict[str, str]]]:
        if self._stack.get_visible_child_name() == "editor":
            return self._editor.get_draft_snapshot()
        return None

    def _restore_quick_draft(self) -> None:
        self._restoring_draft = True
        try:
            text = str(self._quick_draft.get("text") or "")
            desc = str(self._quick_draft.get("description") or "")
            desc_open = bool(self._quick_draft.get("desc_open", False)) or bool(desc)
            self._quick_entry.set_text(text)
            self._quick_desc_entry.set_text(desc)
            self._desc_toggle.set_active(desc_open)
            self._quick_desc_revealer.set_reveal_child(desc_open)
        finally:
            self._restoring_draft = False
        self._update_quick_clear_visibility()
        if self._quick_entry.get_text().strip():
            self._update_nlp_preview()

    def _update_quick_clear_visibility(self) -> None:
        has_text = bool(self._quick_entry.get_text() or self._quick_desc_entry.get_text())
        self._quick_clear_btn.set_visible(has_text)

    def _save_quick_draft(self) -> None:
        if not self._restoring_draft and self._on_quick_draft_changed is not None:
            self._on_quick_draft_changed(self.get_quick_draft())

    def _on_desc_toggle_changed(self, btn: Gtk.ToggleButton) -> None:
        self._quick_desc_revealer.set_reveal_child(bool(btn.get_active()))
        self._save_quick_draft()

    def _on_quick_desc_changed(self, *_args: Any) -> None:
        self._update_quick_clear_visibility()
        self._save_quick_draft()

    def _on_quick_changed(self, *_args: Any) -> None:
        self._update_quick_clear_visibility()
        self._save_quick_draft()
        if self._nlp_timer is not None:
            GLib.source_remove(self._nlp_timer)
        self._nlp_timer = GLib.timeout_add(90, self._update_nlp_preview)

    def _clear_quick_add(self) -> None:
        if self._nlp_timer is not None:
            GLib.source_remove(self._nlp_timer)
            self._nlp_timer = None
        self._restoring_draft = True
        try:
            self._quick_entry.set_text("")
            self._quick_desc_entry.set_text("")
            self._desc_toggle.set_active(False)
            self._quick_desc_revealer.set_reveal_child(False)
        finally:
            self._restoring_draft = False
        child = self._token_flow.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._token_flow.remove(child)
            child = nxt
        self._token_flow.set_visible(False)
        self._update_quick_clear_visibility()
        self._save_quick_draft()

    def _update_nlp_preview(self) -> bool:
        self._nlp_timer = None
        child = self._token_flow.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._token_flow.remove(child)
            child = nxt

        text = self._quick_entry.get_text().strip()
        if not text:
            self._token_flow.set_visible(False)
            return False

        parsed = parse_task_input(text)
        if not parsed.tokens:
            self._token_flow.set_visible(False)
            return False

        self._token_flow.set_visible(True)
        for tok in parsed.tokens:
            chip = Gtk.Label(label=tok.label)
            chip.add_css_class("edge-token-chip")
            if tok.kind in ("priority", "nag", "place"):
                chip.add_css_class(tok.kind)
            self._token_flow.append(chip)
        return False

    def _on_quick_submit(self, *_args: Any) -> None:
        if self._quick_submitting:
            return
        raw = self._quick_entry.get_text().strip()
        if not raw:
            return
        desc = self._quick_desc_entry.get_text().strip()
        parsed = parse_task_input(raw)

        payload: dict[str, Any] = {
            "text": raw,
            "title": parsed.title or raw,
            "description": desc,
        }
        if parsed.due_at:
            payload["due_at"] = parsed.due_at
            payload["all_day"] = parsed.all_day
        if parsed.end_at:
            payload["end_at"] = parsed.end_at
        if parsed.rrule:
            payload["rrule"] = parsed.rrule
            payload["recurrence_mode"] = parsed.recurrence_mode
        if parsed.tags:
            payload["tags"] = parsed.tags
        if parsed.priority is not None:
            payload["priority"] = parsed.priority
        if parsed.nag_enabled:
            payload["nag_enabled"] = True
        if self._active_view == "lists" and self._selected_list_id and not parsed.list_name:
            payload["list_id"] = self._selected_list_id

        self._quick_submitting = True
        self._quick_entry.set_sensitive(False)
        self._quick_desc_entry.set_sensitive(False)

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if self._destroyed:
                return
            self._quick_submitting = False
            self._quick_entry.set_sensitive(True)
            self._quick_desc_entry.set_sensitive(True)
            if err is not None:
                self.show_toast(_("Failed to create task"))
                return
            self._clear_quick_add()
            self.refresh_all()

        self._client.create_task(payload, _done)

    # ------------------------------------------------------------------
    # Filters & Views
    # ------------------------------------------------------------------

    def _on_view_toggled(self, btn: Gtk.ToggleButton, code: str) -> None:
        if not btn.get_active():
            return
        self._active_view = code if code in dict(_SMART_VIEWS) else "today"
        self._lists_bar.set_visible(self._active_view == "lists")
        self._trash_bar.set_visible(self._active_view == "trash")
        self.refresh_tasks()

    def _on_search_changed(self, *_args: Any) -> None:
        if self._search_timer is not None:
            GLib.source_remove(self._search_timer)
        self._search_timer = GLib.timeout_add(160, self._apply_search)

    def _apply_search(self) -> bool:
        self._search_timer = None
        self._search_query = self._search_entry.get_text().strip()
        self.refresh_tasks()
        return False

    def _on_filter_changed(self, *_args: Any) -> None:
        if self._updating_filters:
            return
        p_idx = int(self._prio_dropdown.get_selected())
        self._selected_priority = (
            _PRIO_FILTERS[p_idx][0] if 0 <= p_idx < len(_PRIO_FILTERS) else None
        )
        t_idx = int(self._tag_dropdown.get_selected())
        if 0 < t_idx <= len(self._tag_names):
            self._selected_tag = self._tag_names[t_idx - 1]
        else:
            self._selected_tag = None
        self.refresh_tasks()

    def _on_list_filter_changed(self, *_args: Any) -> None:
        if self._updating_filters:
            return
        idx = int(self._lists_dropdown.get_selected())
        if 0 < idx <= len(self._lists):
            self._selected_list_id = str(self._lists[idx - 1].get("id") or "") or None
        else:
            self._selected_list_id = None
        self.refresh_tasks()

    def _on_create_list(self, entry: Gtk.Entry, popover: Gtk.Popover) -> None:
        name = entry.get_text().strip()
        if not name:
            return
        entry.set_text("")
        popover.popdown()

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self.show_toast(_("Failed to create list"))
                return
            self.refresh_metadata()

        self._client.create_list({"name": name}, _done)

    def _on_trash_filter_toggled(self, btn: Gtk.ToggleButton, code: str) -> None:
        if not btn.get_active():
            return
        self._trash_filter = code
        self.refresh_tasks()

    def _on_empty_trash(self, *_args: Any) -> None:
        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self.show_toast(_("Failed to empty trash"))
                return
            self.show_toast(_("Trash emptied"))
            self.refresh_tasks()

        self._client.empty_trash(self._trash_filter, _done)

    # ------------------------------------------------------------------
    # Task Actions
    # ------------------------------------------------------------------

    def _toggle_task_complete(self, task: dict[str, Any], completed: bool) -> None:
        task_id = str(task.get("id") or "")
        if not task_id:
            return
        is_recurring = bool(task.get("rrule"))

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self.show_toast(_("Failed to update task"))
                return
            if completed and not is_recurring:
                self.show_toast(
                    _("Task completed"),
                    undo_callback=lambda: self._undo_complete(task_id),
                )
            elif completed and is_recurring:
                self.show_toast(_("Occurrence completed"))
            self.refresh_tasks()

        if completed:
            self._client.complete_task(task_id, _done)
        else:
            self._client.uncheck_task(task_id, _done)

    def _undo_complete(self, task_id: str) -> None:
        def _done(_res: Any, _err: Optional[Exception]) -> None:
            self.refresh_tasks()

        self._client.restore_task(task_id, _done)

    def _toggle_checklist_item(self, task: dict[str, Any], item: dict[str, Any], checked: bool) -> None:
        item_id = str(item.get("id") or "")
        if not item_id:
            return
        item["checked"] = checked
        self._client.update_checklist_item(item_id, {"checked": checked}, lambda *_: self.refresh_tasks())

    def _start_pomodoro(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("id") or "") or None
        self._client.pomodoro_start(task_id, self._on_pomodoro_response)

    def _trash_task(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("id") or "")
        if not task_id:
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self.show_toast(_("Failed to trash task"))
                return
            self._show_main_page()
            self.show_toast(
                _("Moved to Trash"),
                undo_callback=lambda: self._client.restore_task(task_id, lambda *_: self.refresh_tasks()),
            )
            self.refresh_tasks()

        self._client.delete_task(task_id, permanent=False, callback=_done)

    def _restore_task(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("id") or "")
        if not task_id:
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self.show_toast(_("Failed to restore task"))
                return
            self._show_main_page()
            self.show_toast(_("Task restored"))
            self.refresh_tasks()

        self._client.restore_task(task_id, _done)

    def _delete_permanent(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("id") or "")
        if not task_id:
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self.show_toast(_("Failed to delete task"))
                return
            self._show_main_page()
            self.show_toast(_("Task deleted permanently"))
            self.refresh_tasks()

        self._client.delete_task(task_id, permanent=True, callback=_done)

    def _find_task_row_at(self, x: float, y: float) -> tuple[Optional[TaskRow], bool]:
        picked = self._tasks_box.pick(x, y, Gtk.PickFlags.DEFAULT)
        hit_control = False
        node: Optional[Gtk.Widget] = picked
        while node is not None and node is not self._tasks_box:
            if isinstance(node, TaskRow):
                return (node, hit_control)
            if isinstance(node, (Gtk.Button, Gtk.CheckButton, Gtk.Entry, Gtk.Switch, Gtk.ToggleButton)):
                hit_control = True
            node = node.get_parent()
        return (None, hit_control)

    def _find_task_row_by_y(self, y: float) -> Optional[TaskRow]:
        rows: list[tuple[TaskRow, float, float]] = []
        child = self._tasks_box.get_first_child()
        while child is not None:
            if isinstance(child, TaskRow):
                ok, rect = child.compute_bounds(self._tasks_box)
                if ok:
                    top = float(rect.get_y())
                    bottom = top + float(rect.get_height())
                    rows.append((child, top, bottom))
            child = child.get_next_sibling()
        if not rows:
            return None
        for row, top, bottom in rows:
            if top <= y <= bottom:
                return row
        if y < rows[0][1]:
            return rows[0][0]
        return rows[-1][0]

    def _on_list_drag_begin(self, _gesture: Gtk.GestureDrag, start_x: float, start_y: float) -> None:
        self._drag_source_row = None
        self._drag_target_row = None
        self._drag_active = False
        if self._active_view == "trash" or len(self._tasks) < 2:
            return
        row, hit_control = self._find_task_row_at(start_x, start_y)
        if row is None or hit_control:
            return
        self._drag_source_row = row
        self._drag_start_y = start_y

    def _on_list_drag_update(self, _gesture: Gtk.GestureDrag, _offset_x: float, offset_y: float) -> None:
        src = self._drag_source_row
        if src is None:
            return
        if not self._drag_active:
            if abs(offset_y) <= 8.0:
                return
            self._drag_active = True
            src.cancel_click()
            src.set_dragging(True)
            self._tasks_box.set_cursor_from_name("grabbing")

        target = self._find_task_row_by_y(self._drag_start_y + offset_y)
        if target is src:
            target = None
        if target is not self._drag_target_row:
            if self._drag_target_row is not None:
                self._drag_target_row.set_drop_target(False)
            self._drag_target_row = target
            if target is not None:
                target.set_drop_target(True)

    def _on_list_drag_end(self, _gesture: Gtk.GestureDrag, _offset_x: float, _offset_y: float) -> None:
        src = self._drag_source_row
        tgt = self._drag_target_row
        was_active = self._drag_active
        self._drag_source_row = None
        self._drag_target_row = None
        self._drag_active = False
        self._tasks_box.set_cursor(None)
        if tgt is not None:
            tgt.set_drop_target(False)
        if src is not None and was_active:
            if tgt is not None and tgt is not src:
                self._reorder_drop(src.task_id, tgt.task_id)
            GLib.idle_add(lambda r=src: (r.set_dragging(False), False)[1])

    def _reorder_drop(self, source_id: str, target_id: str) -> None:
        ids = [str(t.get("id")) for t in self._tasks if t.get("id")]
        if source_id not in ids or target_id not in ids or source_id == target_id:
            return
        tgt_idx = ids.index(target_id)
        ids.remove(source_id)
        ids.insert(tgt_idx, source_id)
        by_id = {str(t.get("id")): t for t in self._tasks if t.get("id")}
        self._tasks = [by_id[tid] for tid in ids if tid in by_id]
        self._render_tasks()
        def _reorder_done(_res: Any, err: Optional[Exception]) -> None:
            if self._destroyed:
                return
            if err is not None:
                self.show_toast(_("Failed to reorder tasks"))
                self.refresh_tasks()

        self._client.reorder_tasks(ids, _reorder_done)

    # ------------------------------------------------------------------
    # Dialogs & Import/Export
    # ------------------------------------------------------------------

    def _return_from_subview(self) -> None:
        target = self._subview_return_page or "main"
        self._subview_return_page = "main"
        self._stack.set_visible_child_name(target)

    def _open_places_dialog(self, *, return_to: str = "main") -> None:
        self._subview_return_page = return_to
        if self._places_view is None:
            self._places_view = PlacesView(
                self._client,
                on_back=self._return_from_subview,
                on_changed=self.refresh_all,
                on_toast=self.show_toast,
            )
            self._stack.add_named(self._places_view, "places")
        else:
            self._places_view.refresh()
        self._stack.set_visible_child_name("places")

    def _open_templates_dialog(self, *, return_to: str = "main") -> None:
        self._subview_return_page = return_to
        if self._templates_view is None:
            self._templates_view = TemplatesView(
                self._client,
                on_back=self._return_from_subview,
                on_instantiated=lambda: (self._show_main_page(), self.refresh_tasks()),
                on_toast=self.show_toast,
            )
            self._stack.add_named(self._templates_view, "templates")
        else:
            self._templates_view.refresh()
        self._stack.set_visible_child_name("templates")

    def _open_guide_dialog(self) -> None:
        if self._guide_view is None:
            self._guide_view = GuideView(
                on_back=self._show_main_page,
                on_open_settings=self._open_settings_dialog,
            )
            self._stack.add_named(self._guide_view, "guide")
        self._stack.set_visible_child_name("guide")

    def _open_settings_dialog(self) -> None:
        if self._settings_view is None:
            self._settings_view = SettingsView(
                self._client,
                self._config,
                on_back=self._show_main_page,
                on_config_updated=self._on_config_updated,
                on_export_requested=self._export_format,
                on_import_requested=self._import_format,
                on_toast=self.show_toast,
                on_open_places=lambda: self._open_places_dialog(return_to="settings"),
                on_open_templates=lambda: self._open_templates_dialog(return_to="settings"),
                on_indicator_preview_changed=self._on_indicator_preview_changed,
            )
            self._stack.add_named(self._settings_view, "settings")
        self._settings_view.update_status(self._connected)
        self._stack.set_visible_child_name("settings")

    def _export_format(self, fmt: str) -> None:
        if self._on_external_io is not None:
            self._on_external_io("export", fmt)
            return
        ext = "md" if fmt == "markdown" else fmt
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Export PeekTabDo Data"))
        dialog.set_initial_name(f"peektabdo-export.{ext}")
        dialog.save(None, None, self._on_export_file_chosen, fmt)

    def _on_export_file_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, fmt: str) -> None:
        try:
            gfile = dialog.save_finish(result)
        except Exception:
            return
        if gfile is None or not gfile.get_path():
            return
        out_path = Path(gfile.get_path())

        def _done(data: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self.show_toast(_("Export failed"))
                return
            if isinstance(data, dict):
                text = json.dumps(data, indent=2)
            elif isinstance(data, str):
                text = data
            else:
                text = str(data or "")
            try:
                atomic_write_text(out_path, text, mode=0o600)
                self.show_toast(_("Exported to {name}").format(name=out_path.name))
            except OSError:
                self.show_toast(_("Failed to write export file"))

        self._client.export_data(fmt, _done)

    def _import_format(self, fmt: str) -> None:
        if self._on_external_io is not None:
            self._on_external_io("import", fmt)
            return
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Import PeekTabDo Data"))
        dialog.open(None, None, self._on_import_file_chosen, fmt)

    def _on_import_file_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, fmt: str) -> None:
        try:
            gfile = dialog.open_finish(result)
        except Exception:
            return
        if gfile is None or not gfile.get_path():
            return
        in_path = Path(gfile.get_path())
        try:
            content = in_path.read_text(encoding="utf-8")
        except OSError:
            self.show_toast(_("Failed to read import file"))
            return

        def _done(_data: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self.show_toast(_("Import failed"))
                return
            self.show_toast(_("Imported {name}").format(name=in_path.name))
            self.refresh_all()

        self._client.import_data(fmt, content, _done)
