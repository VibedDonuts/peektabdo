"""Session D-Bus service for PeekTabDo using Gio (graceful no-op if unavailable)."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Callable, Optional

from dateutil.tz import tzlocal

from ..app_meta import APP_NAME, AUTHOR, DBUS_INTERFACE, DBUS_NAME, DBUS_PATH, VERSION
from ..db import Database
from ..i18n import _
from ..models import AppEvent
from ..nlp import parse_task_input
from ..pomodoro import PomodoroEngine
from ..recurrence import compute_next_occurrence
from ..scheduler import compute_snooze_until
from .schema import (
    EVENT_POMODORO_CHANGED,
    EVENT_REMINDER_TRIGGERED,
    EVENT_TASK_COMPLETED,
    EVENT_TASK_CREATED,
    EVENT_TASK_UPDATED,
    EVENT_UI_QUICK_ADD,
    EVENT_UI_TOGGLE,
)

ConfigGetter = Callable[[], dict[str, Any]]
PublishFn = Callable[[str, dict[str, Any]], Any]
_log = logging.getLogger(__name__)
_VALID_VIEWS = frozenset(
    {"inbox", "today", "upcoming", "overdue", "places", "habits", "completed", "trash"}
)


def _minimize_signal_payload(event_type: str, data: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive task contents from broadcast session-bus signals."""
    if event_type == EVENT_REMINDER_TRIGGERED:
        return {
            "task_id": data.get("task_id"),
            "reason": data.get("reason"),
            "urgent": bool(data.get("urgent", False)),
            "triggered_at": data.get("triggered_at"),
        }
    if event_type.startswith("place."):
        place = data.get("place")
        return {
            "action": data.get("action"),
            "id": data.get("id") or (place.get("id") if isinstance(place, dict) else None),
            "transition": data.get("transition"),
        }
    if event_type == EVENT_POMODORO_CHANGED:
        return {
            k: data.get(k)
            for k in ("phase", "running", "paused", "remaining_sec", "duration_sec", "cycle", "task_id")
            if k in data
        }
    out: dict[str, Any] = {}
    for k in ("id", "action", "status", "list_id", "updated_at", "reason", "deleted", "reordered"):
        if k in data:
            out[k] = data[k]
    return out

_INTROSPECTION_XML = f"""
<node>
  <interface name="{DBUS_INTERFACE}">
    <method name="AddTaskQuick">
      <arg type="s" name="title_nlp" direction="in"/>
      <arg type="s" name="description" direction="in"/>
      <arg type="s" name="task_json" direction="out"/>
    </method>
    <method name="ListTasks">
      <arg type="s" name="view" direction="in"/>
      <arg type="s" name="tasks_json" direction="out"/>
    </method>
    <method name="CompleteTask">
      <arg type="s" name="task_id" direction="in"/>
      <arg type="s" name="task_json" direction="out"/>
    </method>
    <method name="SnoozeTask">
      <arg type="s" name="task_id" direction="in"/>
      <arg type="s" name="spec" direction="in"/>
      <arg type="s" name="task_json" direction="out"/>
    </method>
    <method name="TogglePanel">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="OpenQuickAdd">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="GetStatus">
      <arg type="s" name="status_json" direction="out"/>
    </method>
    <signal name="TaskChanged">
      <arg type="s" name="event_type"/>
      <arg type="s" name="payload_json"/>
    </signal>
    <signal name="ReminderTriggered">
      <arg type="s" name="payload_json"/>
    </signal>
    <signal name="PlaceChanged">
      <arg type="s" name="payload_json"/>
    </signal>
    <signal name="PomodoroChanged">
      <arg type="s" name="payload_json"/>
    </signal>
  </interface>
</node>
"""


