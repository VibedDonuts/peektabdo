"""Safe ctypes binding to gtk4-layer-shell (libgtk4-layer-shell.so.0).

Author: AtomicDonuts
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
from enum import IntEnum
from typing import Any, Optional

from ..app_meta import LAYER_SHELL_SO

log = logging.getLogger(__name__)


class Edge(IntEnum):
    LEFT = 0
    RIGHT = 1
    TOP = 2
    BOTTOM = 3


class Layer(IntEnum):
    BACKGROUND = 0
    BOTTOM = 1
    TOP = 2
    OVERLAY = 3


class KeyboardMode(IntEnum):
    NONE = 0
    EXCLUSIVE = 1
    ON_DEMAND = 2


class _PyGObject(ctypes.Structure):
    _fields_ = [
        ("ob_refcnt", ctypes.c_ssize_t),
        ("ob_type", ctypes.c_void_p),
        ("obj", ctypes.c_void_p),
    ]


class _GTypeClass(ctypes.Structure):
    _fields_ = [("g_type", ctypes.c_size_t)]


class _GTypeInstance(ctypes.Structure):
    _fields_ = [("g_class", ctypes.POINTER(_GTypeClass))]


_EDGE_MAP = {
    "left": Edge.LEFT,
    "right": Edge.RIGHT,
    "top": Edge.TOP,
    "bottom": Edge.BOTTOM,
}

_lib: Optional[ctypes.CDLL] = None
_gobject: Optional[ctypes.CDLL] = None
_gtk_lib: Optional[ctypes.CDLL] = None
_load_attempted = False
_load_error: Optional[str] = None


def _load_gobject() -> Optional[ctypes.CDLL]:
    global _gobject
    if _gobject is not None:
        return _gobject
    candidates = [
        ctypes.util.find_library("gobject-2.0"),
        "libgobject-2.0.so.0",
    ]
    for cand in candidates:
        if not cand:
            continue
        try:
            lib = ctypes.CDLL(cand)
            lib.g_type_name.argtypes = [ctypes.c_size_t]
            lib.g_type_name.restype = ctypes.c_char_p
            lib.g_type_from_name.argtypes = [ctypes.c_char_p]
            lib.g_type_from_name.restype = ctypes.c_size_t
            lib.g_type_is_a.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
            lib.g_type_is_a.restype = ctypes.c_int
            _gobject = lib
            return _gobject
        except OSError:
            continue
    return None


def _load_gtk_lib() -> Optional[ctypes.CDLL]:
    global _gtk_lib
    if _gtk_lib is not None:
        return _gtk_lib
    candidates = [
        ctypes.util.find_library("gtk-4"),
        "libgtk-4.so.1",
    ]
    for cand in candidates:
        if not cand:
            continue
        try:
            lib = ctypes.CDLL(cand)
            lib.gtk_window_get_type.argtypes = []
            lib.gtk_window_get_type.restype = ctypes.c_size_t
            _gtk_lib = lib
            return _gtk_lib
        except (OSError, AttributeError):
            continue
    return None


def load_layer_shell() -> Optional[ctypes.CDLL]:
    """Load libgtk4-layer-shell and bind all function signatures once."""
    global _lib, _load_attempted, _load_error
    if _load_attempted:
        return _lib
    _load_attempted = True

    candidates = [
        ctypes.util.find_library("gtk4-layer-shell"),
        "libgtk4-layer-shell.so.0",
        LAYER_SHELL_SO,
    ]
    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        try:
            lib = ctypes.CDLL(cand)
            _bind_signatures(lib)
            _lib = lib
            _load_error = None
            return _lib
        except (OSError, AttributeError) as exc:
            _load_error = str(exc)
            log.debug("Failed loading layer-shell from %s: %s", cand, exc)
    return None


def _bind_signatures(lib: ctypes.CDLL) -> None:
    lib.gtk_layer_is_supported.argtypes = []
    lib.gtk_layer_is_supported.restype = ctypes.c_int

    lib.gtk_layer_init_for_window.argtypes = [ctypes.c_void_p]
    lib.gtk_layer_init_for_window.restype = None

    lib.gtk_layer_is_layer_window.argtypes = [ctypes.c_void_p]
    lib.gtk_layer_is_layer_window.restype = ctypes.c_int

    lib.gtk_layer_set_layer.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.gtk_layer_set_layer.restype = None

    lib.gtk_layer_set_anchor.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.gtk_layer_set_anchor.restype = None

    lib.gtk_layer_set_margin.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.gtk_layer_set_margin.restype = None

    lib.gtk_layer_set_exclusive_zone.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.gtk_layer_set_exclusive_zone.restype = None

    lib.gtk_layer_set_keyboard_mode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.gtk_layer_set_keyboard_mode.restype = None

    lib.gtk_layer_set_namespace.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.gtk_layer_set_namespace.restype = None

    if hasattr(lib, "gtk_layer_set_monitor"):
        lib.gtk_layer_set_monitor.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        lib.gtk_layer_set_monitor.restype = None


def g_type_name_from_instance(ptr: int) -> Optional[str]:
    """Safely return the GLib type name for a raw GTypeInstance pointer."""
    if not ptr:
        return None
    gobj = _load_gobject()
    if gobj is None:
        return None
    try:
        inst = ctypes.cast(ptr, ctypes.POINTER(_GTypeInstance)).contents
        if not inst.g_class:
            return None
        gtype = inst.g_class.contents.g_type
        if not gtype:
            return None
        raw_name = gobj.g_type_name(gtype)
        if not raw_name:
            return None
        return raw_name.decode("utf-8", errors="replace")
    except (ValueError, OSError):
        return None


def _is_gtype_subclass(ptr: int, base_type_name: bytes) -> bool:
    gobj = _load_gobject()
    if gobj is None or not ptr:
        return False
    try:
        inst = ctypes.cast(ptr, ctypes.POINTER(_GTypeInstance)).contents
        if not inst.g_class:
            return False
        gtype = inst.g_class.contents.g_type
        if not gtype:
            return False
        base_type = gobj.g_type_from_name(base_type_name)
        if not base_type and base_type_name == b"GtkWindow":
            gtk_lib = _load_gtk_lib()
            if gtk_lib is not None:
                base_type = gtk_lib.gtk_window_get_type()
        if not base_type:
            return False
        return bool(gobj.g_type_is_a(gtype, base_type))
    except (ValueError, OSError):
        return False


def get_gobject_pointer(obj: Any, expected_base: bytes = b"GtkWindow") -> Optional[int]:
    """Extract and type-verify the underlying C GObject* pointer from a PyGObject."""
    if obj is None:
        return None
    try:
        py_obj = _PyGObject.from_address(id(obj))
    except (ValueError, OSError):
        return None
    ptr = py_obj.obj
    if not ptr:
        return None
    type_name = g_type_name_from_instance(ptr)
    if not type_name:
        log.warning("Refusing to pass pointer with null/invalid GType name to layer-shell")
        return None
    if not _is_gtype_subclass(ptr, expected_base):
        log.warning(
            "Expected %s instance, got GType '%s'",
            expected_base.decode("ascii", errors="replace"),
            type_name,
        )
        return None
    return int(ptr)


def get_window_pointer(window: Any) -> Optional[int]:
    """Extract and verify a C GtkWindow* pointer from a Gtk.Window PyGObject."""
    return get_gobject_pointer(window, b"GtkWindow")


def is_supported() -> bool:
    """Return True if gtk4-layer-shell loaded and the compositor supports it."""
    lib = load_layer_shell()
    if lib is None:
        return False
    try:
        return bool(lib.gtk_layer_is_supported())
    except Exception:
        return False


def is_layer_window(window: Any) -> bool:
    """Return True if ``window`` has been initialized as a layer surface."""
    lib = load_layer_shell()
    ptr = get_window_pointer(window)
    if lib is None or ptr is None:
        return False
    return bool(lib.gtk_layer_is_layer_window(ptr))


def init_for_window(window: Any, namespace: str = "peektabdo") -> bool:
    """Initialize ``window`` as a layer-shell surface BEFORE presenting it."""
    lib = load_layer_shell()
    if lib is None:
        return False
    ptr = get_window_pointer(window)
    if ptr is None:
        return False
    if not lib.gtk_layer_is_layer_window(ptr):
        lib.gtk_layer_init_for_window(ptr)
    if namespace:
        lib.gtk_layer_set_namespace(ptr, namespace.encode("utf-8"))
    # Always default exclusive zone to 0 so maximized windows are never displaced.
    lib.gtk_layer_set_exclusive_zone(ptr, 0)
    return True


def set_layer(window: Any, layer: Layer) -> bool:
    lib = load_layer_shell()
    ptr = get_window_pointer(window)
    if lib is None or ptr is None:
        return False
    lib.gtk_layer_set_layer(ptr, int(layer))
    return True


def set_anchor(window: Any, edge: Edge, anchor_to_edge: bool) -> bool:
    lib = load_layer_shell()
    ptr = get_window_pointer(window)
    if lib is None or ptr is None:
        return False
    lib.gtk_layer_set_anchor(ptr, int(edge), 1 if anchor_to_edge else 0)
    return True


def set_margin(window: Any, edge: Edge, margin_px: int) -> bool:
    lib = load_layer_shell()
    ptr = get_window_pointer(window)
    if lib is None or ptr is None:
        return False
    lib.gtk_layer_set_margin(ptr, int(edge), int(margin_px))
    return True


def set_exclusive_zone(window: Any, zone: int = 0) -> bool:
    lib = load_layer_shell()
    ptr = get_window_pointer(window)
    if lib is None or ptr is None:
        return False
    lib.gtk_layer_set_exclusive_zone(ptr, int(zone))
    return True


def set_keyboard_mode(window: Any, mode: KeyboardMode) -> bool:
    lib = load_layer_shell()
    ptr = get_window_pointer(window)
    if lib is None or ptr is None:
        return False
    lib.gtk_layer_set_keyboard_mode(ptr, int(mode))
    return True


def set_namespace(window: Any, namespace: str) -> bool:
    lib = load_layer_shell()
    ptr = get_window_pointer(window)
    if lib is None or ptr is None:
        return False
    lib.gtk_layer_set_namespace(ptr, namespace.encode("utf-8"))
    return True


def set_monitor(window: Any, monitor: Any) -> bool:
    lib = load_layer_shell()
    if lib is None or not hasattr(lib, "gtk_layer_set_monitor"):
        return False
    ptr = get_window_pointer(window)
    if ptr is None:
        return False
    if monitor is None:
        lib.gtk_layer_set_monitor(ptr, None)
        return True
    mon_ptr = get_gobject_pointer(monitor, b"GdkMonitor")
    if mon_ptr is None:
        return False
    lib.gtk_layer_set_monitor(ptr, mon_ptr)
    return True


def pick_monitor(config: dict[str, Any]) -> Any:
    """Return the configured Gdk.Monitor, falling back to the first available monitor.

    Note: GTK 4 removed ``Gdk.Display.get_primary_monitor()``.
    """
    try:
        import gi

        gi.require_version("Gdk", "4.0")
        from gi.repository import Gdk  # type: ignore
    except Exception:
        return None
    display = Gdk.Display.get_default()
    if display is None:
        return None
    monitors = display.get_monitors()
    if monitors.get_n_items() == 0:
        return None
    wanted = str(config.get("monitor") or "primary").lower()
    if wanted != "primary":
        for i in range(monitors.get_n_items()):
            mon = monitors.get_item(i)
            if mon is not None:
                connector = (mon.get_connector() or "").lower()
                if connector == wanted:
                    return mon
    return monitors.get_item(0)


def parse_edge(edge_name: str) -> Edge:
    return _EDGE_MAP.get((edge_name or "right").lower(), Edge.RIGHT)


def configure_edge_window(
    window: Any,
    edge_name: str = "right",
    *,
    layer: Layer = Layer.OVERLAY,
    keyboard_mode: KeyboardMode = KeyboardMode.NONE,
    namespace: str = "peektabdo",
    margins: Optional[dict[Edge, int]] = None,
    anchor_all: bool = False,
    anchor_cross_start: bool = False,
    anchor_cross_end: bool = False,
    monitor: Any = None,
) -> bool:
    """Configure a Gtk.Window as a layer-shell surface with exclusive_zone=0.

    Call BEFORE ``window.present()`` the first time. Can also be called later
    to dynamically reposition or re-edge an existing layer window.
    """
    if not init_for_window(window, namespace=namespace):
        return False

    set_layer(window, layer)
    set_keyboard_mode(window, keyboard_mode)

    if monitor is not None:
        set_monitor(window, monitor)

    if anchor_all:
        for e in Edge:
            set_anchor(window, e, True)
            set_margin(window, e, 0)
    else:
        active = parse_edge(edge_name)
        for e in Edge:
            set_anchor(window, e, False)
            set_margin(window, e, 0)

        set_anchor(window, active, True)
        if active in (Edge.LEFT, Edge.RIGHT):
            set_anchor(window, Edge.TOP, anchor_cross_start)
            set_anchor(window, Edge.BOTTOM, anchor_cross_end)
        else:
            set_anchor(window, Edge.LEFT, anchor_cross_start)
            set_anchor(window, Edge.RIGHT, anchor_cross_end)

    if margins:
        for e, value in margins.items():
            set_margin(window, e, value)

    return True
