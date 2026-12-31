"""In-drawer Settings view for PeekTabDo with Edge Positioning & Visual Appearance.

Author: AtomicDonuts
"""

from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, GLib, Gtk  # type: ignore

from .. import app_meta
from ..config import (
    DEFAULT_SNOOZE_PRESETS,
    VALID_VIEW_CODES,
    get_default_token_path,
    normalize_snooze_spec,
)
from ..i18n import _
from ..notifications import format_snooze_label
from .client import ApiClient

_VIEW_LABELS: dict[str, str] = {
    "today": _("Today"),
    "upcoming": _("Upcoming"),
    "inbox": _("Inbox"),
    "places": _("Places"),
    "habits": _("Habits"),
    "lists": _("Lists"),
    "completed": _("Completed"),
    "trash": _("Trash"),
}

_EDGES = [
    ("right", _("Right")),
    ("left", _("Left")),
    ("top", _("Top")),
    ("bottom", _("Bottom")),
]
_DRAWER_POSITIONS = [
    ("center", _("Center")),
    ("start", _("Start (Top / Left)")),
    ("end", _("End (Bottom / Right)")),
    ("fill", _("Fill edge")),
    ("custom", _("Custom (%)")),
]
_COLOR_SCHEMES = [
    ("system", _("System")),
    ("light", _("Light")),
    ("dark", _("Dark")),
]
_INDICATOR_STYLES = [
    ("outline", _("Glowing outline")),
    ("dot", _("Micro dot")),
    ("none", _("Off")),
]
_SWATCH_PALETTE: list[tuple[str, str]] = [
    ("#3584e4", _("Adwaita Blue")),
    ("#6366f1", _("Indigo")),
    ("#9141ac", _("Purple")),
    ("#e01b6a", _("Rose")),
    ("#e01b24", _("Adwaita Red")),
    ("#e66100", _("Coral")),
    ("#f6a609", _("Warm Gold")),
    ("#e5a50a", _("Amber")),
    ("#2ec27e", _("Emerald")),
    ("#1aa6a6", _("Teal")),
    ("#0ea5e9", _("Cyan")),
    ("#5e5c64", _("Graphite")),
]
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _contrast_fg(hex_color: str) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#111111" if lum > 0.58 else "#ffffff"