class DBusService:
    """Exports PeekTabDo methods and signals on the user's session D-Bus."""

    def __init__(
        self,
        db: Database,
        config_getter: ConfigGetter,
        publish_event: PublishFn,
        pomodoro: Optional[PomodoroEngine] = None,
    ) -> None:
        self.db = db
        self.config_getter = config_getter
        self.publish_event = publish_event
        self.pomodoro = pomodoro

        self._gio: Any = None
        self._glib: Any = None
        self._connection: Any = None
        self._owner_id: Optional[int] = None
        self._registration_id: Optional[int] = None
        self._node_info: Any = None
        self._available = False
        self._name_owned = False

    @property
    def available(self) -> bool:
        """Return True if the D-Bus service is registered on the session bus."""
        return self._available

    @property
    def name_owned(self) -> bool:
        """Return True once the session bus name has been acquired."""
        return self._name_owned

    def _on_name_acquired(self, _connection: Any, _name: str) -> None:
        self._name_owned = True

    def _on_name_lost(self, _connection: Any, _name: str) -> None:
        self._name_owned = False

    def start(self) -> bool:
        """Attempt to claim the session bus name and export the D-Bus interface."""
        try:
            from gi.repository import Gio, GLib  # type: ignore[import-untyped]
        except Exception:
            return False

        try:
            self._gio = Gio
            self._glib = GLib
            self._node_info = Gio.DBusNodeInfo.new_for_xml(_INTROSPECTION_XML)
            iface_info = self._node_info.lookup_interface(DBUS_INTERFACE)
            connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            if connection is None:
                return False
            self._connection = connection
            self._registration_id = connection.register_object(
                DBUS_PATH,
                iface_info,
                self._on_method_call,
                None,
                None,
            )
            self._owner_id = Gio.bus_own_name_on_connection(
                connection,
                DBUS_NAME,
                Gio.BusNameOwnerFlags.NONE,
                self._on_name_acquired,
                self._on_name_lost,
            )
            self._available = True
            return True
        except Exception:
            self.stop()
            return False

    def stop(self) -> None:
        """Unregister the D-Bus object and release the owned bus name."""
        if self._owner_id is not None and self._gio is not None:
            try:
                self._gio.bus_unown_name(self._owner_id)
            except Exception:
                pass
        if (
            self._registration_id is not None
            and self._connection is not None
        ):
            try:
                self._connection.unregister_object(self._registration_id)
            except Exception:
                pass
        self._owner_id = None
        self._registration_id = None
        self._connection = None
        self._available = False
        self._name_owned = False

    # ------------------------------------------------------------------
    # Signal emission
    # ------------------------------------------------------------------

    def emit_event(self, event: AppEvent) -> None:
        """Forward an internal AppEvent as the matching D-Bus signal."""
        if not self._available or self._connection is None or self._glib is None:
            return
        etype = event.event_type
        payload_json = json.dumps(_minimize_signal_payload(etype, event.data), ensure_ascii=False)
        try:
            if etype == EVENT_REMINDER_TRIGGERED:
                self._connection.emit_signal(
                    None,
                    DBUS_PATH,
                    DBUS_INTERFACE,
                    "ReminderTriggered",
                    self._glib.Variant("(s)", (payload_json,)),
                )
            elif etype.startswith("place."):
                self._connection.emit_signal(
                    None,
                    DBUS_PATH,
                    DBUS_INTERFACE,
                    "PlaceChanged",
                    self._glib.Variant("(s)", (payload_json,)),
                )
            elif etype == EVENT_POMODORO_CHANGED:
                self._connection.emit_signal(
                    None,
                    DBUS_PATH,
                    DBUS_INTERFACE,
                    "PomodoroChanged",
                    self._glib.Variant("(s)", (payload_json,)),
                )
            elif (
                etype.startswith("task.")
                or etype.startswith("list.")
                or etype.startswith("tag.")
                or etype.startswith("template.")
                or etype.startswith("trash.")
            ):
                self._connection.emit_signal(
                    None,
                    DBUS_PATH,
                    DBUS_INTERFACE,
                    "TaskChanged",
                    self._glib.Variant("(ss)", (etype, payload_json)),
                )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Method dispatch
    # ------------------------------------------------------------------

    def _on_method_call(
        self,
        _connection: Any,
        _sender: str,
        _object_path: str,
        _interface_name: str,
        method_name: str,
        parameters: Any,
        invocation: Any,
    ) -> None:
        GLib = self._glib
        try:
            if method_name == "AddTaskQuick":
                title_nlp, description = parameters.unpack()
                result_json = self._add_task_quick(str(title_nlp), str(description))
                invocation.return_value(GLib.Variant("(s)", (result_json,)))
            elif method_name == "ListTasks":
                (view,) = parameters.unpack()
                result_json = self._list_tasks(str(view))
                invocation.return_value(GLib.Variant("(s)", (result_json,)))
            elif method_name == "CompleteTask":
                (task_id,) = parameters.unpack()
                result_json = self._complete_task(str(task_id))
                invocation.return_value(GLib.Variant("(s)", (result_json,)))
            elif method_name == "SnoozeTask":
                task_id, spec = parameters.unpack()
                result_json = self._snooze_task(str(task_id), str(spec))
                invocation.return_value(GLib.Variant("(s)", (result_json,)))
            elif method_name == "TogglePanel":
                self.publish_event(EVENT_UI_TOGGLE, {})
                invocation.return_value(GLib.Variant("(b)", (True,)))
            elif method_name == "OpenQuickAdd":
                self.publish_event(EVENT_UI_QUICK_ADD, {})
                invocation.return_value(GLib.Variant("(b)", (True,)))
            elif method_name == "GetStatus":
                result_json = self._get_status()
                invocation.return_value(GLib.Variant("(s)", (result_json,)))
            else:
                invocation.return_dbus_error(
                    f"{DBUS_INTERFACE}.Error.UnknownMethod",
                    _("Unknown D-Bus method: {name}").format(name=method_name),
                )
        except Exception:
            _log.exception("D-Bus method %s failed", method_name)
            invocation.return_dbus_error(
                f"{DBUS_INTERFACE}.Error.Failed",
                _("Operation failed."),
            )

    def _add_task_quick(self, title_nlp: str, description: str) -> str:
        parsed = parse_task_input(title_nlp)
        title = parsed.title.strip()
        if not title:
            return json.dumps({"error": _("Task title cannot be empty.")})
        list_id: Optional[str] = None
        if parsed.list_name:
            found_list = self.db.find_list_by_name(parsed.list_name)
            if found_list:
                list_id = found_list.id
        place_id: Optional[str] = None
        if parsed.place_name:
            found_place = self.db.find_place_by_name(parsed.place_name)
            if found_place:
                place_id = found_place.id
        task = self.db.create_task(
            title=title,
            description=description or "",
            list_id=list_id,
            priority=parsed.priority or 0,
            due_at=parsed.due_at,
            end_at=parsed.end_at,
            all_day=parsed.all_day,
            rrule=parsed.rrule,
            recurrence_mode=parsed.recurrence_mode,
            nag_enabled=parsed.nag_enabled,
            place_id=place_id,
            tags=parsed.tags,
        )
        data = task.to_dict()
        self.publish_event(EVENT_TASK_CREATED, data)
        return json.dumps(data, ensure_ascii=False)

    def _list_tasks(self, view: str) -> str:
        normalized_view = view.strip() or None
        if normalized_view is not None and normalized_view not in _VALID_VIEWS:
            return json.dumps({"error": _("Invalid view name.")})
        tasks = self.db.list_tasks(view=normalized_view)
        return json.dumps([t.to_dict() for t in tasks], ensure_ascii=False)

    def _complete_task(self, task_id: str) -> str:
        trash_mode = bool(self.config_getter().get("trash_completed_mode", True))
        updated = self.db.complete_task(
            task_id,
            trash_completed_mode=trash_mode,
            next_due_fn=compute_next_occurrence,
        )
        if updated is None:
            return json.dumps({"error": _("Task not found.")})
        data = updated.to_dict()
        self.publish_event(EVENT_TASK_COMPLETED, data)
        return json.dumps(data, ensure_ascii=False)

    def _snooze_task(self, task_id: str, spec: str) -> str:
        if self.db.get_task(task_id) is None:
            return json.dumps({"error": _("Task not found.")})
        try:
            target = compute_snooze_until(spec, datetime.now(tzlocal()))
        except ValueError:
            return json.dumps({"error": _("Invalid snooze specification.")})
        updated = self.db.update_task(
            task_id,
            snoozed_until=target.replace(microsecond=0).isoformat(),
        )
        if updated is None:
            return json.dumps({"error": _("Task not found.")})
        data = updated.to_dict()
        self.publish_event(EVENT_TASK_UPDATED, data)
        return json.dumps(data, ensure_ascii=False)

    def _get_status(self) -> str:
        payload = {
            "status": "ok",
            "app": APP_NAME,
            "version": VERSION,
            "author": AUTHOR,
            "tasks_active": len(self.db.list_tasks()),
            "pomodoro": self.pomodoro.status() if self.pomodoro is not None else None,
        }
        return json.dumps(payload, ensure_ascii=False)
