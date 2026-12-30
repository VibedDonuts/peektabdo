"""Desktop notifications with interactive actions over org.freedesktop.Notifications."""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from .app_meta import APP_NAME
from .config import DEFAULT_SNOOZE_PRESETS, normalize_snooze_spec
from .i18n import _
from .models import Task

NOTIF_BUS_NAME = "org.freedesktop.Notifications"
NOTIF_OBJECT_PATH = "/org/freedesktop/Notifications"
NOTIF_INTERFACE = "org.freedesktop.Notifications"

ACTION_COMPLETE = "complete"
ACTION_SNOOZE_15M = "snooze_15m"
ACTION_SNOOZE_1H = "snooze_1h"
ACTION_SNOOZE_TOMORROW = "snooze_tomorrow"
ACTION_OPEN = "open"

ActionCallback = Callable[[str, str], None]


def format_snooze_label(spec: str) -> str:
    """Format a normalized snooze preset for a notification action button."""
    norm = normalize_snooze_spec(spec) or str(spec).strip().lower()
    if norm == "tomorrow":
        return _("Tomorrow")
    if norm == "tonight":
        return _("Tonight")
    if norm.endswith("m") and norm[:-1].isdigit():
        return _("+{n} min").format(n=int(norm[:-1]))
    if norm.endswith("h") and norm[:-1].isdigit():
        n = int(norm[:-1])
        return _("+1 hour") if n == 1 else _("+{n} hours").format(n=n)
    if norm.endswith("d") and norm[:-1].isdigit():
        n = int(norm[:-1])
        return _("+1 day") if n == 1 else _("+{n} days").format(n=n)
    return norm


def build_task_actions(snooze_presets: Optional[list[str]] = None) -> list[str]:
    """Return flat [key, label, ...] action list for org.freedesktop.Notifications."""
    specs: list[str] = []
    if snooze_presets:
        for raw in snooze_presets:
            norm = normalize_snooze_spec(raw)
            if norm and norm not in specs:
                specs.append(norm)
            if len(specs) >= 4:
                break
    if not specs:
        specs = list(DEFAULT_SNOOZE_PRESETS)

    actions: list[str] = [ACTION_COMPLETE, _("Complete")]
    for spec in specs:
        actions.extend([f"snooze_{spec}", format_snooze_label(spec)])
    actions.extend([ACTION_OPEN, _("Open")])
    return actions


