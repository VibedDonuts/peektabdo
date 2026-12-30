"""Non-blocking Unix-socket REST & SSE client for the PeekTabDo daemon.

All HTTP requests execute on a background ThreadPoolExecutor and marshal
callbacks back onto the GTK main loop via ``GLib.idle_add``.

Author: AtomicDonuts
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from ..api import schema
from ..config import get_default_socket_path

log = logging.getLogger(__name__)

Callback = Callable[[Optional[Any], Optional[Exception]], None]
EventCallback = Callable[[str, dict[str, Any]], None]
StatusCallback = Callable[[bool], None]


def _q(val: Any) -> str:
    """Percent-encode a URL path segment completely."""
    return urllib.parse.quote(str(val), safe="")


def _idle_add(fn: Callable[..., Any], *args: Any) -> None:
    try:
        from gi.repository import GLib  # type: ignore

        def _runner() -> bool:
            fn(*args)
            return False

        GLib.idle_add(_runner)
    except Exception as exc:
        log.warning("Dropping UI callback because GLib.idle_add failed: %s", exc)


class _UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 connection over a local AF_UNIX stream socket."""

    def __init__(self, socket_path: str, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


class ApiError(RuntimeError):
    """Error returned by the local PeekTabDo daemon."""

    def __init__(self, status: int, message: str, payload: Any = None) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.payload = payload


class ApiClient:
    """Async-to-GTK client for the PeekTabDo daemon Unix domain socket."""

    def __init__(
        self,
        socket_path: Optional[str] = None,
        *,
        max_workers: int = 4,
        on_event: Optional[EventCallback] = None,
        on_connection_change: Optional[StatusCallback] = None,
    ) -> None:
        self.socket_path = socket_path or str(get_default_socket_path())
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="peektabdo-api")
        self._on_event = on_event
        self._on_connection_change = on_connection_change

        self._sse_stop = threading.Event()
        self._sse_thread: Optional[threading.Thread] = None
        self._sse_conn: Optional[_UnixHTTPConnection] = None
        self._sse_lock = threading.Lock()
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    def set_event_callback(self, cb: Optional[EventCallback]) -> None:
        self._on_event = cb

    def set_connection_callback(self, cb: Optional[StatusCallback]) -> None:
        self._on_connection_change = cb

    def _set_connected(self, state: bool) -> None:
        if self._connected != state:
            self._connected = state
            if self._on_connection_change is not None:
                _idle_add(self._on_connection_change, state)

    def start_events(self) -> None:
        """Start the background SSE listener thread."""
        if self._sse_thread is not None and self._sse_thread.is_alive():
            return
        self._sse_stop.clear()
        self._sse_thread = threading.Thread(
            target=self._sse_loop,
            name="peektabdo-sse",
            daemon=True,
        )
        self._sse_thread.start()

    def stop(self) -> None:
        """Stop SSE listener and shut down worker threads."""
        self._sse_stop.set()
        with self._sse_lock:
            conn = self._sse_conn
            self._sse_conn = None
        if conn is not None:
            try:
                sock = conn.sock
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                pass
            try:
                conn.close()
            except Exception:
                pass
        self._executor.shutdown(wait=False, cancel_futures=True)

    def _sse_loop(self) -> None:
        backoff = 0.5
        while not self._sse_stop.is_set():
            conn: Optional[_UnixHTTPConnection] = None
            try:
                conn = _UnixHTTPConnection(self.socket_path, timeout=90.0)
                conn.connect()
                with self._sse_lock:
                    if self._sse_stop.is_set():
                        conn.close()
                        return
                    self._sse_conn = conn
                conn.putrequest("GET", schema.ROUTE_EVENTS)
                conn.putheader("Accept", "text/event-stream")
                conn.putheader("Cache-Control", "no-cache")
                conn.endheaders()
                resp = conn.getresponse()
                if resp.status >= 400:
                    raise ApiError(resp.status, resp.reason or "SSE rejected")

                self._set_connected(True)
                backoff = 0.5

                event_type = "message"
                data_lines: list[str] = []
                while not self._sse_stop.is_set():
                    raw_line = resp.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if data_lines:
                            raw_data = "\n".join(data_lines)
                            try:
                                parsed = json.loads(raw_data)
                            except json.JSONDecodeError:
                                parsed = {"raw": raw_data}
                            if not isinstance(parsed, dict):
                                parsed = {"value": parsed}
                            payload = (
                                parsed["data"]
                                if isinstance(parsed, dict)
                                and "event_type" in parsed
                                and isinstance(parsed.get("data"), dict)
                                else parsed
                            )
                            if self._on_event is not None and not self._sse_stop.is_set():
                                _idle_add(self._on_event, event_type, payload)
                        event_type = "message"
                        data_lines = []
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_type = line[6:].strip() or "message"
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
            except Exception as exc:
                if not self._sse_stop.is_set():
                    log.debug("SSE connection error (retry in %.1fs): %s", backoff, exc)
            finally:
                with self._sse_lock:
                    if self._sse_conn is conn:
                        self._sse_conn = None
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if not self._sse_stop.is_set():
                    self._set_connected(False)

            if self._sse_stop.is_set():
                break
            self._sse_stop.wait(backoff)
            backoff = min(10.0, backoff * 1.8)

    def _request_sync(
        self,
        method: str,
        path: str,
        body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        timeout: float = 10.0,
    ) -> Any:
        url = path
        if params:
            filtered = {k: str(v) for k, v in params.items() if v is not None and v != ""}
            if filtered:
                url = f"{path}?{urllib.parse.urlencode(filtered)}"

        headers = {"Accept": "application/json"}
        payload_bytes: Optional[bytes] = None
        if body is not None:
            payload_bytes = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        conn = _UnixHTTPConnection(self.socket_path, timeout=timeout)
        try:
            conn.request(method, url, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            text = raw.decode("utf-8", errors="replace") if raw else ""
            data: Any = None
            if text:
                ctype = (resp.getheader("Content-Type") or "").lower()
                if "json" in ctype or text.startswith("{") or text.startswith("["):
                    try:
                        data = json.loads(text)
                    except json.JSONDecodeError:
                        data = text
                else:
                    data = text
            if resp.status >= 400:
                msg = resp.reason or "Request failed"
                if isinstance(data, dict):
                    msg = str(data.get("error") or data.get("message") or msg)
                elif isinstance(data, str) and data.strip():
                    msg = data.strip()
                raise ApiError(resp.status, msg, data)
            self._set_connected(True)
            return data
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _call(
        self,
        method: str,
        path: str,
        callback: Optional[Callback] = None,
        *,
        body: Optional[dict[str, Any]] = None,
        params: Optional[dict[str, Any]] = None,
        timeout: float = 10.0,
    ) -> None:
        def _worker() -> None:
            try:
                result = self._request_sync(method, path, body=body, params=params, timeout=timeout)
            except Exception as exc:
                if callback is not None:
                    _idle_add(callback, None, exc)
                else:
                    log.debug("API %s %s failed: %s", method, path, exc)
                return
            if callback is not None:
                _idle_add(callback, result, None)

        self._executor.submit(_worker)

    # ------------------------------------------------------------------
    # Health & Config
    # ------------------------------------------------------------------

    def health(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_HEALTH, callback)

    def get_config(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_CONFIG, callback)

    def patch_config(self, patch: dict[str, Any], callback: Optional[Callback] = None) -> None:
        self._call("PATCH", schema.ROUTE_CONFIG, callback, body=patch)

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    def list_tasks(
        self,
        callback: Optional[Callback] = None,
        *,
        view: Optional[str] = None,
        list_id: Optional[str] = None,
        tag: Optional[str] = None,
        place_id: Optional[str] = None,
        query: Optional[str] = None,
        priority: Optional[int] = None,
        trash_filter: Optional[str] = None,
    ) -> None:
        params: dict[str, Any] = {
            "view": view,
            "list_id": list_id,
            "tag": tag,
            "place_id": place_id,
            "q": query,
            "priority": priority,
            "trash_filter": trash_filter,
        }
        self._call("GET", schema.ROUTE_TASKS, callback, params=params)

    def get_task(self, task_id: str, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_TASK.format(task_id=_q(task_id)), callback)

    def parse_task(self, text: str, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_TASKS_PARSE, callback, body={"text": text})

    def create_task(self, payload: dict[str, Any], callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_TASKS, callback, body=payload)

    def update_task(
        self,
        task_id: str,
        payload: dict[str, Any],
        callback: Optional[Callback] = None,
    ) -> None:
        self._call("PATCH", schema.ROUTE_TASK.format(task_id=_q(task_id)), callback, body=payload)

    def delete_task(
        self,
        task_id: str,
        *,
        permanent: bool = False,
        callback: Optional[Callback] = None,
    ) -> None:
        params = {"hard": "true"} if permanent else None
        self._call("DELETE", schema.ROUTE_TASK.format(task_id=_q(task_id)), callback, params=params)

    def reorder_tasks(self, task_ids: list[str], callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_TASKS_REORDER, callback, body={"task_ids": task_ids})

    def complete_task(self, task_id: str, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_TASK_COMPLETE.format(task_id=_q(task_id)), callback)

    def uncheck_task(self, task_id: str, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_TASK_UNCHECK.format(task_id=_q(task_id)), callback)

    def skip_task(self, task_id: str, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_TASK_SKIP.format(task_id=_q(task_id)), callback)

    def snooze_task(
        self,
        task_id: str,
        until: str = "15m",
        callback: Optional[Callback] = None,
    ) -> None:
        self._call(
            "POST",
            schema.ROUTE_TASK_SNOOZE.format(task_id=_q(task_id)),
            callback,
            body={"until": until},
        )

    def restore_task(self, task_id: str, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_TASK_RESTORE.format(task_id=_q(task_id)), callback)

    # ------------------------------------------------------------------
    # Checklists
    # ------------------------------------------------------------------

    def add_checklist_item(
        self,
        task_id: str,
        text: str,
        callback: Optional[Callback] = None,
    ) -> None:
        self._call(
            "POST",
            schema.ROUTE_TASK_CHECKLIST.format(task_id=_q(task_id)),
            callback,
            body={"text": text},
        )

    def update_checklist_item(
        self,
        item_id: str,
        payload: dict[str, Any],
        callback: Optional[Callback] = None,
    ) -> None:
        self._call(
            "PATCH",
            schema.ROUTE_CHECKLIST_ITEM.format(item_id=_q(item_id)),
            callback,
            body=payload,
        )

    def delete_checklist_item(self, item_id: str, callback: Optional[Callback] = None) -> None:
        self._call("DELETE", schema.ROUTE_CHECKLIST_ITEM.format(item_id=_q(item_id)), callback)

    def reorder_checklist(
        self,
        task_id: str,
        item_ids: list[str],
        callback: Optional[Callback] = None,
    ) -> None:
        self._call(
            "POST",
            schema.ROUTE_TASK_CHECKLIST_REORDER.format(task_id=_q(task_id)),
            callback,
            body={"item_ids": item_ids},
        )

    # ------------------------------------------------------------------
    # Attachments & Habits
    # ------------------------------------------------------------------

    def add_attachment(
        self,
        task_id: str,
        kind: str,
        target: str,
        label: str = "",
        callback: Optional[Callback] = None,
    ) -> None:
        self._call(
            "POST",
            schema.ROUTE_TASK_ATTACHMENTS.format(task_id=_q(task_id)),
            callback,
            body={"kind": kind, "target": target, "label": label or target},
        )

    def delete_attachment(self, attachment_id: str, callback: Optional[Callback] = None) -> None:
        self._call(
            "DELETE",
            schema.ROUTE_ATTACHMENT.format(attachment_id=_q(attachment_id)),
            callback,
        )

    def get_habit_logs(self, task_id: str, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_TASK_HABITS.format(task_id=_q(task_id)), callback)

    # ------------------------------------------------------------------
    # Lists & Tags
    # ------------------------------------------------------------------

    def list_lists(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_LISTS, callback)

    def create_list(self, payload: dict[str, Any], callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_LISTS, callback, body=payload)

    def update_list(
        self,
        list_id: str,
        payload: dict[str, Any],
        callback: Optional[Callback] = None,
    ) -> None:
        self._call("PATCH", schema.ROUTE_LIST.format(list_id=_q(list_id)), callback, body=payload)

    def delete_list(self, list_id: str, callback: Optional[Callback] = None) -> None:
        self._call("DELETE", schema.ROUTE_LIST.format(list_id=_q(list_id)), callback)

    def list_tags(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_TAGS, callback)

    def create_tag(self, payload: dict[str, Any], callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_TAGS, callback, body=payload)

    def delete_tag(self, tag_id: str, callback: Optional[Callback] = None) -> None:
        self._call("DELETE", schema.ROUTE_TAG.format(tag_id=_q(tag_id)), callback)

    # ------------------------------------------------------------------
    # Places & Wi-Fi
    # ------------------------------------------------------------------

    def list_places(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_PLACES, callback)

    def get_current_place(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_PLACES_CURRENT, callback)

    def get_known_wifi(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_PLACES_KNOWN_WIFI, callback)

    def create_place(self, payload: dict[str, Any], callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_PLACES, callback, body=payload)

    def update_place(
        self,
        place_id: str,
        payload: dict[str, Any],
        callback: Optional[Callback] = None,
    ) -> None:
        self._call("PATCH", schema.ROUTE_PLACE.format(place_id=_q(place_id)), callback, body=payload)

    def delete_place(self, place_id: str, callback: Optional[Callback] = None) -> None:
        self._call("DELETE", schema.ROUTE_PLACE.format(place_id=_q(place_id)), callback)

    # ------------------------------------------------------------------
    # Templates
    # ------------------------------------------------------------------

    def list_templates(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_TEMPLATES, callback)

    def create_template(
        self,
        name: str,
        payload: dict[str, Any],
        callback: Optional[Callback] = None,
    ) -> None:
        self._call("POST", schema.ROUTE_TEMPLATES, callback, body={"name": name, "payload": payload})

    def use_template(
        self,
        template_id: str,
        overrides: Optional[dict[str, Any]] = None,
        callback: Optional[Callback] = None,
    ) -> None:
        self._call(
            "POST",
            schema.ROUTE_TEMPLATE_USE.format(template_id=_q(template_id)),
            callback,
            body=overrides or {},
        )

    def save_template_from_task(
        self,
        task_id: str,
        name: Optional[str] = None,
        callback: Optional[Callback] = None,
    ) -> None:
        body = {"name": name} if name else {}
        self._call("POST", schema.ROUTE_TEMPLATE_FROM_TASK.format(task_id=_q(task_id)), callback, body=body)

    def delete_template(self, template_id: str, callback: Optional[Callback] = None) -> None:
        self._call("DELETE", schema.ROUTE_TEMPLATE.format(template_id=_q(template_id)), callback)

    # ------------------------------------------------------------------
    # Trash
    # ------------------------------------------------------------------

    def empty_trash(
        self,
        trash_filter: str = "all",
        callback: Optional[Callback] = None,
    ) -> None:
        body: dict[str, Any] = {}
        if trash_filter in ("completed", "deleted"):
            body["reason"] = trash_filter
        self._call("POST", schema.ROUTE_TRASH_EMPTY, callback, body=body)

    # ------------------------------------------------------------------
    # Pomodoro
    # ------------------------------------------------------------------

    def pomodoro_status(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_POMODORO_STATUS, callback)

    def pomodoro_start(
        self,
        task_id: Optional[str] = None,
        callback: Optional[Callback] = None,
    ) -> None:
        self._call("POST", schema.ROUTE_POMODORO_START, callback, body={"task_id": task_id})

    def pomodoro_pause(self, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_POMODORO_PAUSE, callback)

    def pomodoro_resume(self, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_POMODORO_RESUME, callback)

    def pomodoro_stop(self, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_POMODORO_STOP, callback)

    def pomodoro_skip(self, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_POMODORO_SKIP, callback)

    # ------------------------------------------------------------------
    # Export / Import & Sync
    # ------------------------------------------------------------------

    def export_data(self, fmt: str = "json", callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_EXPORT, callback, params={"format": fmt})

    def import_data(
        self,
        fmt: str,
        content: str,
        callback: Optional[Callback] = None,
    ) -> None:
        self._call("POST", schema.ROUTE_IMPORT, callback, body={"format": fmt, "content": content})

    def list_sync_providers(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_SYNC_PROVIDERS, callback)

    def calendar_status(self, callback: Optional[Callback] = None) -> None:
        self._call("GET", schema.ROUTE_CALENDAR_STATUS, callback)

    def calendar_sync(self, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_CALENDAR_SYNC, callback)

    def request_ui_toggle(self, callback: Optional[Callback] = None) -> None:
        self._call("POST", schema.ROUTE_UI_TOGGLE, callback)
