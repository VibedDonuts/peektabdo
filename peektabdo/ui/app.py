"""Main GTK4 / Libadwaita application entry point for PeekTabDo UI.

Author: AtomicDonuts
"""

from __future__ import annotations

import json
import logging
import sys
import threading
from pathlib import Path
from typing import Any, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # type: ignore

from .. import app_meta
from ..api import schema
from ..config import atomic_write_text, load_config
from ..i18n import _
from . import layer_shell
from .client import ApiClient
from .drawer import BackdropWindow, DrawerWindow
from .edge_handle import EdgeHandleWindow

log = logging.getLogger(__name__)
_MAX_IMPORT_BYTES = 10 * 1024 * 1024


def _contrast_fg(hex_color: str) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#111111" if lum > 0.58 else "#ffffff"


class PeekTabDoApp(Adw.Application):
    """Coordinates EdgeHandleWindow, BackdropWindow, DrawerWindow, and SSE events."""

    def __init__(self) -> None:
        super().__init__(
            application_id=app_meta.UI_APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self._config: dict[str, Any] = load_config()
        api_cfg = self._config.get("api") if isinstance(self._config.get("api"), dict) else {}
        self._client = ApiClient(
            socket_path=api_cfg.get("unix_socket"),
            on_event=self._on_sse_event,
            on_connection_change=self._on_connection_change,
        )
        self._handle: Optional[EdgeHandleWindow] = None
        self._backdrop: Optional[BackdropWindow] = None
        self._drawer: Optional[DrawerWindow] = None
        self._drawer_open = False
        self._pinned = False
        self._swapping_drawer = False
        self._pending_new_editor_state: Optional[dict[str, Any]] = None
        self._quick_draft: dict[str, Any] = {"text": "", "description": "", "desc_open": False}
        self._editor_drafts: dict[str, dict[str, str]] = {}
        self._last_view = "today"
        self._pomodoro_state: dict[str, Any] = {"phase": "idle"}
        self._urgent_indicator = False
        self._pomodoro_active = False
        self._css_loaded = False
        self._dynamic_css_provider: Optional[Gtk.CssProvider] = None
        self._held = False

    def do_activate(self) -> None:
        self._load_css()
        self._apply_appearance(self._config)
        display = Gdk.Display.get_default()
        if display is not None:
            icons_root = Path(__file__).resolve().parents[2] / "assets" / "icons"
            if icons_root.is_dir():
                theme = Gtk.IconTheme.get_for_display(display)
                theme.add_search_path(str(icons_root))
        Gtk.Window.set_default_icon_name(app_meta.APP_ID)
        if not self._held:
            self.hold()
            self._held = True
        if self._handle is None:
            if not layer_shell.is_supported():
                log.warning(
                    "gtk4-layer-shell reports unsupported; ensure "
                    "LD_PRELOAD=%s is set on Wayland.",
                    app_meta.LAYER_SHELL_SO,
                )

            self._handle = EdgeHandleWindow(
                self,
                self._config,
                on_activate=self.toggle_drawer,
            )
            self._handle.present()

            self._client.start_events()
            self._client.get_config(self._on_initial_config)
            self._refresh_handle_indicators()

    def do_shutdown(self) -> None:
        self._client.stop()
        Adw.Application.do_shutdown(self)

    def _load_css(self) -> None:
        if self._css_loaded:
            return
        display = Gdk.Display.get_default()
        if display is None:
            return
        css_path = Path(__file__).resolve().parent / "style.css"
        if not css_path.exists():
            return
        provider = Gtk.CssProvider()
        provider.load_from_path(str(css_path))
        Gtk.StyleContext.add_provider_for_display(
            display,
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
        self._dynamic_css_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            display,
            self._dynamic_css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1,
        )
        self._css_loaded = True

    def _apply_appearance(self, cfg: dict[str, Any]) -> None:
        app_cfg = cfg.get("appearance") if isinstance(cfg.get("appearance"), dict) else {}
        scheme_name = str(app_cfg.get("color_scheme") or "system").lower()
        sm = Adw.StyleManager.get_default()
        if scheme_name == "light":
            sm.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        elif scheme_name == "dark":
            sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        else:
            sm.set_color_scheme(Adw.ColorScheme.DEFAULT)

        if self._dynamic_css_provider is None:
            return

        use_sys_accent = bool(app_cfg.get("use_system_accent", True))
        accent_hex = str(app_cfg.get("accent_color") or "#3584e4").strip().lower()
        if len(accent_hex) != 7 or not accent_hex.startswith("#"):
            accent_hex = "#3584e4"
        use_custom_handle = bool(app_cfg.get("use_custom_handle_color", False))
        handle_hex = str(app_cfg.get("handle_color") or accent_hex).strip().lower()
        if len(handle_hex) != 7 or not handle_hex.startswith("#"):
            handle_hex = accent_hex
        urgent_hex = str(app_cfg.get("urgent_indicator_color") or "#e01b24").strip().lower()
        if len(urgent_hex) != 7 or not urgent_hex.startswith("#"):
            urgent_hex = "#e01b24"
        pomo_hex = str(app_cfg.get("pomodoro_indicator_color") or "#f6a609").strip().lower()
        if len(pomo_hex) != 7 or not pomo_hex.startswith("#"):
            pomo_hex = "#f6a609"

        drawer_opacity = max(0.50, min(1.00, float(app_cfg.get("drawer_opacity", 0.96))))
        drawer_radius = max(0, min(28, int(app_cfg.get("drawer_radius", 16))))
        backdrop_dim = max(0.01, min(0.50, float(app_cfg.get("backdrop_dim", 0.02))))

        h_len = max(40, int(cfg.get("handle_length", 110)))
        h_thick = max(3, int(cfg.get("handle_thickness", 6)))

        lines: list[str] = []
        if use_sys_accent:
            lines.append("@define-color edge_accent_bg @accent_bg_color;")
            lines.append("@define-color edge_accent_fg @accent_fg_color;")
        else:
            lines.append(f"@define-color edge_accent_bg {accent_hex};")
            lines.append(f"@define-color edge_accent_fg {_contrast_fg(accent_hex)};")

        if use_custom_handle:
            lines.append(f"@define-color edge_handle_color {handle_hex};")
        else:
            lines.append("@define-color edge_handle_color @edge_accent_bg;")
        lines.append(f"@define-color edge_urgent_color {urgent_hex};")
        lines.append(f"@define-color edge_pomodoro_color {pomo_hex};")

        lines.append(
            f".edge-drawer-shell {{ background-color: alpha(@window_bg_color, {drawer_opacity:.2f}); "
            f"border-radius: {drawer_radius}px; }}"
        )
        lines.append(
            f"window.edge-backdrop {{ background-color: rgba(0, 0, 0, {backdrop_dim:.3f}); }}"
        )
        # Smooth CSS-driven handle thickening (fixed hit-target prevents Wayland resize jitter)
        lines.append(
            f".edge-handle-pill.edge-right, .edge-handle-pill.edge-left "
            f"{{ min-width: {h_thick}px; min-height: {h_len}px; }}"
        )
        lines.append(
            f".edge-handle-pill.edge-right.hover, .edge-handle-pill.edge-left.hover "
            f"{{ min-width: {h_thick + 8}px; min-height: {h_len + 6}px; }}"
        )
        lines.append(
            f".edge-handle-pill.edge-top, .edge-handle-pill.edge-bottom "
            f"{{ min-width: {h_len}px; min-height: {h_thick}px; }}"
        )
        lines.append(
            f".edge-handle-pill.edge-top.hover, .edge-handle-pill.edge-bottom.hover "
            f"{{ min-width: {h_len + 6}px; min-height: {h_thick + 8}px; }}"
        )
        self._dynamic_css_provider.load_from_string("\n".join(lines))

    def _on_initial_config(self, data: Any, err: Optional[Exception]) -> None:
        if err is None and isinstance(data, dict):
            self._apply_config(data)

    def _on_connection_change(self, connected: bool) -> None:
        if self._drawer is not None:
            self._drawer.set_connected(connected)
        if connected:
            self._client.get_config(self._on_initial_config)
            if self._drawer is None:
                self._refresh_handle_indicators()

    def _refresh_handle_indicators(self) -> None:
        def _on_overdue(data: Any, err: Optional[Exception]) -> None:
            if err is not None:
                return
            items = data.get("tasks") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            urgent = any(
                isinstance(t, dict) and (t.get("priority", 0) >= 3 or t.get("nag_enabled"))
                for t in (items or [])
            ) or bool(items)
            self._update_indicators(urgent=urgent, pomodoro_active=self._pomodoro_active)

        def _on_pomo(data: Any, err: Optional[Exception]) -> None:
            if err is not None or not isinstance(data, dict):
                return
            self._pomodoro_state = dict(data)
            active = str(data.get("phase") or "idle") != "idle"
            self._update_indicators(urgent=self._urgent_indicator, pomodoro_active=active)

        self._client.list_tasks(view="overdue", callback=_on_overdue)
        self._client.pomodoro_status(_on_pomo)

    def _apply_config(self, cfg: dict[str, Any]) -> None:
        self._config = dict(cfg)
        self._apply_appearance(self._config)
        if self._backdrop is not None:
            self._backdrop.reconfigure(self._config)
        if self._handle is not None:
            self._handle.reconfigure(self._config)
        if self._drawer is not None:
            self._drawer.reconfigure(self._config)

    def _update_indicators(self, urgent: bool, pomodoro_active: bool) -> None:
        self._urgent_indicator = bool(urgent)
        self._pomodoro_active = bool(pomodoro_active)
        if self._handle is not None:
            self._handle.set_indicators(urgent=self._urgent_indicator, pomodoro_active=self._pomodoro_active)

    def _on_handle_preview_changed(self, visible: bool) -> None:
        if self._handle is not None:
            self._handle.set_preview_visible(visible)

    def _on_indicator_preview_changed(self, mode: Optional[str]) -> None:
        if self._handle is not None:
            self._handle.set_indicator_preview_override(mode)

    def _on_quick_draft_changed(self, draft: dict[str, Any]) -> None:
        self._quick_draft = dict(draft)

    def _on_editor_draft_cleared(self, task_id: str) -> None:
        self._editor_drafts.pop(task_id, None)

    def _create_drawer(self, *, detached: bool, initial_view: str) -> DrawerWindow:
        return DrawerWindow(
            self,
            self._client,
            self._config,
            on_close=self.close_drawer,
            on_config_updated=self._apply_config,
            on_indicators_changed=self._update_indicators,
            on_hidden=self._on_drawer_hidden,
            on_external_io=self._run_external_io,
            on_external_attach=self._run_external_attach,
            on_handle_preview_changed=self._on_handle_preview_changed,
            on_indicator_preview_changed=self._on_indicator_preview_changed,
            on_pinned_changed=self._on_pinned_changed,
            quick_draft=self._quick_draft,
            on_quick_draft_changed=self._on_quick_draft_changed,
            editor_drafts=self._editor_drafts,
            on_editor_draft_cleared=self._on_editor_draft_cleared,
            initial_view=initial_view,
            connected=self._client.connected,
            pomodoro_state=self._pomodoro_state,
            detached=detached,
        )

    def _on_pinned_changed(self, pinned: bool) -> None:
        if self._swapping_drawer or not self._drawer_open:
            return
        new_pinned = bool(pinned)
        if new_pinned == self._pinned and self._drawer is not None and self._drawer.is_detached == new_pinned:
            return
        self._swapping_drawer = True
        GLib.idle_add(self._perform_pin_swap, new_pinned)

    def _perform_pin_swap(self, new_pinned: bool) -> bool:
        try:
            if not self._drawer_open:
                return False
            state = self._drawer.export_ui_state() if self._drawer is not None else {}
            if state:
                self._quick_draft = dict(state.get("quick_draft") or self._quick_draft)
                self._last_view = str(state.get("active_view") or self._last_view)
            old_drawer = self._drawer
            self._drawer = None
            if old_drawer is not None:
                old_drawer.suppress_hidden_callback()
                old_drawer.destroy()
            if self._backdrop is not None:
                self._backdrop.destroy()
                self._backdrop = None

            self._pinned = new_pinned
            self._drawer_open = True
            if self._handle is not None:
                self._handle.set_drawer_open(True)
            if not self._pinned:
                self._backdrop = BackdropWindow(
                    self,
                    on_clicked=self._on_backdrop_clicked,
                    config=self._config,
                )
                self._backdrop.present()

            self._drawer = self._create_drawer(
                detached=self._pinned,
                initial_view=self._last_view,
            )
            self._drawer.open_drawer(skip_anim=True)
            if state:
                self._drawer.restore_ui_state(state)
        finally:
            self._swapping_drawer = False
        return False

    def _on_backdrop_clicked(self) -> None:
        if self._drawer_open and not self._pinned:
            self.close_drawer()

    def _on_drawer_hidden(self) -> None:
        if self._drawer_open:
            return
        if self._drawer is not None:
            self._last_view = self._drawer.active_view
            self._quick_draft = self._drawer.get_quick_draft()
            ed_draft = self._drawer.get_editor_draft_snapshot()
            if ed_draft is not None:
                self._editor_drafts[ed_draft[0]] = ed_draft[1]
        self._pinned = False
        if self._handle is not None:
            self._handle.set_drawer_open(False)
        if self._drawer is not None:
            self._drawer.destroy()
            self._drawer = None
        if self._backdrop is not None:
            self._backdrop.destroy()
            self._backdrop = None

    def open_drawer(
        self,
        *,
        focus_quick_add: bool = False,
        view: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> None:
        self._drawer_open = True
        if self._drawer is None:
            self._pinned = False
        if self._handle is not None:
            self._handle.set_drawer_open(True)
        if self._backdrop is None and not self._pinned and layer_shell.is_supported():
            self._backdrop = BackdropWindow(
                self,
                on_clicked=self._on_backdrop_clicked,
                config=self._config,
            )
            self._backdrop.present()
        if self._drawer is None:
            self._drawer = self._create_drawer(
                detached=self._pinned,
                initial_view=view or self._last_view,
            )
        self._drawer.open_drawer(focus_quick_add=focus_quick_add, view=view, task_id=task_id)

    def _run_external_io(self, action: str, fmt: str) -> None:
        """Open file chooser (closing overlay drawer only when docked)."""
        parent = self._drawer if (self._pinned and self._drawer is not None) else None
        if not self._pinned:
            self.close_drawer()
        dialog = Gtk.FileDialog()
        if action == "export":
            ext = "md" if fmt == "markdown" else fmt
            dialog.set_title(_("Export PeekTabDo Data"))
            dialog.set_initial_name(f"peektabdo-export.{ext}")
            dialog.save(parent, None, self._on_export_file_chosen, fmt)
        else:
            dialog.set_title(_("Import PeekTabDo Data"))
            dialog.open(parent, None, self._on_import_file_chosen, fmt)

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
                self.open_drawer()
                if self._drawer is not None:
                    self._drawer.show_toast(_("Export failed"))
                return
            text = json.dumps(data, indent=2) if isinstance(data, dict) else (data if isinstance(data, str) else str(data or ""))

            def _write_bg() -> None:
                write_err: Optional[OSError] = None
                try:
                    atomic_write_text(out_path, text, mode=0o600)
                except OSError as exc:
                    write_err = exc

                def _finish() -> bool:
                    self.open_drawer()
                    if self._drawer is not None:
                        if write_err is not None:
                            self._drawer.show_toast(_("Failed to write export file"))
                        else:
                            self._drawer.show_toast(_("Exported to {name}").format(name=out_path.name))
                    return False

                GLib.idle_add(_finish)

            threading.Thread(target=_write_bg, daemon=True).start()

        self._client.export_data(fmt, _done)

    def _on_import_file_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, fmt: str) -> None:
        try:
            gfile = dialog.open_finish(result)
        except Exception:
            return
        if gfile is None or not gfile.get_path():
            return
        in_path = Path(gfile.get_path())

        def _read_bg() -> None:
            content: Optional[str] = None
            err_msg: Optional[str] = None
            try:
                if in_path.stat().st_size > _MAX_IMPORT_BYTES:
                    err_msg = _("Import file exceeds 10 MiB limit")
                else:
                    content = in_path.read_text(encoding="utf-8")
            except OSError:
                err_msg = _("Failed to read import file")
            except UnicodeDecodeError:
                err_msg = _("Import file must be UTF-8 text")

            def _after_read() -> bool:
                if err_msg is not None or content is None:
                    self.open_drawer()
                    if self._drawer is not None:
                        self._drawer.show_toast(err_msg or _("Failed to read import file"))
                    return False

                def _done(_data: Any, err: Optional[Exception]) -> None:
                    self.open_drawer()
                    if err is not None:
                        if self._drawer is not None:
                            self._drawer.show_toast(_("Import failed"))
                        return
                    if self._drawer is not None:
                        self._drawer.show_toast(_("Imported {name}").format(name=in_path.name))
                        self._drawer.refresh_all()

                self._client.import_data(fmt, content, _done)
                return False

            GLib.idle_add(_after_read)

        threading.Thread(target=_read_bg, daemon=True).start()

    def _run_external_attach(self, task_id: str) -> None:
        """Open file picker (closing overlay drawer if docked) and preserve full editor state."""
        if self._drawer is not None:
            self._pending_new_editor_state = self._drawer.export_ui_state()
        else:
            self._pending_new_editor_state = None
        parent = self._drawer if (self._pinned and self._drawer is not None) else None
        if not self._pinned:
            self.close_drawer()
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Attach File"))
        dialog.open(parent, None, self._on_attach_file_chosen, task_id)

    def _on_attach_file_chosen(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult, task_id: str) -> None:
        pending = self._pending_new_editor_state
        self._pending_new_editor_state = None
        try:
            gfile = dialog.open_finish(result)
        except Exception:
            if not self._drawer_open:
                self.open_drawer(task_id=None if task_id == "__new__" else task_id)
            if pending and self._drawer is not None and not self._pinned:
                self._drawer.restore_ui_state(pending)
            return
        if gfile is None:
            if not self._drawer_open:
                self.open_drawer(task_id=None if task_id == "__new__" else task_id)
            if pending and self._drawer is not None and not self._pinned:
                self._drawer.restore_ui_state(pending)
            return
        path = gfile.get_path()
        uri = gfile.get_uri()
        target = uri or path or ""
        label = Path(path).name if path else target
        if task_id == "__new__":
            if not self._drawer_open:
                self.open_drawer()
            if self._drawer is not None:
                if pending is not None and not self._pinned:
                    self._drawer.restore_ui_state(pending)
                if target:
                    self._drawer.add_pending_file_attachment(target, label)
            return
        if not target:
            if not self._drawer_open:
                self.open_drawer(task_id=task_id)
            if pending and self._drawer is not None and not self._pinned:
                self._drawer.restore_ui_state(pending)
            return

        def _done(res: Any, err: Optional[Exception]) -> None:
            if pending and isinstance(pending.get("editor_state"), dict) and isinstance(res, dict) and err is None:
                atts = list(pending["editor_state"].get("attachments") or [])
                atts.append(res)
                pending["editor_state"]["attachments"] = atts
            if not self._drawer_open:
                self.open_drawer(task_id=task_id)
            if self._drawer is not None:
                if pending is not None and not self._pinned:
                    self._drawer.restore_ui_state(pending)
                elif err is None:
                    self._drawer.refresh_all()
            if err is not None and self._drawer is not None:
                self._drawer.show_toast(_("Failed to attach file"))

        self._client.add_attachment(task_id, "file", target, label, _done)

    def close_drawer(self) -> None:
        if self._drawer is None:
            self._drawer_open = False
            if self._handle is not None:
                self._handle.set_drawer_open(False)
            if self._backdrop is not None:
                self._backdrop.destroy()
                self._backdrop = None
            return
        self._drawer_open = False
        self._drawer.close_drawer()

    def toggle_drawer(self) -> None:
        if self._drawer_open:
            self.close_drawer()
        else:
            self.open_drawer()

    def _on_sse_event(self, event_type: str, data: dict[str, Any]) -> None:
        if event_type == schema.EVENT_UI_TOGGLE:
            self.toggle_drawer()
        elif event_type == schema.EVENT_UI_OPEN:
            view = str(data.get("view") or "") or None
            task_id = str(data.get("task_id") or "") or None
            self.open_drawer(view=view, task_id=task_id)
        elif event_type == schema.EVENT_UI_QUICK_ADD:
            self.open_drawer(focus_quick_add=True)
        elif event_type == schema.EVENT_CONFIG_CHANGED:
            cfg = data.get("config") if isinstance(data.get("config"), dict) else data
            if isinstance(cfg, dict) and "edge" in cfg:
                self._apply_config(cfg)
            else:
                self._client.get_config(self._on_initial_config)
        elif event_type == schema.EVENT_POMODORO_CHANGED:
            self._pomodoro_state = dict(data)
            active = str(data.get("phase") or "idle") != "idle"
            self._update_indicators(urgent=self._urgent_indicator, pomodoro_active=active)
            if self._drawer is not None:
                self._drawer.apply_pomodoro_status(data)
        elif event_type == schema.EVENT_TASK_CREATED:
            if self._drawer is not None:
                self._drawer.refresh_metadata()
                self._drawer.refresh_tasks()
            else:
                self._refresh_handle_indicators()
        elif event_type in (
            schema.EVENT_TASK_UPDATED,
            schema.EVENT_TASK_COMPLETED,
            schema.EVENT_TASK_DELETED,
            schema.EVENT_TASK_RESTORED,
            schema.EVENT_TRASH_EMPTIED,
        ):
            if self._drawer is not None:
                self._drawer.refresh_tasks()
            else:
                self._refresh_handle_indicators()
        elif event_type in (
            schema.EVENT_LIST_CHANGED,
            schema.EVENT_TAG_CHANGED,
            schema.EVENT_PLACE_CHANGED,
            schema.EVENT_TEMPLATE_CHANGED,
        ):
            if self._drawer is not None:
                self._drawer.refresh_all()
        elif event_type == schema.EVENT_PLACE_TRIGGERED:
            if self._drawer is not None and self._drawer_open:
                place_obj = data.get("place") if isinstance(data.get("place"), dict) else {}
                pname = str(place_obj.get("name") or data.get("place_name") or _("Place"))
                self._drawer.show_toast(_("Place trigger: {place}").format(place=pname))
        elif event_type == schema.EVENT_REMINDER_TRIGGERED:
            if self._drawer is not None:
                self._drawer.refresh_tasks()
            else:
                self._refresh_handle_indicators()


def main(argv: Optional[list[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = PeekTabDoApp()
    return int(app.run(argv if argv is not None else sys.argv))


if __name__ == "__main__":
    raise SystemExit(main())