class NotificationManager:
    """Send desktop notifications via Gio D-Bus (with dbus-python fallback)."""

    def __init__(
        self,
        on_action: Optional[ActionCallback] = None,
        app_name: str = APP_NAME,
        app_icon: str = "dialog-information",
    ) -> None:
        self.on_action = on_action
        self.app_name = app_name
        self.app_icon = app_icon
        self._lock = threading.Lock()
        self._notif_to_task: dict[int, str] = {}
        self._task_to_notif: dict[str, int] = {}
        self._backend: Optional[str] = None
        self._gio_bus: Any = None
        self._gio_subs: list[int] = []
        self._dbus_iface: Any = None
        self._dbus_matches: list[Any] = []
        self._init_backend()

    @property
    def available(self) -> bool:
        """Return True if a D-Bus notification backend is connected."""
        return self._backend is not None

    def _init_backend(self) -> None:
        if self._init_gio():
            self._backend = "gio"
            return
        if self._init_dbus_python():
            self._backend = "dbus"
            return
        self._backend = None

    def _init_gio(self) -> bool:
        try:
            from gi.repository import Gio  # type: ignore[import-untyped]

            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            if bus is None:
                return False
            sub_action = bus.signal_subscribe(
                NOTIF_BUS_NAME,
                NOTIF_INTERFACE,
                "ActionInvoked",
                NOTIF_OBJECT_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_gio_action_invoked,
            )
            sub_closed = bus.signal_subscribe(
                NOTIF_BUS_NAME,
                NOTIF_INTERFACE,
                "NotificationClosed",
                NOTIF_OBJECT_PATH,
                None,
                Gio.DBusSignalFlags.NONE,
                self._on_gio_notification_closed,
            )
            self._gio_bus = bus
            self._gio_subs = [sub_action, sub_closed]
            return True
        except Exception:
            self._gio_bus = None
            self._gio_subs = []
            return False

    def _init_dbus_python(self) -> bool:
        try:
            import dbus  # type: ignore[import-untyped]

            bus = dbus.SessionBus()
            proxy = bus.get_object(NOTIF_BUS_NAME, NOTIF_OBJECT_PATH)
            iface = dbus.Interface(proxy, NOTIF_INTERFACE)
            m1 = bus.add_signal_receiver(
                self._on_dbus_action_invoked,
                signal_name="ActionInvoked",
                dbus_interface=NOTIF_INTERFACE,
                path=NOTIF_OBJECT_PATH,
            )
            m2 = bus.add_signal_receiver(
                self._on_dbus_notification_closed,
                signal_name="NotificationClosed",
                dbus_interface=NOTIF_INTERFACE,
                path=NOTIF_OBJECT_PATH,
            )
            self._dbus_iface = iface
            self._dbus_matches = [m1, m2]
            return True
        except Exception:
            self._dbus_iface = None
            self._dbus_matches = []
            return False

    def _on_gio_action_invoked(
        self,
        _connection: Any,
        _sender: Any,
        _path: Any,
        _interface: Any,
        _signal: Any,
        params: Any,
    ) -> None:
        try:
            notif_id, action_key = params.unpack()
        except Exception:
            return
        self._dispatch_action(int(notif_id), str(action_key))

    def _on_gio_notification_closed(
        self,
        _connection: Any,
        _sender: Any,
        _path: Any,
        _interface: Any,
        _signal: Any,
        params: Any,
    ) -> None:
        try:
            notif_id, _reason = params.unpack()
        except Exception:
            return
        self._forget_notification(int(notif_id))

    def _on_dbus_action_invoked(self, notif_id: Any, action_key: Any) -> None:
        self._dispatch_action(int(notif_id), str(action_key))

    def _on_dbus_notification_closed(self, notif_id: Any, _reason: Any) -> None:
        self._forget_notification(int(notif_id))

    def _dispatch_action(self, notif_id: int, action_key: str) -> None:
        with self._lock:
            task_id = self._notif_to_task.get(notif_id)
        if not task_id or self.on_action is None:
            return
        normalized = ACTION_OPEN if action_key == "default" else action_key
        self.on_action(task_id, normalized)

    def _forget_notification(self, notif_id: int) -> None:
        with self._lock:
            task_id = self._notif_to_task.pop(notif_id, None)
            if task_id and self._task_to_notif.get(task_id) == notif_id:
                self._task_to_notif.pop(task_id, None)

    def _format_task_text(self, task: Task, reason: str) -> tuple[str, str]:
        if reason == "nag":
            summary = _("Urgent reminder: {title}").format(title=task.title)
        elif reason == "place_enter":
            summary = _("Arrived: {title}").format(title=task.title)
        elif reason == "place_leave":
            summary = _("Left: {title}").format(title=task.title)
        else:
            summary = _("Reminder: {title}").format(title=task.title)

        body_parts: list[str] = []
        if task.description.strip():
            body_parts.append(task.description.strip())
        if task.due_at and reason in ("due", "nag"):
            body_parts.append(_("Due: {due}").format(due=task.due_at))
        if not body_parts:
            body_parts.append(_("Task reminder"))
        return summary, "\n".join(body_parts)

    def notify_task(
        self,
        task: Task,
        urgent: bool = False,
        reason: str = "due",
        snooze_presets: Optional[list[str]] = None,
    ) -> Optional[int]:
        """Send an interactive notification for a task with Complete/Snooze/Open actions."""
        if self._backend is None:
            return None
        summary, body = self._format_task_text(task, reason)
        actions = build_task_actions(snooze_presets)
        with self._lock:
            replaces_id = self._task_to_notif.get(task.id, 0)
        notif_id = self._send(
            summary=summary,
            body=body,
            actions=actions,
            urgent=urgent,
            replaces_id=replaces_id,
            category="reminder",
        )
        if notif_id is not None:
            with self._lock:
                old_id = self._task_to_notif.get(task.id)
                if old_id is not None and old_id != notif_id:
                    self._notif_to_task.pop(old_id, None)
                self._task_to_notif[task.id] = notif_id
                self._notif_to_task[notif_id] = task.id
        return notif_id

    def close_task_notification(self, task_id: str) -> None:
        """Close the active notification associated with ``task_id``, if any."""
        with self._lock:
            notif_id = self._task_to_notif.get(task_id)
        if notif_id is not None:
            self.close(notif_id)

    def notify_feedback(self, title: str, body: str, timeout_ms: int = 3000) -> Optional[int]:
        """Send a brief, transient confirmation notification without action buttons."""
        if self._backend is None:
            return None
        return self._send(
            summary=title,
            body=body,
            actions=[],
            urgent=False,
            replaces_id=0,
            category="reminder",
            transient=True,
            expire_timeout_override=max(1000, int(timeout_ms)),
        )

    def notify_simple(self, title: str, body: str, urgent: bool = False) -> Optional[int]:
        """Send a simple notification without interactive task actions."""
        if self._backend is None:
            return None
        return self._send(
            summary=title,
            body=body,
            actions=[],
            urgent=urgent,
            replaces_id=0,
            category="device",
        )

    def _send(
        self,
        summary: str,
        body: str,
        actions: list[str],
        urgent: bool,
        replaces_id: int,
        category: str,
        transient: bool = False,
        expire_timeout_override: Optional[int] = None,
    ) -> Optional[int]:
        urgency_byte = 2 if urgent else 1
        if expire_timeout_override is not None:
            expire_timeout = int(expire_timeout_override)
        else:
            expire_timeout = 0 if urgent else -1

        if self._backend == "gio" and self._gio_bus is not None:
            try:
                from gi.repository import Gio, GLib  # type: ignore[import-untyped]

                hints = {
                    "urgency": GLib.Variant("y", urgency_byte),
                    "category": GLib.Variant("s", category),
                }
                if urgent:
                    hints["resident"] = GLib.Variant("b", True)
                if transient:
                    hints["transient"] = GLib.Variant("b", True)
                params = GLib.Variant(
                    "(susssasa{sv}i)",
                    (
                        self.app_name,
                        int(replaces_id),
                        self.app_icon,
                        summary,
                        body,
                        actions,
                        hints,
                        expire_timeout,
                    ),
                )
                res = self._gio_bus.call_sync(
                    NOTIF_BUS_NAME,
                    NOTIF_OBJECT_PATH,
                    NOTIF_INTERFACE,
                    "Notify",
                    params,
                    GLib.VariantType("(u)"),
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
                return int(res.unpack()[0])
            except Exception:
                return None

        if self._backend == "dbus" and self._dbus_iface is not None:
            try:
                import dbus  # type: ignore[import-untyped]

                hints: dict[str, Any] = {
                    "urgency": dbus.Byte(urgency_byte),
                    "category": dbus.String(category),
                }
                if urgent:
                    hints["resident"] = dbus.Boolean(True)
                if transient:
                    hints["transient"] = dbus.Boolean(True)
                nid = self._dbus_iface.Notify(
                    self.app_name,
                    dbus.UInt32(replaces_id),
                    self.app_icon,
                    summary,
                    body,
                    actions,
                    hints,
                    expire_timeout,
                )
                return int(nid)
            except Exception:
                return None

        return None

    def close(self, notif_id: int) -> None:
        """Close an active notification if supported."""
        if self._backend == "gio" and self._gio_bus is not None:
            try:
                from gi.repository import Gio, GLib  # type: ignore[import-untyped]

                self._gio_bus.call_sync(
                    NOTIF_BUS_NAME,
                    NOTIF_OBJECT_PATH,
                    NOTIF_INTERFACE,
                    "CloseNotification",
                    GLib.Variant("(u)", (int(notif_id),)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1000,
                    None,
                )
            except Exception:
                pass
        elif self._backend == "dbus" and self._dbus_iface is not None:
            try:
                import dbus  # type: ignore[import-untyped]

                self._dbus_iface.CloseNotification(dbus.UInt32(notif_id))
            except Exception:
                pass
        self._forget_notification(int(notif_id))

    def shutdown(self) -> None:
        """Unsubscribe from D-Bus signals and clear notification tracking."""
        if self._backend == "gio" and self._gio_bus is not None:
            for sub_id in self._gio_subs:
                try:
                    self._gio_bus.signal_unsubscribe(sub_id)
                except Exception:
                    pass
            self._gio_subs.clear()
            self._gio_bus = None
        elif self._backend == "dbus":
            for match in self._dbus_matches:
                try:
                    match.remove()
                except Exception:
                    pass
            self._dbus_matches.clear()
            self._dbus_iface = None
        with self._lock:
            self._notif_to_task.clear()
            self._task_to_notif.clear()
        self._backend = None