class SettingsView(Gtk.Box):
    """Inline drawer settings view with tabbed sections and live preview."""

    def __init__(
        self,
        client: ApiClient,
        config: dict[str, Any],
        *,
        on_back: Callable[[], None],
        on_config_updated: Callable[[dict[str, Any]], None],
        on_export_requested: Callable[[str], None],
        on_import_requested: Callable[[str], None],
        on_toast: Optional[Callable[[str], None]] = None,
        on_open_places: Optional[Callable[[], None]] = None,
        on_open_templates: Optional[Callable[[], None]] = None,
        on_indicator_preview_changed: Optional[Callable[[Optional[str]], None]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._client = client
        self._config = copy.deepcopy(config)
        self._last_saved_config = copy.deepcopy(config)
        self._destroyed = False
        self._on_back = on_back
        self._on_config_updated = on_config_updated
        self._on_export_requested = on_export_requested
        self._on_import_requested = on_import_requested
        self._on_toast = on_toast
        self._on_open_places = on_open_places
        self._on_open_templates = on_open_templates
        self._on_indicator_preview_changed = on_indicator_preview_changed

        self._loading = True
        self._pending_patch: dict[str, Any] = {}
        self._debounce_source: Optional[int] = None
        self._status_row: Optional[Adw.ActionRow] = None
        self._swatch_providers: list[Gtk.CssProvider] = []
        self._accent_swatches: dict[str, Gtk.Button] = {}
        self._handle_swatches: dict[str, Gtk.Button] = {}
        self._urgent_swatches: dict[str, Gtk.Button] = {}
        self._pomo_swatches: dict[str, Gtk.Button] = {}
        self._ind_preview_buttons: dict[Optional[str], Gtk.ToggleButton] = {}
        self._accent_hex_entry: Optional[Gtk.Entry] = None
        self._handle_hex_entry: Optional[Gtk.Entry] = None
        self._urgent_hex_entry: Optional[Gtk.Entry] = None
        self._pomo_hex_entry: Optional[Gtk.Entry] = None
        self._drawer_offset_row: Optional[Adw.SpinRow] = None

        self._build_ui()
        self._loading = False
        self._load_sync_providers()
        self.connect("destroy", self._on_destroy)

    def _on_destroy(self, *_args: Any) -> None:
        self._destroyed = True
        if self._on_indicator_preview_changed is not None:
            self._on_indicator_preview_changed(None)
        if self._debounce_source is not None:
            GLib.source_remove(self._debounce_source)
            self._debounce_source = None
            self._flush_pending_patch()

    def _toast(self, msg: str) -> None:
        if self._on_toast is not None:
            self._on_toast(msg)

    def _build_ui(self) -> None:
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.add_css_class("edge-subview-header")

        back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        back_btn.add_css_class("flat")
        back_btn.set_tooltip_text(_("Back (Esc)"))
        back_btn.connect("clicked", lambda _b: self._on_back_clicked())
        header.append(back_btn)

        title = Gtk.Label(label=_("Settings"), xalign=0.0)
        title.add_css_class("edge-drawer-title")
        title.set_hexpand(True)
        header.append(title)
        hdr_handle = Gtk.WindowHandle()
        hdr_handle.set_child(header)
        self.append(hdr_handle)

        # Compact section tabs
        tab_scroll = Gtk.ScrolledWindow()
        tab_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        tab_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        tab_bar.add_css_class("edge-view-bar")

        self._tab_stack = Gtk.Stack()
        self._tab_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._tab_stack.set_transition_duration(140)
        self._tab_stack.set_vexpand(True)

        tabs = [
            ("edge", _("Edge")),
            ("appearance", _("Appearance")),
            ("tasks", _("Tasks")),
            ("focus", _("Focus & Wi-Fi")),
            ("api", _("API & About")),
        ]
        first_btn: Optional[Gtk.ToggleButton] = None
        for code, lbl in tabs:
            btn = Gtk.ToggleButton(label=lbl)
            btn.add_css_class("edge-view-pill")
            btn.add_css_class("flat")
            if first_btn is not None:
                btn.set_group(first_btn)
            else:
                first_btn = btn
                btn.set_active(True)
            btn.connect("toggled", self._on_tab_toggled, code)
            tab_bar.append(btn)

        tab_scroll.set_child(tab_bar)
        self.append(tab_scroll)

        self._tab_stack.add_named(self._wrap_scroll(self._build_edge_page()), "edge")
        self._tab_stack.add_named(self._wrap_scroll(self._build_appearance_page()), "appearance")
        self._tab_stack.add_named(self._wrap_scroll(self._build_tasks_page()), "tasks")
        self._tab_stack.add_named(self._wrap_scroll(self._build_focus_location_page()), "focus")
        self._tab_stack.add_named(self._wrap_scroll(self._build_api_sync_page()), "api")
        self.append(self._tab_stack)

    def _on_back_clicked(self) -> None:
        self._set_indicator_preview(None, update_buttons=True)
        if self._debounce_source is not None:
            GLib.source_remove(self._debounce_source)
            self._debounce_source = None
            self._flush_pending_patch()
        self._on_back()

    def _on_tab_toggled(self, btn: Gtk.ToggleButton, code: str) -> None:
        if btn.get_active():
            self._tab_stack.set_visible_child_name(code)

    @staticmethod
    def _wrap_scroll(child: Gtk.Widget) -> Gtk.ScrolledWindow:
        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_child(child)
        return scroll

    @staticmethod
    def _page_box() -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_start(14)
        box.set_margin_end(14)
        box.set_margin_top(10)
        box.set_margin_bottom(18)
        return box

    def _merge_patch(self, dst: dict[str, Any], src: dict[str, Any]) -> None:
        for key, val in src.items():
            if isinstance(val, dict) and isinstance(dst.get(key), dict):
                self._merge_patch(dst[key], val)
            elif isinstance(val, dict):
                dst[key] = dict(val)
            else:
                dst[key] = val

    def _patch(self, patch: dict[str, Any], *, debounce: bool = False) -> None:
        if self._loading:
            return
        # Optimistically apply locally for instant live visual preview
        self._merge_patch(self._config, patch)
        self._on_config_updated(dict(self._config))

        if "api" in patch and isinstance(patch["api"], dict):
            if "http_enabled" in patch["api"] or "port" in patch["api"]:
                self._toast(_("Restart the daemon to apply HTTP API changes"))
        if debounce:
            self._merge_patch(self._pending_patch, patch)
            if self._debounce_source is not None:
                GLib.source_remove(self._debounce_source)
            self._debounce_source = GLib.timeout_add(150, self._flush_pending_patch)
            return
        self._send_patch(patch)

    def _flush_pending_patch(self) -> bool:
        self._debounce_source = None
        if not self._pending_patch:
            return False
        patch = self._pending_patch
        self._pending_patch = {}
        self._send_patch(patch)
        return False

    def _rebuild_pages(self) -> None:
        active = self._tab_stack.get_visible_child_name() or "edge"
        self._loading = True
        try:
            for name in ("edge", "appearance", "tasks", "focus", "api"):
                child = self._tab_stack.get_child_by_name(name)
                if child is not None:
                    self._tab_stack.remove(child)
            self._tab_stack.add_named(self._wrap_scroll(self._build_edge_page()), "edge")
            self._tab_stack.add_named(self._wrap_scroll(self._build_appearance_page()), "appearance")
            self._tab_stack.add_named(self._wrap_scroll(self._build_tasks_page()), "tasks")
            self._tab_stack.add_named(self._wrap_scroll(self._build_focus_location_page()), "focus")
            self._tab_stack.add_named(self._wrap_scroll(self._build_api_sync_page()), "api")
            self._tab_stack.set_visible_child_name(active)
        finally:
            self._loading = False
        self._load_sync_providers()

    def _send_patch(self, patch: dict[str, Any]) -> None:
        def _done(res: Any, err: Optional[Exception]) -> None:
            if self._destroyed:
                return
            if err is not None:
                self._config = copy.deepcopy(self._last_saved_config)
                self._on_config_updated(copy.deepcopy(self._config))
                self._rebuild_pages()
                self._toast(_("Failed to save setting"))
                return
            if isinstance(res, dict):
                self._config = copy.deepcopy(res)
                self._last_saved_config = copy.deepcopy(res)
                self._on_config_updated(copy.deepcopy(res))

        self._client.patch_config(patch, _done)

    def update_status(self, connected: bool) -> None:
        """Update the daemon connection status row live."""
        if self._status_row is not None:
            self._status_row.set_subtitle(
                _("Connected") if connected else _("Disconnected (retrying...)")
            )

    # ------------------------------------------------------------------
    # Edge & Position page
    # ------------------------------------------------------------------

    def _build_edge_page(self) -> Gtk.Box:
        box = self._page_box()

        pos_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Edge & Drawer Position")))

        edge_row = Adw.ComboRow(title=_("Screen edge"))
        edge_row.set_model(Gtk.StringList.new([lbl for _, lbl in _EDGES]))
        cur_edge = str(self._config.get("edge") or "right")
        edge_row.set_selected(next((i for i, (c, _) in enumerate(_EDGES) if c == cur_edge), 0))
        edge_row.connect(
            "notify::selected",
            lambda r, _p: self._patch({"edge": _EDGES[int(r.get_selected())][0]}),
        )
        pos_group.add(edge_row)

        drawer_pos_row = Adw.ComboRow(title=_("Drawer position along edge"))
        drawer_pos_row.set_model(Gtk.StringList.new([lbl for _, lbl in _DRAWER_POSITIONS]))
        cur_pos = str(self._config.get("drawer_position") or "center")
        pos_idx = next((i for i, (c, _) in enumerate(_DRAWER_POSITIONS) if c == cur_pos), 0)
        drawer_pos_row.set_selected(pos_idx)
        drawer_pos_row.connect("notify::selected", self._on_drawer_position_changed)
        pos_group.add(drawer_pos_row)

        self._drawer_offset_row = Adw.SpinRow.new_with_range(0, 100, 1)
        self._drawer_offset_row.set_title(_("Drawer offset (%)"))
        self._drawer_offset_row.set_value(float(self._config.get("drawer_offset_pct", 50)))
        self._drawer_offset_row.set_visible(cur_pos == "custom")
        self._drawer_offset_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"drawer_offset_pct": int(r.get_value())}, debounce=True),
        )
        pos_group.add(self._drawer_offset_row)

        dw_row = Adw.SpinRow.new_with_range(320, 900, 10)
        dw_row.set_title(_("Drawer width (px)"))
        dw_row.set_value(float(self._config.get("drawer_width", 430)))
        dw_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"drawer_width": int(r.get_value())}, debounce=True),
        )
        pos_group.add(dw_row)

        dh_row = Adw.SpinRow.new_with_range(320, 1200, 10)
        dh_row.set_title(_("Drawer height (px)"))
        dh_row.set_value(float(self._config.get("drawer_height", 560)))
        dh_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"drawer_height": int(r.get_value())}, debounce=True),
        )
        pos_group.add(dh_row)
        box.append(pos_group)

        handle_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Handle Appearance & Position")))

        offset_row = Adw.SpinRow.new_with_range(5, 95, 1)
        offset_row.set_title(_("Handle offset along edge (%)"))
        offset_row.set_value(float(self._config.get("handle_offset_pct", 50)))
        offset_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"handle_offset_pct": int(r.get_value())}, debounce=True),
        )
        handle_group.add(offset_row)

        len_row = Adw.SpinRow.new_with_range(40, 400, 5)
        len_row.set_title(_("Handle length (px)"))
        len_row.set_value(float(self._config.get("handle_length", 110)))
        len_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"handle_length": int(r.get_value())}, debounce=True),
        )
        handle_group.add(len_row)

        thick_row = Adw.SpinRow.new_with_range(3, 24, 1)
        thick_row.set_title(_("Handle thickness (px)"))
        thick_row.set_value(float(self._config.get("handle_thickness", 6)))
        thick_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"handle_thickness": int(r.get_value())}, debounce=True),
        )
        handle_group.add(thick_row)

        opacity_row = Adw.SpinRow.new_with_range(15, 100, 5)
        opacity_row.set_title(_("Handle opacity (%)"))
        opacity_row.set_value(float(self._config.get("handle_opacity", 0.65)) * 100.0)
        opacity_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"handle_opacity": round(r.get_value() / 100.0, 2)}, debounce=True),
        )
        handle_group.add(opacity_row)
        box.append(handle_group)

        return box

    def _on_drawer_position_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        pos = _DRAWER_POSITIONS[int(row.get_selected())][0]
        if self._drawer_offset_row is not None:
            self._drawer_offset_row.set_visible(pos == "custom")
        self._patch({"drawer_position": pos})

    # ------------------------------------------------------------------
    # Visual Appearance page
    # ------------------------------------------------------------------

    def _make_swatch_grid(
        self,
        current_hex: str,
        store: dict[str, Gtk.Button],
        on_pick: Callable[[str], None],
    ) -> Gtk.FlowBox:
        fb = Gtk.FlowBox()
        fb.set_selection_mode(Gtk.SelectionMode.NONE)
        fb.set_max_children_per_line(10)
        fb.set_min_children_per_line(5)
        fb.set_column_spacing(6)
        fb.set_row_spacing(6)
        fb.set_margin_start(8)
        fb.set_margin_end(8)
        fb.set_margin_top(6)
        fb.set_margin_bottom(6)

        for hex_col, name in _SWATCH_PALETTE:
            btn = Gtk.Button()
            btn.add_css_class("edge-color-swatch")
            btn.set_tooltip_text(f"{name} ({hex_col})")
            if hex_col.lower() == current_hex.lower():
                btn.add_css_class("selected")
            prov = Gtk.CssProvider()
            prov.load_from_string(
                f"button {{ background-color: {hex_col}; color: {_contrast_fg(hex_col)}; }}"
            )
            btn.get_style_context().add_provider(prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)
            self._swatch_providers.append(prov)
            btn.connect("clicked", lambda _b, c=hex_col: on_pick(c))
            fb.append(btn)
            store[hex_col.lower()] = btn
        return fb

    def _mark_selected_swatch(self, store: dict[str, Gtk.Button], hex_col: str) -> None:
        target = hex_col.lower()
        for col, btn in store.items():
            if col == target:
                btn.add_css_class("selected")
            else:
                btn.remove_css_class("selected")

    def _build_appearance_page(self) -> Gtk.Box:
        box = self._page_box()
        app = self._config.get("appearance") if isinstance(self._config.get("appearance"), dict) else {}

        theme_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Theme & Colors")))

        self._scheme_row = Adw.ComboRow(title=_("Color scheme"))
        self._scheme_row.set_model(Gtk.StringList.new([lbl for _, lbl in _COLOR_SCHEMES]))
        cur_scheme = str(app.get("color_scheme") or "system")
        self._scheme_row.set_selected(
            next((i for i, (c, _) in enumerate(_COLOR_SCHEMES) if c == cur_scheme), 0)
        )
        self._scheme_row.connect(
            "notify::selected",
            lambda r, _p: self._patch({"appearance": {"color_scheme": _COLOR_SCHEMES[int(r.get_selected())][0]}}),
        )
        theme_group.add(self._scheme_row)

        self._sys_accent_row = Adw.SwitchRow(
            title=_("Use system accent color"),
            subtitle=_("Disable to pick a custom accent color for PeekTabDo"),
        )
        use_sys_accent = bool(app.get("use_system_accent", True))
        self._sys_accent_row.set_active(use_sys_accent)
        theme_group.add(self._sys_accent_row)
        box.append(theme_group)

        # Accent color picker
        self._accent_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._accent_box.set_visible(not use_sys_accent)
        cur_accent = str(app.get("accent_color") or "#3584e4").lower()

        accent_lbl = Gtk.Label(label=_("Accent color"), xalign=0.0)
        accent_lbl.add_css_class("heading")
        self._accent_box.append(accent_lbl)

        self._accent_box.append(
            self._make_swatch_grid(cur_accent, self._accent_swatches, self._apply_accent_color)
        )
        accent_hex_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._accent_hex_entry = Gtk.Entry()
        self._accent_hex_entry.set_placeholder_text("#3584e4")
        self._accent_hex_entry.set_text(cur_accent)
        self._accent_hex_entry.set_hexpand(True)
        self._accent_hex_entry.connect("activate", lambda _e: self._on_accent_hex_apply())
        accent_hex_row.append(self._accent_hex_entry)
        accent_apply = Gtk.Button(label=_("Apply"))
        accent_apply.connect("clicked", lambda _b: self._on_accent_hex_apply())
        accent_hex_row.append(accent_apply)
        self._accent_box.append(accent_hex_row)
        box.append(self._accent_box)

        self._sys_accent_row.connect("notify::active", self._on_sys_accent_toggled)

        # Handle color picker
        handle_col_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Edge Handle Color")))
        self._custom_handle_row = Adw.SwitchRow(
            title=_("Custom handle color"),
            subtitle=_("Give the edge handle its own color independent of the accent"),
        )
        use_custom_handle = bool(app.get("use_custom_handle_color", False))
        self._custom_handle_row.set_active(use_custom_handle)
        handle_col_group.add(self._custom_handle_row)
        box.append(handle_col_group)

        self._handle_col_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._handle_col_box.set_visible(use_custom_handle)
        cur_handle = str(app.get("handle_color") or "#3584e4").lower()
        self._handle_col_box.append(
            self._make_swatch_grid(cur_handle, self._handle_swatches, self._apply_handle_color)
        )
        handle_hex_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._handle_hex_entry = Gtk.Entry()
        self._handle_hex_entry.set_placeholder_text("#3584e4")
        self._handle_hex_entry.set_text(cur_handle)
        self._handle_hex_entry.set_hexpand(True)
        self._handle_hex_entry.connect("activate", lambda _e: self._on_handle_hex_apply())
        handle_hex_row.append(self._handle_hex_entry)
        handle_apply = Gtk.Button(label=_("Apply"))
        handle_apply.connect("clicked", lambda _b: self._on_handle_hex_apply())
        handle_hex_row.append(handle_apply)
        self._handle_col_box.append(handle_hex_row)
        box.append(self._handle_col_box)

        self._custom_handle_row.connect("notify::active", self._on_custom_handle_toggled)

        # Edge Handle Status Indicator
        ind_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Edge Handle Indicator")))

        cur_ind_style = str(app.get("indicator_style") or "outline").lower()
        if cur_ind_style not in ("outline", "dot", "none"):
            cur_ind_style = "outline"
        self._ind_style_row = Adw.ComboRow(title=_("Indicator style"))
        self._ind_style_row.set_model(Gtk.StringList.new([lbl for _, lbl in _INDICATOR_STYLES]))
        self._ind_style_row.set_selected(
            next((i for i, (c, _) in enumerate(_INDICATOR_STYLES) if c == cur_ind_style), 0)
        )
        self._ind_style_row.connect("notify::selected", self._on_indicator_style_changed)
        ind_group.add(self._ind_style_row)

        self._ind_glow_row = Adw.SwitchRow(
            title=_("Soft halo glow"),
            subtitle=_("Add a subtle diffused halo around the illuminated outline"),
        )
        self._ind_glow_row.set_active(bool(app.get("indicator_glow", True)))
        self._ind_glow_row.set_visible(cur_ind_style == "outline")
        self._ind_glow_row.connect(
            "notify::active",
            lambda r, _p: self._patch({"appearance": {"indicator_glow": bool(r.get_active())}}),
        )
        ind_group.add(self._ind_glow_row)

        self._ind_preview_row = Adw.ActionRow(
            title=_("Preview on handle"),
            subtitle=_("Temporarily show a state on the edge handle while customizing"),
        )
        preview_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        preview_box.set_valign(Gtk.Align.CENTER)
        first_pv: Optional[Gtk.ToggleButton] = None
        for mode, lbl in ((None, _("Live")), ("urgent", _("Urgent")), ("pomodoro", _("Pomodoro"))):
            pb = Gtk.ToggleButton(label=lbl)
            pb.add_css_class("edge-view-pill")
            pb.add_css_class("flat")
            if first_pv is not None:
                pb.set_group(first_pv)
            else:
                first_pv = pb
                pb.set_active(True)
            pb.connect("toggled", self._on_ind_preview_toggled, mode)
            self._ind_preview_buttons[mode] = pb
            preview_box.append(pb)
        self._ind_preview_row.add_suffix(preview_box)
        self._ind_preview_row.set_visible(cur_ind_style != "none")
        ind_group.add(self._ind_preview_row)
        box.append(ind_group)

        self._ind_colors_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._ind_colors_box.set_visible(cur_ind_style != "none")

        cur_urgent = str(app.get("urgent_indicator_color") or "#e01b24").lower()
        urgent_lbl = Gtk.Label(label=_("Urgent indicator color (overdue / Nag)"), xalign=0.0)
        urgent_lbl.add_css_class("heading")
        self._ind_colors_box.append(urgent_lbl)
        self._ind_colors_box.append(
            self._make_swatch_grid(cur_urgent, self._urgent_swatches, self._apply_urgent_color)
        )
        urgent_hex_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._urgent_hex_entry = Gtk.Entry()
        self._urgent_hex_entry.set_placeholder_text("#e01b24")
        self._urgent_hex_entry.set_text(cur_urgent)
        self._urgent_hex_entry.set_hexpand(True)
        self._urgent_hex_entry.connect("activate", lambda _e: self._on_urgent_hex_apply())
        urgent_hex_row.append(self._urgent_hex_entry)
        urgent_apply = Gtk.Button(label=_("Apply"))
        urgent_apply.connect("clicked", lambda _b: self._on_urgent_hex_apply())
        urgent_hex_row.append(urgent_apply)
        self._ind_colors_box.append(urgent_hex_row)

        cur_pomo = str(app.get("pomodoro_indicator_color") or "#f6a609").lower()
        pomo_lbl = Gtk.Label(label=_("Pomodoro indicator color (active timer)"), xalign=0.0)
        pomo_lbl.add_css_class("heading")
        self._ind_colors_box.append(pomo_lbl)
        self._ind_colors_box.append(
            self._make_swatch_grid(cur_pomo, self._pomo_swatches, self._apply_pomo_color)
        )
        pomo_hex_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._pomo_hex_entry = Gtk.Entry()
        self._pomo_hex_entry.set_placeholder_text("#f6a609")
        self._pomo_hex_entry.set_text(cur_pomo)
        self._pomo_hex_entry.set_hexpand(True)
        self._pomo_hex_entry.connect("activate", lambda _e: self._on_pomo_hex_apply())
        pomo_hex_row.append(self._pomo_hex_entry)
        pomo_apply = Gtk.Button(label=_("Apply"))
        pomo_apply.connect("clicked", lambda _b: self._on_pomo_hex_apply())
        pomo_hex_row.append(pomo_apply)
        self._ind_colors_box.append(pomo_hex_row)

        box.append(self._ind_colors_box)

        # Drawer surface sliders
        surf_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Surface & Backdrop")))

        self._drawer_opacity_row = Adw.SpinRow.new_with_range(50, 100, 2)
        self._drawer_opacity_row.set_title(_("Drawer opacity (%)"))
        self._drawer_opacity_row.set_value(float(app.get("drawer_opacity", 0.96)) * 100.0)
        self._drawer_opacity_row.connect(
            "notify::value",
            lambda r, _p: self._patch(
                {"appearance": {"drawer_opacity": round(r.get_value() / 100.0, 2)}}, debounce=True
            ),
        )
        surf_group.add(self._drawer_opacity_row)

        self._radius_row = Adw.SpinRow.new_with_range(0, 28, 1)
        self._radius_row.set_title(_("Corner radius (px)"))
        self._radius_row.set_value(float(app.get("drawer_radius", 16)))
        self._radius_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"appearance": {"drawer_radius": int(r.get_value())}}, debounce=True),
        )
        surf_group.add(self._radius_row)

        self._backdrop_row = Adw.SpinRow.new_with_range(1, 50, 1)
        self._backdrop_row.set_title(_("Backdrop dim (%)"))
        self._backdrop_row.set_subtitle(_("Subtle darkening behind the open drawer"))
        self._backdrop_row.set_value(float(app.get("backdrop_dim", 0.02)) * 100.0)
        self._backdrop_row.connect(
            "notify::value",
            lambda r, _p: self._patch(
                {"appearance": {"backdrop_dim": round(r.get_value() / 100.0, 2)}}, debounce=True
            ),
        )
        surf_group.add(self._backdrop_row)
        box.append(surf_group)

        reset_btn = Gtk.Button(label=_("Reset Appearance to Defaults"))
        reset_btn.add_css_class("flat")
        reset_btn.connect("clicked", self._on_reset_appearance)
        box.append(reset_btn)

        return box

    def _on_sys_accent_toggled(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        use_sys = bool(row.get_active())
        self._accent_box.set_visible(not use_sys)
        self._patch({"appearance": {"use_system_accent": use_sys}})

    def _on_custom_handle_toggled(self, row: Adw.SwitchRow, _pspec: Any) -> None:
        use_custom = bool(row.get_active())
        self._handle_col_box.set_visible(use_custom)
        self._patch({"appearance": {"use_custom_handle_color": use_custom}})

    def _on_indicator_style_changed(self, row: Adw.ComboRow, _pspec: Any) -> None:
        style = _INDICATOR_STYLES[int(row.get_selected())][0]
        self._ind_glow_row.set_visible(style == "outline")
        self._ind_preview_row.set_visible(style != "none")
        self._ind_colors_box.set_visible(style != "none")
        if style == "none":
            self._set_indicator_preview(None, update_buttons=True)
        self._patch({"appearance": {"indicator_style": style}})

    def _on_ind_preview_toggled(self, btn: Gtk.ToggleButton, mode: Optional[str]) -> None:
        if btn.get_active() and not self._loading:
            self._set_indicator_preview(mode, update_buttons=False)

    def _set_indicator_preview(self, mode: Optional[str], *, update_buttons: bool = True) -> None:
        if update_buttons and mode in self._ind_preview_buttons:
            prev_loading = self._loading
            self._loading = True
            try:
                self._ind_preview_buttons[mode].set_active(True)
            finally:
                self._loading = prev_loading
        if self._on_indicator_preview_changed is not None:
            self._on_indicator_preview_changed(mode)

    def _apply_urgent_color(self, hex_col: str) -> None:
        col = hex_col.strip().lower()
        if not _HEX_RE.match(col):
            self._toast(_("Enter a valid hex color like #e01b24"))
            return
        if self._urgent_hex_entry is not None:
            self._urgent_hex_entry.set_text(col)
        self._mark_selected_swatch(self._urgent_swatches, col)
        self._patch({"appearance": {"urgent_indicator_color": col}})
        self._set_indicator_preview("urgent", update_buttons=True)

    def _on_urgent_hex_apply(self) -> None:
        if self._urgent_hex_entry is not None:
            self._apply_urgent_color(self._urgent_hex_entry.get_text())

    def _apply_pomo_color(self, hex_col: str) -> None:
        col = hex_col.strip().lower()
        if not _HEX_RE.match(col):
            self._toast(_("Enter a valid hex color like #f6a609"))
            return
        if self._pomo_hex_entry is not None:
            self._pomo_hex_entry.set_text(col)
        self._mark_selected_swatch(self._pomo_swatches, col)
        self._patch({"appearance": {"pomodoro_indicator_color": col}})
        self._set_indicator_preview("pomodoro", update_buttons=True)

    def _on_pomo_hex_apply(self) -> None:
        if self._pomo_hex_entry is not None:
            self._apply_pomo_color(self._pomo_hex_entry.get_text())

    def _apply_accent_color(self, hex_col: str) -> None:
        col = hex_col.strip().lower()
        if not _HEX_RE.match(col):
            self._toast(_("Enter a valid hex color like #3584e4"))
            return
        if self._accent_hex_entry is not None:
            self._accent_hex_entry.set_text(col)
        self._mark_selected_swatch(self._accent_swatches, col)
        self._patch({"appearance": {"accent_color": col, "use_system_accent": False}})

    def _on_accent_hex_apply(self) -> None:
        if self._accent_hex_entry is not None:
            self._apply_accent_color(self._accent_hex_entry.get_text())

    def _apply_handle_color(self, hex_col: str) -> None:
        col = hex_col.strip().lower()
        if not _HEX_RE.match(col):
            self._toast(_("Enter a valid hex color like #3584e4"))
            return
        if self._handle_hex_entry is not None:
            self._handle_hex_entry.set_text(col)
        self._mark_selected_swatch(self._handle_swatches, col)
        self._patch({"appearance": {"handle_color": col, "use_custom_handle_color": True}})

    def _on_handle_hex_apply(self) -> None:
        if self._handle_hex_entry is not None:
            self._apply_handle_color(self._handle_hex_entry.get_text())

    def _on_reset_appearance(self, *_args: Any) -> None:
        defaults = {
            "color_scheme": "system",
            "use_system_accent": True,
            "accent_color": "#3584e4",
            "use_custom_handle_color": False,
            "handle_color": "#3584e4",
            "indicator_style": "outline",
            "indicator_glow": True,
            "urgent_indicator_color": "#e01b24",
            "pomodoro_indicator_color": "#f6a609",
            "drawer_opacity": 0.96,
            "drawer_radius": 16,
            "backdrop_dim": 0.02,
        }
        self._loading = True
        try:
            self._scheme_row.set_selected(0)
            self._sys_accent_row.set_active(True)
            self._accent_box.set_visible(False)
            if self._accent_hex_entry is not None:
                self._accent_hex_entry.set_text("#3584e4")
            self._mark_selected_swatch(self._accent_swatches, "#3584e4")
            self._custom_handle_row.set_active(False)
            self._handle_col_box.set_visible(False)
            if self._handle_hex_entry is not None:
                self._handle_hex_entry.set_text("#3584e4")
            self._mark_selected_swatch(self._handle_swatches, "#3584e4")
            self._ind_style_row.set_selected(0)
            self._ind_glow_row.set_active(True)
            self._ind_glow_row.set_visible(True)
            self._ind_preview_row.set_visible(True)
            self._ind_colors_box.set_visible(True)
            if self._urgent_hex_entry is not None:
                self._urgent_hex_entry.set_text("#e01b24")
            self._mark_selected_swatch(self._urgent_swatches, "#e01b24")
            if self._pomo_hex_entry is not None:
                self._pomo_hex_entry.set_text("#f6a609")
            self._mark_selected_swatch(self._pomo_swatches, "#f6a609")
            self._drawer_opacity_row.set_value(96)
            self._radius_row.set_value(16)
            self._backdrop_row.set_value(2)
        finally:
            self._loading = False
        self._set_indicator_preview(None, update_buttons=True)
        self._patch({"appearance": defaults})
        self._toast(_("Appearance reset to defaults"))

    # ------------------------------------------------------------------
    # Tasks & Trash page
    # ------------------------------------------------------------------

    def _build_tasks_page(self) -> Gtk.Box:
        box = self._page_box()
        group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Tasks & Trash")))

        trash_mode_row = Adw.SwitchRow(
            title=_("Completed tasks move to Trash"),
            subtitle=_("Shows completed non-recurring tasks in Trash with a Completed badge"),
        )
        trash_mode_row.set_active(bool(self._config.get("trash_completed_mode", True)))
        trash_mode_row.connect(
            "notify::active",
            lambda r, _p: self._patch({"trash_completed_mode": bool(r.get_active())}),
        )
        group.add(trash_mode_row)

        retention_row = Adw.SpinRow.new_with_range(0, 3650, 1)
        retention_row.set_title(_("Trash retention (days)"))
        retention_row.set_subtitle(_("0 disables automatic trash purging"))
        retention_row.set_value(float(self._config.get("trash_retention_days", 30)))
        retention_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"trash_retention_days": int(r.get_value())}, debounce=True),
        )
        group.add(retention_row)

        nag_row = Adw.SpinRow.new_with_range(1, 1440, 1)
        nag_row.set_title(_("Default Nag interval (min)"))
        nag_row.set_value(float(self._config.get("nag_default_interval_min", 10)))
        nag_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"nag_default_interval_min": int(r.get_value())}, debounce=True),
        )
        group.add(nag_row)

        box.append(group)

        # View Tabs customization
        raw_visible = self._config.get("visible_views")
        vis_order: list[str] = []
        if isinstance(raw_visible, list):
            for c in raw_visible:
                if isinstance(c, str) and c in VALID_VIEW_CODES and c not in vis_order:
                    vis_order.append(c)
        if not vis_order:
            vis_order = list(VALID_VIEW_CODES)
        self._view_tabs_state: list[tuple[str, bool]] = [(c, True) for c in vis_order]
        for c in VALID_VIEW_CODES:
            if c not in vis_order:
                self._view_tabs_state.append((c, False))

        self._view_tabs_group = Adw.PreferencesGroup(
            title=_("View Tabs"),
            description=_("Choose which tabs appear in the panel and arrange their order."),
        )
        reset_views_btn = Gtk.Button(label=_("Reset"))
        reset_views_btn.add_css_class("flat")
        reset_views_btn.set_valign(Gtk.Align.CENTER)
        reset_views_btn.connect("clicked", lambda _b: self._reset_view_tabs())
        self._view_tabs_group.set_header_suffix(reset_views_btn)
        self._view_tab_rows: list[Gtk.Widget] = []
        self._rebuild_view_tab_rows()
        box.append(self._view_tabs_group)

        tmpl_group = Adw.PreferencesGroup(title=_("Templates"))
        tmpl_row = Adw.ActionRow(
            title=_("Saved Templates"),
            subtitle=_("Create tasks from reusable templates or remove old ones"),
            activatable=self._on_open_templates is not None,
        )
        tmpl_btn = Gtk.Button(label=_("Manage"))
        tmpl_btn.set_valign(Gtk.Align.CENTER)
        if self._on_open_templates is not None:
            tmpl_btn.connect("clicked", lambda _b: self._on_open_templates())
            tmpl_row.connect("activated", lambda _r: self._on_open_templates())
        else:
            tmpl_btn.set_sensitive(False)
        tmpl_row.add_suffix(tmpl_btn)
        tmpl_group.add(tmpl_row)
        box.append(tmpl_group)

        notif_cfg = (
            self._config.get("notifications")
            if isinstance(self._config.get("notifications"), dict)
            else {}
        )
        cur_presets = list(notif_cfg.get("snooze_presets") or DEFAULT_SNOOZE_PRESETS)
        n_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Notifications & Snooze")))

        nag_resume_row = Adw.SwitchRow(
            title=_("Resume Nag after snooze"),
            subtitle=_("Keep nagging repeatedly after a snoozed alert expires"),
        )
        nag_resume_row.set_active(bool(notif_cfg.get("nag_resume_after_snooze", True)))
        nag_resume_row.connect(
            "notify::active",
            lambda r, _p: self._patch({"notifications": {"nag_resume_after_snooze": bool(r.get_active())}}),
        )
        n_group.add(nag_resume_row)

        confirm_row = Adw.SwitchRow(
            title=_("Show action confirmation"),
            subtitle=_("Display a brief notice after clicking Complete or Snooze"),
        )
        confirm_row.set_active(bool(notif_cfg.get("confirm_actions", True)))
        confirm_row.connect(
            "notify::active",
            lambda r, _p: self._patch({"notifications": {"confirm_actions": bool(r.get_active())}}),
        )
        n_group.add(confirm_row)

        self._snooze_entry_row = Adw.EntryRow(title=_("Snooze presets (e.g. 15m, 1h, tomorrow)"))
        self._snooze_entry_row.set_text(", ".join(cur_presets))
        apply_snooze_btn = Gtk.Button(label=_("Apply"))
        apply_snooze_btn.set_valign(Gtk.Align.CENTER)
        apply_snooze_btn.connect("clicked", lambda _b: self._apply_snooze_presets())
        self._snooze_entry_row.add_suffix(apply_snooze_btn)
        self._snooze_entry_row.connect("entry-activated", lambda _r: self._apply_snooze_presets())
        n_group.add(self._snooze_entry_row)

        self._snooze_preview_row = Adw.ActionRow(
            title=_("Notification buttons preview"),
            subtitle=self._format_notif_preview(cur_presets),
        )
        n_group.add(self._snooze_preview_row)

        quick_row = Adw.ActionRow(title=_("Quick presets"))
        for label, presets in (
            ("5m / 15m / 1h", ["5m", "15m", "1h"]),
            ("15m / 1h / Tom", ["15m", "1h", "tomorrow"]),
            ("30m / 2h / Tom", ["30m", "2h", "tomorrow"]),
        ):
            qb = Gtk.Button(label=label)
            qb.add_css_class("flat")
            qb.set_valign(Gtk.Align.CENTER)
            qb.connect("clicked", lambda _b, p=presets: self._set_snooze_presets(p))
            quick_row.add_suffix(qb)
        n_group.add(quick_row)

        box.append(n_group)

        mcal_cfg = (
            self._config.get("mint_calendar")
            if isinstance(self._config.get("mint_calendar"), dict)
            else {}
        )
        m_group = Adw.PreferencesGroup(
            title=GLib.markup_escape_text(_("Mint Calendar")),
            description=GLib.markup_escape_text(
                _("Mirror dated reminders into a read-only 'PeekTabDo' calendar in Mint Calendar with notifications off.")
            ),
        )

        mcal_enabled_row = Adw.SwitchRow(
            title=_("Sync with Mint Calendar"),
            subtitle=_("Automatically updates when dated tasks change"),
        )
        mcal_enabled_row.set_active(bool(mcal_cfg.get("enabled", True)))
        mcal_enabled_row.connect(
            "notify::active",
            lambda r, _p: self._on_mcal_enabled_toggled(bool(r.get_active())),
        )
        m_group.add(mcal_enabled_row)

        mcal_keep_row = Adw.SwitchRow(
            title=_("Keep completed tasks in Calendar"),
            subtitle=_("Shows completed tasks with their original title"),
        )
        mcal_keep_row.set_active(bool(mcal_cfg.get("keep_completed", False)))
        mcal_keep_row.connect(
            "notify::active",
            lambda r, _p: self._patch({"mint_calendar": {"keep_completed": bool(r.get_active())}}),
        )
        m_group.add(mcal_keep_row)

        mcal_dur_row = Adw.SpinRow.new_with_range(5, 240, 5)
        mcal_dur_row.set_title(_("Default event duration (min)"))
        mcal_dur_row.set_value(float(mcal_cfg.get("default_duration_min", 15)))
        mcal_dur_row.connect(
            "notify::value",
            lambda r, _p: self._patch(
                {"mint_calendar": {"default_duration_min": int(r.get_value())}},
                debounce=True,
            ),
        )
        m_group.add(mcal_dur_row)

        self._mcal_status_row = Adw.ActionRow(
            title=_("Calendar status"),
            subtitle=_("Checking..."),
        )
        sync_btn = Gtk.Button(label=_("Sync now"))
        sync_btn.set_valign(Gtk.Align.CENTER)
        sync_btn.connect("clicked", lambda _b: self._on_mcal_sync_now())
        self._mcal_status_row.add_suffix(sync_btn)

        open_cal_btn = Gtk.Button(label=_("Open Calendar"))
        open_cal_btn.set_valign(Gtk.Align.CENTER)
        open_cal_btn.connect("clicked", lambda _b: self._on_open_mint_calendar())
        self._mcal_status_row.add_suffix(open_cal_btn)
        m_group.add(self._mcal_status_row)

        box.append(m_group)
        self._refresh_mcal_status()
        return box

    def _on_mcal_enabled_toggled(self, enabled: bool) -> None:
        self._patch({"mint_calendar": {"enabled": enabled}})
        GLib.timeout_add(450, self._refresh_mcal_status_once)

    def _refresh_mcal_status_once(self) -> bool:
        self._refresh_mcal_status()
        return False

    def _format_mcal_status(self, data: Any) -> str:
        if not isinstance(data, dict):
            return _("Unavailable")
        if not data.get("installed"):
            return _("Mint Calendar (Clockenstein) not found")
        if data.get("last_error"):
            return _("Sync error: {err}").format(err=str(data["last_error"]))
        if not data.get("enabled"):
            return _("Disabled")
        count = int(data.get("synced_events") or 0)
        return _("{count} event(s) synced").format(count=count)

    def _refresh_mcal_status(self) -> None:
        if not hasattr(self, "_mcal_status_row"):
            return

        def _done(data: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._mcal_status_row.set_subtitle(GLib.markup_escape_text(_("Unable to query status")))
                return
            self._mcal_status_row.set_subtitle(GLib.markup_escape_text(self._format_mcal_status(data)))

        self._client.calendar_status(_done)

    def _on_mcal_sync_now(self) -> None:
        def _done(data: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(_("Mint Calendar sync failed"))
                return
            self._mcal_status_row.set_subtitle(GLib.markup_escape_text(self._format_mcal_status(data)))
            self._toast(_("Mint Calendar synced"))

        self._client.calendar_sync(_done)

    def _on_open_mint_calendar(self) -> None:
        exe = shutil.which("clockenstein-calendar")
        if not exe:
            self._toast(_("Mint Calendar is not installed"))
            return
        env = dict(os.environ)
        ld_preload = env.get("LD_PRELOAD", "")
        if ld_preload:
            layer_base = os.path.basename(app_meta.LAYER_SHELL_SO)
            parts = [
                p
                for p in ld_preload.split(":")
                if p and p != app_meta.LAYER_SHELL_SO and os.path.basename(p) != layer_base
            ]
            if parts:
                env["LD_PRELOAD"] = ":".join(parts)
            else:
                env.pop("LD_PRELOAD", None)
        try:
            subprocess.Popen(
                [exe],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=env,
            )
        except OSError:
            self._toast(_("Failed to launch Mint Calendar"))

    def _rebuild_view_tab_rows(self) -> None:
        for old_row in self._view_tab_rows:
            self._view_tabs_group.remove(old_row)
        self._view_tab_rows = []
        total = len(self._view_tabs_state)
        for idx, (code, visible) in enumerate(self._view_tabs_state):
            row = Adw.ActionRow(title=GLib.markup_escape_text(_VIEW_LABELS.get(code, code.title())))
            up_btn = Gtk.Button.new_from_icon_name("go-up-symbolic")
            up_btn.add_css_class("flat")
            up_btn.set_valign(Gtk.Align.CENTER)
            up_btn.set_sensitive(idx > 0)
            up_btn.connect("clicked", lambda _b, i=idx: self._move_view_tab(i, -1))
            row.add_suffix(up_btn)

            dn_btn = Gtk.Button.new_from_icon_name("go-down-symbolic")
            dn_btn.add_css_class("flat")
            dn_btn.set_valign(Gtk.Align.CENTER)
            dn_btn.set_sensitive(idx < total - 1)
            dn_btn.connect("clicked", lambda _b, i=idx: self._move_view_tab(i, 1))
            row.add_suffix(dn_btn)

            sw = Gtk.Switch()
            sw.set_active(visible)
            sw.set_valign(Gtk.Align.CENTER)
            sw.connect("state-set", self._on_view_tab_toggled, idx)
            row.add_suffix(sw)

            self._view_tabs_group.add(row)
            self._view_tab_rows.append(row)

    def _commit_view_tabs(self) -> None:
        visible_codes = [code for code, vis in self._view_tabs_state if vis]
        if not visible_codes:
            return
        self._patch({"visible_views": visible_codes})

    def _on_view_tab_toggled(self, sw: Gtk.Switch, state: bool, idx: int) -> bool:
        code, cur = self._view_tabs_state[idx]
        if not state and sum(1 for _c, v in self._view_tabs_state if v) <= 1:
            self._toast(_("At least one view tab must remain visible"))
            sw.set_active(True)
            return True
        if cur != state:
            self._view_tabs_state[idx] = (code, bool(state))
            self._commit_view_tabs()
        return False

    def _move_view_tab(self, idx: int, delta: int) -> None:
        new_idx = idx + delta
        if new_idx < 0 or new_idx >= len(self._view_tabs_state):
            return
        self._view_tabs_state[idx], self._view_tabs_state[new_idx] = (
            self._view_tabs_state[new_idx],
            self._view_tabs_state[idx],
        )
        self._rebuild_view_tab_rows()
        self._commit_view_tabs()

    def _reset_view_tabs(self) -> None:
        self._view_tabs_state = [(c, True) for c in VALID_VIEW_CODES]
        self._rebuild_view_tab_rows()
        self._commit_view_tabs()
        self._toast(_("View tabs reset to defaults"))

    @staticmethod
    def _format_notif_preview(presets: list[str]) -> str:
        middle = [format_snooze_label(p) for p in presets]
        return " · ".join([_("Complete"), *middle, _("Open")])

    def _set_snooze_presets(self, presets: list[str]) -> None:
        self._snooze_entry_row.set_text(", ".join(presets))
        self._snooze_preview_row.set_subtitle(self._format_notif_preview(presets))
        self._patch({"notifications": {"snooze_presets": list(presets)}})

    def _apply_snooze_presets(self) -> None:
        raw = self._snooze_entry_row.get_text()
        tokens = [t.strip() for t in re.split(r"[,;\s]+", raw) if t.strip()]
        normalized: list[str] = []
        for tok in tokens:
            spec = normalize_snooze_spec(tok)
            if spec and spec not in normalized:
                normalized.append(spec)
            if len(normalized) >= 4:
                break
        if not normalized:
            self._toast(_("Use 1 to 4 presets like: 5m, 15m, 1h, 2d, tonight, tomorrow"))
            return
        self._set_snooze_presets(normalized)

    # ------------------------------------------------------------------
    # Focus & Location page
    # ------------------------------------------------------------------

    def _build_focus_location_page(self) -> Gtk.Box:
        box = self._page_box()
        pomo = self._config.get("pomodoro") if isinstance(self._config.get("pomodoro"), dict) else {}
        p_group = Adw.PreferencesGroup(title=_("Pomodoro Timer"))

        work_row = Adw.SpinRow.new_with_range(1, 180, 1)
        work_row.set_title(_("Focus duration (min)"))
        work_row.set_value(float(pomo.get("work_min", 25)))
        work_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"pomodoro": {"work_min": int(r.get_value())}}, debounce=True),
        )
        p_group.add(work_row)

        short_row = Adw.SpinRow.new_with_range(1, 60, 1)
        short_row.set_title(_("Short break (min)"))
        short_row.set_value(float(pomo.get("short_break_min", 5)))
        short_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"pomodoro": {"short_break_min": int(r.get_value())}}, debounce=True),
        )
        p_group.add(short_row)

        long_row = Adw.SpinRow.new_with_range(1, 120, 1)
        long_row.set_title(_("Long break (min)"))
        long_row.set_value(float(pomo.get("long_break_min", 15)))
        long_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"pomodoro": {"long_break_min": int(r.get_value())}}, debounce=True),
        )
        p_group.add(long_row)

        cycles_row = Adw.SpinRow.new_with_range(1, 12, 1)
        cycles_row.set_title(_("Cycles before long break"))
        cycles_row.set_value(float(pomo.get("cycles_before_long", 4)))
        cycles_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"pomodoro": {"cycles_before_long": int(r.get_value())}}, debounce=True),
        )
        p_group.add(cycles_row)
        box.append(p_group)

        loc = self._config.get("location") if isinstance(self._config.get("location"), dict) else {}
        l_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Location & Wi-Fi Triggers")))

        places_row = Adw.ActionRow(
            title=GLib.markup_escape_text(_("Saved Places & Wi-Fi Networks")),
            subtitle=_("Configure Wi-Fi SSIDs and geofences for location reminders"),
            activatable=self._on_open_places is not None,
        )
        places_btn = Gtk.Button(label=_("Manage"))
        places_btn.set_valign(Gtk.Align.CENTER)
        if self._on_open_places is not None:
            places_btn.connect("clicked", lambda _b: self._on_open_places())
            places_row.connect("activated", lambda _r: self._on_open_places())
        else:
            places_btn.set_sensitive(False)
        places_row.add_suffix(places_btn)
        l_group.add(places_row)

        wifi_row = Adw.SwitchRow(title=_("Enable Wi-Fi monitoring"))
        wifi_row.set_active(bool(loc.get("wifi_enabled", True)))
        wifi_row.connect("notify::active", lambda r, _p: self._patch({"location": {"wifi_enabled": bool(r.get_active())}}))
        l_group.add(wifi_row)

        geo_row = Adw.SwitchRow(title=_("Enable GeoClue2 GPS/location"))
        geo_row.set_active(bool(loc.get("geoclue_enabled", True)))
        geo_row.connect("notify::active", lambda r, _p: self._patch({"location": {"geoclue_enabled": bool(r.get_active())}}))
        l_group.add(geo_row)

        ip_row = Adw.SwitchRow(
            title=_("Allow IP geolocation fallback"),
            subtitle=_("Off by default for privacy."),
        )
        ip_row.set_active(bool(loc.get("ip_fallback_enabled", False)))
        ip_row.connect("notify::active", lambda r, _p: self._patch({"location": {"ip_fallback_enabled": bool(r.get_active())}}))
        l_group.add(ip_row)

        poll_row = Adw.SpinRow.new_with_range(5, 3600, 5)
        poll_row.set_title(_("Poll interval (seconds)"))
        poll_row.set_value(float(loc.get("poll_interval_sec", 60)))
        poll_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"location": {"poll_interval_sec": int(r.get_value())}}, debounce=True),
        )
        l_group.add(poll_row)

        deb_row = Adw.SpinRow.new_with_range(0, 120, 1)
        deb_row.set_title(_("Debounce delay (seconds)"))
        deb_row.set_value(float(loc.get("debounce_sec", 5)))
        deb_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"location": {"debounce_sec": int(r.get_value())}}, debounce=True),
        )
        l_group.add(deb_row)
        box.append(l_group)

        return box

    # ------------------------------------------------------------------
    # API, Sync & About page
    # ------------------------------------------------------------------

    def _build_api_sync_page(self) -> Gtk.Box:
        box = self._page_box()
        api = self._config.get("api") if isinstance(self._config.get("api"), dict) else {}
        a_group = Adw.PreferencesGroup(title=_("Local REST / SSE API"))

        self._status_row = Adw.ActionRow(
            title=_("Daemon status"),
            subtitle=_("Connected") if self._client.connected else _("Disconnected (retrying...)"),
        )
        a_group.add(self._status_row)

        http_row = Adw.SwitchRow(
            title=_("Enable local HTTP API"),
            subtitle=_("Listens only on 127.0.0.1 with Bearer token auth."),
        )
        http_row.set_active(bool(api.get("http_enabled", True)))
        http_row.connect("notify::active", lambda r, _p: self._patch({"api": {"http_enabled": bool(r.get_active())}}))
        a_group.add(http_row)

        port_row = Adw.SpinRow.new_with_range(1024, 65535, 1)
        port_row.set_title(_("HTTP port"))
        port_row.set_value(float(api.get("port", app_meta.DEFAULT_API_PORT)))
        port_row.connect(
            "notify::value",
            lambda r, _p: self._patch({"api": {"port": int(r.get_value())}}, debounce=True),
        )
        a_group.add(port_row)

        token_row = Adw.ActionRow(
            title=_("Bearer API Token"),
            subtitle=str(get_default_token_path()),
        )
        copy_btn = Gtk.Button(label=_("Copy Token"))
        copy_btn.set_valign(Gtk.Align.CENTER)
        copy_btn.connect("clicked", self._on_copy_token)
        token_row.add_suffix(copy_btn)
        a_group.add(token_row)
        box.append(a_group)

        self._sync_group = Adw.PreferencesGroup(
            title=_("Sync Providers"),
            description=_("Plugin-ready sync architecture. Providers can be connected here."),
        )
        box.append(self._sync_group)

        io_group = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Import & Export")))
        exp_row = Adw.ActionRow(title=_("Export data"))
        for fmt, label in (("json", "JSON"), ("ics", "ICS"), ("markdown", "MD")):
            btn = Gtk.Button(label=label)
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", lambda _b, f=fmt: self._on_export_requested(f))
            exp_row.add_suffix(btn)
        io_group.add(exp_row)

        imp_row = Adw.ActionRow(title=_("Import data"))
        for fmt, label in (("json", "JSON"), ("ics", "ICS")):
            btn = Gtk.Button(label=label)
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", lambda _b, f=fmt: self._on_import_requested(f))
            imp_row.add_suffix(btn)
        io_group.add(imp_row)
        box.append(io_group)

        about_group = Adw.PreferencesGroup(title=_("About"))
        app_row = Adw.ActionRow(
            title=app_meta.APP_NAME,
            subtitle=_("Version {v}").format(v=app_meta.VERSION),
        )
        icon_path = Path(__file__).resolve().parent / "icon.png"
        if icon_path.is_file():
            app_icon = Gtk.Image.new_from_file(str(icon_path))
        else:
            app_icon = Gtk.Image.new_from_icon_name(app_meta.APP_ID)
        app_icon.set_pixel_size(48)
        app_icon.set_valign(Gtk.Align.CENTER)
        app_row.add_prefix(app_icon)
        about_group.add(app_row)
        about_group.add(Adw.ActionRow(title=_("Author"), subtitle=app_meta.AUTHOR))
        about_group.add(Adw.ActionRow(title=_("License"), subtitle=_("MIT License")))
        about_group.add(Adw.ActionRow(title=_("App ID"), subtitle=app_meta.APP_ID))
        about_group.add(
            Adw.ActionRow(
                title=_("Description"),
                subtitle=_(app_meta.DESCRIPTION),
            )
        )
        box.append(about_group)
        return box

    def _on_copy_token(self, *_args: Any) -> None:
        token_path = get_default_token_path()
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError:
            self._toast(_("API token file not found"))
            return
        display = Gdk.Display.get_default()
        if display is None:
            return
        display.get_clipboard().set(token)
        self._toast(_("Bearer token copied to clipboard"))

    def _load_sync_providers(self) -> None:
        def _done(data: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._sync_group.add(Adw.ActionRow(title=_("Unable to query sync providers")))
                return
            providers = data if isinstance(data, list) else (data or {}).get("providers", [])
            if not providers:
                self._sync_group.add(
                    Adw.ActionRow(
                        title=_("No sync providers active yet"),
                        subtitle=_("Experimental plugin-ready engine — no external providers are wired yet."),
                    )
                )
                return
            for prov in providers:
                self._sync_group.add(
                    Adw.ActionRow(
                        title=str(prov.get("display_name") or prov.get("provider_id") or _("Provider")),
                        subtitle=str(prov.get("provider_id") or ""),
                    )
                )

        self._client.list_sync_providers(_done)


SettingsDialog = SettingsView
