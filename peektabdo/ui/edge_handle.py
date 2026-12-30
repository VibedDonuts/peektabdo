"""Translucent Wayland side-tab handle window.

Only always-visible desktop surface in PeekTabDo. Anchors to ``right``, ``left``,
``top``, or ``bottom`` via ``gtk4-layer-shell`` with ``exclusive_zone=0`` and
``keyboard_mode=NONE``.

Author: AtomicDonuts
"""

from __future__ import annotations

from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # type: ignore

try:
    import cairo  # type: ignore
except ImportError:
    cairo = None  # type: ignore

from ..i18n import _
from . import layer_shell

_DRAG_THRESHOLD_PX = 18.0


class EdgeHandleWindow(Gtk.Window):
    """Slim translucent pill anchored to one screen edge."""

    def __init__(
        self,
        app: Gtk.Application,
        config: dict[str, Any],
        on_activate: Callable[[], None],
    ) -> None:
        super().__init__(application=app)
        self._config = dict(config)
        self._on_activate = on_activate
        self._edge = str(config.get("edge") or "right")
        self._drag_triggered = False
        self._urgent = False
        self._pomodoro_active = False
        self._indicator_preview_override: Optional[str] = None
        self._drawer_open = False
        self._preview_visible = False

        self.set_title(_("PeekTabDo Handle"))
        self.set_decorated(False)
        self.set_resizable(False)
        self.add_css_class("edge-transparent")

        self._root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._root.add_css_class("edge-handle-root")
        self._root.set_halign(Gtk.Align.CENTER)
        self._root.set_valign(Gtk.Align.CENTER)

        self._pill = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._pill.add_css_class("edge-handle-pill")
        self._pill.set_halign(Gtk.Align.CENTER)
        self._pill.set_valign(Gtk.Align.CENTER)
        self._pill.set_tooltip_text(_("Click or swipe inward to open PeekTabDo"))

        self._dot = Gtk.Box()
        self._dot.add_css_class("edge-handle-dot")
        self._dot.set_halign(Gtk.Align.CENTER)
        self._dot.set_valign(Gtk.Align.CENTER)
        self._dot.set_visible(False)
        self._pill.append(self._dot)

        self._root.append(self._pill)
        self.set_child(self._root)

        self._setup_controllers()
        # Initialize layer-shell BEFORE presenting the window.
        self._apply_geometry_and_layer()

    def _setup_controllers(self) -> None:
        motion = Gtk.EventControllerMotion.new()
        motion.connect("enter", self._on_hover_enter)
        motion.connect("leave", self._on_hover_leave)
        self._root.add_controller(motion)

        click = Gtk.GestureClick.new()
        click.set_button(1)
        click.connect("released", self._on_click_released)
        self._root.add_controller(click)

        drag = Gtk.GestureDrag.new()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        self._root.add_controller(drag)

    def _on_hover_enter(self, *_args: Any) -> None:
        if self._drawer_open:
            return
        self._pill.add_css_class("hover")

    def _on_hover_leave(self, *_args: Any) -> None:
        if self._drawer_open:
            return
        self._pill.remove_css_class("hover")

    def _on_click_released(self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float) -> None:
        if self._drawer_open:
            self._drag_triggered = False
            return
        if not self._drag_triggered:
            self._on_activate()
        self._drag_triggered = False

    def _on_drag_begin(self, *_args: Any) -> None:
        if self._drawer_open:
            return
        self._drag_triggered = False

    def _on_drag_update(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        if self._drawer_open or self._drag_triggered:
            return
        inward = False
        if self._edge == "right":
            inward = offset_x < -_DRAG_THRESHOLD_PX
        elif self._edge == "left":
            inward = offset_x > _DRAG_THRESHOLD_PX
        elif self._edge == "top":
            inward = offset_y > _DRAG_THRESHOLD_PX
        elif self._edge == "bottom":
            inward = offset_y < -_DRAG_THRESHOLD_PX

        if inward:
            self._drag_triggered = True
            self._on_activate()

    def _update_hit_area(self) -> None:
        length = max(40, int(self._config.get("handle_length", 110)))
        thickness = max(3, int(self._config.get("handle_thickness", 6)))
        # Keep the Wayland layer surface container at a fixed size roomy enough
        # for CSS hover thickening (+8px thickness, +6px length) and the diffused
        # indicator halo (11-13px blur) without clipping or resizing the surface.
        hit_thickness = thickness + 24
        hit_length = length + 32

        if self._edge in ("left", "right"):
            self._root.set_size_request(hit_thickness, hit_length)
            self.set_default_size(hit_thickness, hit_length)
            self._root.set_orientation(Gtk.Orientation.VERTICAL)
            self._pill.set_orientation(Gtk.Orientation.VERTICAL)
            self._pill.set_halign(Gtk.Align.END if self._edge == "right" else Gtk.Align.START)
            self._pill.set_valign(Gtk.Align.CENTER)
        else:
            self._root.set_size_request(hit_length, hit_thickness)
            self.set_default_size(hit_length, hit_thickness)
            self._root.set_orientation(Gtk.Orientation.HORIZONTAL)
            self._pill.set_orientation(Gtk.Orientation.HORIZONTAL)
            self._pill.set_halign(Gtk.Align.CENTER)
            self._pill.set_valign(Gtk.Align.END if self._edge == "bottom" else Gtk.Align.START)
        # Clear explicit size request so dynamic CSS min-width/min-height drives hover thickening.
        self._pill.set_size_request(-1, -1)

    def _apply_geometry_and_layer(self) -> None:
        self._edge = str(self._config.get("edge") or "right").lower()
        if self._edge not in ("right", "left", "top", "bottom"):
            self._edge = "right"

        for name in ("right", "left", "top", "bottom"):
            self._pill.remove_css_class(f"edge-{name}")
        self._pill.add_css_class(f"edge-{self._edge}")

        opacity = max(0.15, min(1.0, float(self._config.get("handle_opacity", 0.65))))
        self._pill.set_opacity(opacity)
        self._update_hit_area()

        offset_pct = max(5, min(95, int(self._config.get("handle_offset_pct", 50))))
        length = max(40, int(self._config.get("handle_length", 110)))
        hit_length = length + 32

        monitor = layer_shell.pick_monitor(self._config)
        margins: dict[layer_shell.Edge, int] = {}
        anchor_cross_start = False

        if monitor is not None:
            geom = monitor.get_geometry()
            if self._edge in ("left", "right") and geom.height > 0:
                anchor_cross_start = True
                top_margin = int((geom.height * (offset_pct / 100.0)) - (hit_length / 2.0))
                max_margin = max(0, geom.height - hit_length - 4)
                margins[layer_shell.Edge.TOP] = max(0, min(max_margin, top_margin))
            elif self._edge in ("top", "bottom") and geom.width > 0:
                anchor_cross_start = True
                left_margin = int((geom.width * (offset_pct / 100.0)) - (hit_length / 2.0))
                max_margin = max(0, geom.width - hit_length - 4)
                margins[layer_shell.Edge.LEFT] = max(0, min(max_margin, left_margin))

        layer_shell.configure_edge_window(
            self,
            self._edge,
            layer=layer_shell.Layer.OVERLAY,
            keyboard_mode=layer_shell.KeyboardMode.NONE,
            namespace="peektabdo-handle",
            margins=margins,
            anchor_cross_start=anchor_cross_start,
            anchor_cross_end=False,
            monitor=monitor,
        )
        self._apply_indicator_visuals()
        self._sync_visibility_and_input()

    def _apply_indicator_visuals(self) -> None:
        if self._indicator_preview_override == "urgent":
            eff_urgent, eff_pomo = True, False
        elif self._indicator_preview_override == "pomodoro":
            eff_urgent, eff_pomo = False, True
        else:
            eff_urgent, eff_pomo = self._urgent, self._pomodoro_active

        app_cfg = self._config.get("appearance") if isinstance(self._config.get("appearance"), dict) else {}
        style = str(app_cfg.get("indicator_style") or "outline").lower()
        glow = bool(app_cfg.get("indicator_glow", True))

        self._pill.remove_css_class("indicator-urgent")
        self._pill.remove_css_class("indicator-pomodoro")
        self._pill.remove_css_class("indicator-glow")
        self._dot.remove_css_class("urgent")
        self._dot.remove_css_class("pomodoro")

        if style == "none" or (not eff_urgent and not eff_pomo):
            self._dot.set_visible(False)
        elif style == "dot":
            self._dot.add_css_class("urgent" if eff_urgent else "pomodoro")
            self._dot.set_visible(True)
        else:
            self._dot.set_visible(False)
            self._pill.add_css_class("indicator-urgent" if eff_urgent else "indicator-pomodoro")
            if glow:
                self._pill.add_css_class("indicator-glow")
        self.queue_draw()

    def _sync_visibility_and_input(self) -> None:
        show_pill = (not self._drawer_open) or self._preview_visible
        if self._drawer_open:
            self._pill.remove_css_class("hover")
        self._pill.set_visible(show_pill)
        surface = self.get_surface()
        if surface is not None and cairo is not None:
            if self._drawer_open:
                surface.set_input_region(cairo.Region())
            else:
                width = max(512, int(self.get_width() or 0))
                height = max(512, int(self.get_height() or 0))
                surface.set_input_region(cairo.Region(cairo.RectangleInt(0, 0, width, height)))
        self.queue_resize()
        self.queue_draw()

    def set_drawer_open(self, is_open: bool) -> None:
        """Hide the handle pill while the drawer is open without unmapping the wl_surface.

        Cinnamon 6.8.7 Muffin rejects reusing a wl_surface for a new
        zwlr_layer_surface_v1 after set_visible(False) + present().
        """
        self._drawer_open = bool(is_open)
        self._preview_visible = False
        self._indicator_preview_override = None
        self._apply_indicator_visuals()
        self._sync_visibility_and_input()

    def set_preview_visible(self, visible: bool) -> None:
        """Show the handle pill as a non-interactive live preview while Settings is open."""
        self._preview_visible = bool(visible)
        if not self._preview_visible:
            self._indicator_preview_override = None
            self._apply_indicator_visuals()
        self._sync_visibility_and_input()

    def set_indicator_preview_override(self, mode: Optional[str]) -> None:
        """Temporarily preview 'urgent' or 'pomodoro' indicator states on the edge handle."""
        self._indicator_preview_override = mode if mode in ("urgent", "pomodoro") else None
        self._apply_indicator_visuals()

    def reconfigure(self, config: dict[str, Any]) -> None:
        """Apply updated edge, offset, length, thickness, or opacity live."""
        self._config = dict(config)
        self._apply_geometry_and_layer()

    def set_indicators(self, *, urgent: bool, pomodoro_active: bool) -> None:
        """Update the status indicator on the edge handle (outline glow or micro dot)."""
        self._urgent = bool(urgent)
        self._pomodoro_active = bool(pomodoro_active)
        self._apply_indicator_visuals()
