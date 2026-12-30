"""Local REST and SSE API server over Unix domain socket and authenticated loopback TCP."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import os
import socket
import sqlite3
import stat
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from aiohttp import web
from dateutil.tz import tzlocal

from ..app_meta import APP_NAME, AUTHOR, VERSION
from ..config import is_allowed_socket_path, update_config
from ..db import (
    MAX_NAG_INTERVAL_MIN,
    MAX_REMIND_OFFSET_MIN,
    MAX_SNOOZE_MINUTES,
    Database,
    _parse_iso,
    validate_attachment_target,
    validate_iso_datetime,
)
from ..i18n import _
from ..io_formats import export_ics, export_json, export_markdown, import_ics, import_json
from ..models import AppEvent
from ..nlp import parse_task_input
from ..places import GeoMonitor, PlaceEngine, WifiMonitor, place_matches
from ..pomodoro import PomodoroEngine
from ..recurrence import (
    InvalidRRuleError,
    calculate_streaks,
    compute_next_occurrence,
    validate_rrule,
)
from ..scheduler import compute_snooze_until
from ..sync import SyncEngine
from .schema import (
    EVENT_CONFIG_CHANGED,
    EVENT_LIST_CHANGED,
    EVENT_PLACE_CHANGED,
    EVENT_TAG_CHANGED,
    EVENT_TASK_COMPLETED,
    EVENT_TASK_CREATED,
    EVENT_TASK_DELETED,
    EVENT_TASK_RESTORED,
    EVENT_TASK_UPDATED,
    EVENT_TEMPLATE_CHANGED,
    EVENT_TRASH_EMPTIED,
    EVENT_UI_OPEN,
    EVENT_UI_QUICK_ADD,
    EVENT_UI_TOGGLE,
    ROUTE_ATTACHMENT,
    ROUTE_CALENDAR_STATUS,
    ROUTE_CALENDAR_SYNC,
    ROUTE_CHECKLIST_ITEM,
    ROUTE_CONFIG,
    ROUTE_EVENTS,
    ROUTE_EXPORT,
    ROUTE_HEALTH,
    ROUTE_IMPORT,
    ROUTE_LIST,
    ROUTE_LISTS,
    ROUTE_PLACE,
    ROUTE_PLACES,
    ROUTE_PLACES_CURRENT,
    ROUTE_PLACES_KNOWN_WIFI,
    ROUTE_POMODORO_PAUSE,
    ROUTE_POMODORO_RESUME,
    ROUTE_POMODORO_SKIP,
    ROUTE_POMODORO_START,
    ROUTE_POMODORO_STATUS,
    ROUTE_POMODORO_STOP,
    ROUTE_SYNC_PROVIDERS,
    ROUTE_TAG,
    ROUTE_TAGS,
    ROUTE_TASK,
    ROUTE_TASK_ATTACHMENTS,
    ROUTE_TASK_CHECKLIST,
    ROUTE_TASK_CHECKLIST_REORDER,
    ROUTE_TASK_COMPLETE,
    ROUTE_TASK_HABITS,
    ROUTE_TASK_RESTORE,
    ROUTE_TASK_SKIP,
    ROUTE_TASK_SNOOZE,
    ROUTE_TASK_UNCHECK,
    ROUTE_TASKS,
    ROUTE_TASKS_PARSE,
    ROUTE_TASKS_REORDER,
    ROUTE_TEMPLATE,
    ROUTE_TEMPLATE_FROM_TASK,
    ROUTE_TEMPLATE_USE,
    ROUTE_TEMPLATES,
    ROUTE_TRASH_EMPTY,
    ROUTE_UI_OPEN,
    ROUTE_UI_QUICK_ADD,
    ROUTE_UI_TOGGLE,
)

ConfigGetter = Callable[[], dict[str, Any]]
ConfigUpdater = Callable[[dict[str, Any]], dict[str, Any]]
EventListener = Callable[[AppEvent], None]

_SSE_KEEPALIVE_SEC = 15.0
_MAX_REQUEST_SIZE = 10 * 1024 * 1024
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_log = logging.getLogger(__name__)


class TooManySubscribersError(RuntimeError):
    """Raised when the EventHub subscriber limit is reached."""


def _is_allowed_host(host_header: Optional[str]) -> bool:
    if not host_header:
        return True
    raw = host_header.strip().lower()
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        hostname = raw[1:end]
        rest = raw[end + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return False
    else:
        if raw.count(":") > 1:
            hostname = raw
        elif ":" in raw:
            hostname, port_str = raw.rsplit(":", 1)
            if not port_str.isdigit():
                return False
        else:
            hostname = raw
    return hostname in _ALLOWED_LOOPBACK_HOSTS


def _validate_coord(value: Any, name: str, low: float, high: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Field '{name}' must be a number.") from exc
    if not math.isfinite(num) or not (low <= num <= high):
        raise ValueError(f"Field '{name}' must be between {low} and {high}.")
    return num


class EventHub:
    """Thread-safe asyncio pub/sub fan-out for SSE streams and local listeners."""

    def __init__(self, max_subscribers: int = 64) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._subscribers: set[asyncio.Queue[AppEvent]] = set()
        self._listeners: list[EventListener] = []
        self._lock = __import__("threading").RLock()
        self.max_subscribers = max(1, int(max_subscribers))

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Bind the asyncio event loop used to deliver cross-thread events."""
        with self._lock:
            self._loop = loop

    def add_listener(self, listener: EventListener) -> None:
        """Register a synchronous listener called for every published event."""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: EventListener) -> None:
        """Unregister a previously added synchronous listener."""
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def subscribe(self, maxsize: int = 256) -> asyncio.Queue[AppEvent]:
        """Subscribe to published events with a bounded asyncio queue."""
        queue: asyncio.Queue[AppEvent] = asyncio.Queue(maxsize=max(1, maxsize))
        with self._lock:
            if len(self._subscribers) >= self.max_subscribers:
                raise TooManySubscribersError("Too many active event stream subscribers.")
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[AppEvent]) -> None:
        """Remove a subscriber queue."""
        with self._lock:
            self._subscribers.discard(queue)

    def _enqueue(self, queue: asyncio.Queue[AppEvent], event: AppEvent) -> None:
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def publish(self, event_type: str, data: Optional[dict[str, Any]] = None) -> AppEvent:
        """Publish an event to all listeners and SSE subscribers (thread-safe)."""
        event = AppEvent(event_type=event_type, data=dict(data or {}))
        with self._lock:
            listeners = list(self._listeners)
            subscribers = list(self._subscribers)
            loop = self._loop

        for listener in listeners:
            try:
                listener(event)
            except Exception:
                _log.exception("EventHub listener failed for %s", event_type)

        if not subscribers:
            return event

        running_loop: Optional[asyncio.AbstractEventLoop] = None
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if loop is not None and running_loop is loop:
            for queue in subscribers:
                self._enqueue(queue, event)
        elif loop is not None and loop.is_running() and not loop.is_closed():
            for queue in subscribers:
                try:
                    loop.call_soon_threadsafe(self._enqueue, queue, event)
                except RuntimeError:
                    pass
        else:
            for queue in subscribers:
                self._enqueue(queue, event)

        return event


def _parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _json_error(message: str, status: int, headers: Optional[dict[str, str]] = None) -> web.Response:
    return web.json_response({"error": message}, status=status, headers=headers)


async def _read_json(request: web.Request, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.read()
    if not raw or not raw.strip():
        if allow_empty:
            return {}
        raise web.HTTPBadRequest(
            text=json.dumps({"error": _("Request body must be valid JSON.")}),
            content_type="application/json",
        )
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": _("Invalid JSON payload.")}),
            content_type="application/json",
        ) from exc
    if not isinstance(parsed, dict):
        raise web.HTTPBadRequest(
            text=json.dumps({"error": _("JSON payload must be an object.")}),
            content_type="application/json",
        )
    return parsed


def _dedupe_tags(tags: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        name = str(raw).strip().lstrip("#")
        if not name:
            continue
        key = name.lower()
        if key not in seen:
            seen.add(key)
            result.append(name)
    return result


def _parse_bounded_int(
    value: Any,
    field_name: str,
    minimum: int,
    maximum: int,
) -> tuple[Optional[int], Optional[web.Response]]:
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return (
            None,
            _json_error(
                _("Field '{field}' must be an integer between {min} and {max}.").format(
                    field=field_name, min=minimum, max=maximum
                ),
                400,
            ),
        )
    if not minimum <= value <= maximum:
        return (
            None,
            _json_error(
                _("Field '{field}' must be between {min} and {max}.").format(
                    field=field_name, min=minimum, max=maximum
                ),
                400,
            ),
        )
    return (value, None)


def _validate_date_range(
    due_at: Optional[str], end_at: Optional[str]
) -> Optional[web.Response]:
    if due_at is not None and end_at is not None:
        due_dt = _parse_iso(due_at)
        end_dt = _parse_iso(end_at)
        if due_dt is not None and end_dt is not None and end_dt < due_dt:
            return _json_error(_("Field 'end_at' cannot be earlier than 'due_at'."), 400)
    return None


class ApiServer:
    """aiohttp REST and SSE server listening on Unix socket and/or authenticated TCP."""

    def __init__(
        self,
        db: Database,
        event_hub: EventHub,
        token: str,
        config_getter: ConfigGetter,
        config_updater: Optional[ConfigUpdater] = None,
        pomodoro: Optional[PomodoroEngine] = None,
        wifi_monitor: Optional[WifiMonitor] = None,
        geo_monitor: Optional[GeoMonitor] = None,
        place_engine: Optional[PlaceEngine] = None,
        sync_engine: Optional[SyncEngine] = None,
        mint_calendar: Optional[Any] = None,
        unix_socket_path: Optional[str | Path] = None,
        http_enabled: bool = True,
        http_host: str = "127.0.0.1",
        http_port: int = 18742,
    ) -> None:
        self.db = db
        self.hub = event_hub
        self.token = token
        self.config_getter = config_getter
        self.config_updater = config_updater or (lambda patch: update_config(patch))
        self.pomodoro = pomodoro
        self.wifi_monitor = wifi_monitor
        self.geo_monitor = geo_monitor
        self.place_engine = place_engine
        self.sync_engine = sync_engine
        self.mint_calendar = mint_calendar

        self.unix_socket_path: Optional[Path] = (
            Path(unix_socket_path).expanduser() if unix_socket_path else None
        )
        self.http_enabled = bool(http_enabled)
        self.http_host = http_host if http_host in ("127.0.0.1", "localhost", "::1") else "127.0.0.1"
        self.http_port = int(http_port)
        self.actual_http_port: Optional[int] = None

        self._unix_runner: Optional[web.AppRunner] = None
        self._tcp_runner: Optional[web.AppRunner] = None
        self._unix_site: Optional[web.UnixSite] = None
        self._tcp_site: Optional[web.TCPSite] = None

    def _build_app(self, require_auth: bool) -> web.Application:
        middlewares: list[Any] = [self._error_middleware]
        if require_auth:
            middlewares.append(self._host_check_middleware)
            middlewares.append(self._bearer_auth_middleware)
        app = web.Application(middlewares=middlewares, client_max_size=_MAX_REQUEST_SIZE)
        app.add_routes(
            [
                web.get(ROUTE_HEALTH, self.handle_health),
                web.get(ROUTE_CONFIG, self.handle_get_config),
                web.patch(ROUTE_CONFIG, self.handle_patch_config),
                web.get(ROUTE_EVENTS, self.handle_events),
                # Tasks (register static subpaths before /{task_id})
                web.get(ROUTE_TASKS, self.handle_list_tasks),
                web.post(ROUTE_TASKS, self.handle_create_task),
                web.post(ROUTE_TASKS_PARSE, self.handle_parse_task),
                web.post(ROUTE_TASKS_REORDER, self.handle_reorder_tasks),
                web.get(ROUTE_TASK, self.handle_get_task),
                web.patch(ROUTE_TASK, self.handle_update_task),
                web.delete(ROUTE_TASK, self.handle_delete_task),
                web.post(ROUTE_TASK_COMPLETE, self.handle_complete_task),
                web.post(ROUTE_TASK_UNCHECK, self.handle_uncheck_task),
                web.post(ROUTE_TASK_SKIP, self.handle_skip_task),
                web.post(ROUTE_TASK_SNOOZE, self.handle_snooze_task),
                web.post(ROUTE_TASK_RESTORE, self.handle_restore_task),
                web.post(ROUTE_TASK_CHECKLIST, self.handle_add_checklist_item),
                web.post(ROUTE_TASK_CHECKLIST_REORDER, self.handle_reorder_checklist),
                web.patch(ROUTE_CHECKLIST_ITEM, self.handle_update_checklist_item),
                web.delete(ROUTE_CHECKLIST_ITEM, self.handle_delete_checklist_item),
                web.post(ROUTE_TASK_ATTACHMENTS, self.handle_add_attachment),
                web.delete(ROUTE_ATTACHMENT, self.handle_delete_attachment),
                web.get(ROUTE_TASK_HABITS, self.handle_get_task_habits),
                web.post(ROUTE_TEMPLATE_FROM_TASK, self.handle_save_task_template),
                # Lists
                web.get(ROUTE_LISTS, self.handle_list_lists),
                web.post(ROUTE_LISTS, self.handle_create_list),
                web.patch(ROUTE_LIST, self.handle_update_list),
                web.delete(ROUTE_LIST, self.handle_delete_list),
                # Tags
                web.get(ROUTE_TAGS, self.handle_list_tags),
                web.post(ROUTE_TAGS, self.handle_create_tag),
                web.delete(ROUTE_TAG, self.handle_delete_tag),
                # Places (static routes before /{place_id})
                web.get(ROUTE_PLACES, self.handle_list_places),
                web.post(ROUTE_PLACES, self.handle_create_place),
                web.get(ROUTE_PLACES_CURRENT, self.handle_places_current),
                web.get(ROUTE_PLACES_KNOWN_WIFI, self.handle_places_known_wifi),
                web.patch(ROUTE_PLACE, self.handle_update_place),
                web.delete(ROUTE_PLACE, self.handle_delete_place),
                # Templates
                web.get(ROUTE_TEMPLATES, self.handle_list_templates),
                web.post(ROUTE_TEMPLATES, self.handle_create_template),
                web.delete(ROUTE_TEMPLATE, self.handle_delete_template),
                web.post(ROUTE_TEMPLATE_USE, self.handle_use_template),
                # Trash
                web.post(ROUTE_TRASH_EMPTY, self.handle_empty_trash),
                # Pomodoro
                web.get(ROUTE_POMODORO_STATUS, self.handle_pomodoro_status),
                web.post(ROUTE_POMODORO_START, self.handle_pomodoro_start),
                web.post(ROUTE_POMODORO_PAUSE, self.handle_pomodoro_pause),
                web.post(ROUTE_POMODORO_RESUME, self.handle_pomodoro_resume),
                web.post(ROUTE_POMODORO_STOP, self.handle_pomodoro_stop),
                web.post(ROUTE_POMODORO_SKIP, self.handle_pomodoro_skip),
                # Import / Export & Sync
                web.get(ROUTE_EXPORT, self.handle_export),
                web.post(ROUTE_IMPORT, self.handle_import),
                web.get(ROUTE_SYNC_PROVIDERS, self.handle_sync_providers),
                # Mint Calendar (Clockenstein) sync
                web.get(ROUTE_CALENDAR_STATUS, self.handle_calendar_status),
                web.post(ROUTE_CALENDAR_SYNC, self.handle_calendar_sync),
                # UI control
                web.post(ROUTE_UI_TOGGLE, self.handle_ui_toggle),
                web.post(ROUTE_UI_OPEN, self.handle_ui_open),
                web.post(ROUTE_UI_QUICK_ADD, self.handle_ui_quick_add),
            ]
        )
        return app

    @web.middleware
    async def _error_middleware(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Any],
    ) -> web.StreamResponse:
        try:
            return await handler(request)
        except web.HTTPException as exc:
            if exc.content_type == "application/json":
                raise
            return _json_error(exc.reason or _("Request failed."), exc.status)
        except sqlite3.IntegrityError:
            _log.warning("Integrity error handling %s %s", request.method, request.path)
            return _json_error(_("Invalid reference or constraint violation."), 400)
        except (ValueError, TypeError) as exc:
            _log.debug("Validation error handling %s %s: %s", request.method, request.path, exc)
            return _json_error(str(exc), 400)
        except Exception:
            _log.exception("Unhandled error handling %s %s", request.method, request.path)
            return _json_error(_("Internal server error."), 500)

    @web.middleware
    async def _host_check_middleware(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Any],
    ) -> web.StreamResponse:
        if not _is_allowed_host(request.headers.get("Host")):
            return _json_error(_("Forbidden host header."), 403)
        return await handler(request)

    @web.middleware
    async def _bearer_auth_middleware(
        self,
        request: web.Request,
        handler: Callable[[web.Request], Any],
    ) -> web.StreamResponse:
        auth_header = request.headers.get("Authorization")
        provided: Optional[str] = None
        if auth_header is not None:
            parts = auth_header.strip().split(" ", 1)
            if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
                return _json_error(
                    _("Unauthorized"),
                    401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            provided = parts[1].strip()
        elif request.path == ROUTE_EVENTS:
            query_token = request.query.get("token")
            if query_token:
                provided = query_token.strip()

        if not provided or not hmac.compare_digest(
            provided.encode("utf-8"), self.token.encode("utf-8")
        ):
            return _json_error(
                _("Unauthorized"),
                401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await handler(request)

    def _remove_socket_if_stale(self, path: Path) -> None:
        if not path.exists() and not path.is_symlink():
            return
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            return
        if stat.S_ISLNK(mode):
            raise RuntimeError(
                _("Refusing to remove symlink at socket path {path}").format(path=str(path))
            )
        if not stat.S_ISSOCK(mode):
            raise RuntimeError(
                _("Refusing to remove non-socket file at {path}").format(path=str(path))
            )
        # Probe existing socket so we never unlink a live daemon's socket.
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(str(path))
        except (ConnectionRefusedError, FileNotFoundError):
            path.unlink(missing_ok=True)
            return
        except OSError as exc:
            raise RuntimeError(
                _("Cannot verify existing socket at {path}: {err}").format(
                    path=str(path), err=exc
                )
            ) from exc
        else:
            raise RuntimeError(
                _("Another daemon instance is already listening at {path}").format(
                    path=str(path)
                )
            )
        finally:
            probe.close()

    async def start(self) -> None:
        """Start Unix socket and/or authenticated loopback HTTP listeners."""
        self.hub.set_loop(asyncio.get_running_loop())

        if self.unix_socket_path is not None:
            self.unix_socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(self.unix_socket_path.parent, 0o700)
            except OSError:
                pass
            self._remove_socket_if_stale(self.unix_socket_path)
            unix_app = self._build_app(require_auth=False)
            self._unix_runner = web.AppRunner(unix_app, access_log=None)
            await self._unix_runner.setup()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old_umask = os.umask(0o077)
            try:
                sock.bind(str(self.unix_socket_path))
                os.chmod(self.unix_socket_path, 0o600)
                sock.listen(128)
                sock.setblocking(False)
            except Exception:
                sock.close()
                raise
            finally:
                os.umask(old_umask)
            self._unix_site = web.SockSite(self._unix_runner, sock)
            await self._unix_site.start()

        if self.http_enabled:
            tcp_app = self._build_app(require_auth=True)
            self._tcp_runner = web.AppRunner(tcp_app, access_log=None)
            await self._tcp_runner.setup()
            self._tcp_site = web.TCPSite(self._tcp_runner, self.http_host, self.http_port)
            await self._tcp_site.start()
            self.actual_http_port = self._extract_bound_port(self._tcp_site)

    @staticmethod
    def _extract_bound_port(site: web.TCPSite) -> Optional[int]:
        server = getattr(site, "_server", None)
        if server is None:
            return None
        sockets = getattr(server, "sockets", None) or []
        for sock in sockets:
            try:
                addr = sock.getsockname()
                if isinstance(addr, tuple) and len(addr) >= 2:
                    return int(addr[1])
            except OSError:
                continue
        return None

    async def stop(self) -> None:
        """Stop all listeners and unlink the Unix domain socket."""
        if self._tcp_runner is not None:
            await self._tcp_runner.cleanup()
            self._tcp_runner = None
            self._tcp_site = None
            self.actual_http_port = None

        if self._unix_runner is not None:
            await self._unix_runner.cleanup()
            self._unix_runner = None
            self._unix_site = None

        if self.unix_socket_path is not None:
            try:
                self._remove_socket_if_stale(self.unix_socket_path)
            except (OSError, RuntimeError):
                pass

    # ------------------------------------------------------------------
    # Resolution helpers
    # ------------------------------------------------------------------

    def _resolve_list_id(self, value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        if self.db.get_list(value) is not None:
            return value
        found = self.db.find_list_by_name(value)
        return found.id if found else None

    def _resolve_place_id(self, value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        if self.db.get_place(value) is not None:
            return value
        found = self.db.find_place_by_name(value)
        return found.id if found else None

    # ------------------------------------------------------------------
    # Health, Config, SSE Events
    # ------------------------------------------------------------------

    async def handle_health(self, _request: web.Request) -> web.Response:
        active_tasks = len(self.db.list_tasks())
        return web.json_response(
            {
                "status": "ok",
                "app": APP_NAME,
                "version": VERSION,
                "author": AUTHOR,
                "tasks_active": active_tasks,
                "pomodoro": self.pomodoro.status() if self.pomodoro is not None else None,
            }
        )

    async def handle_get_config(self, _request: web.Request) -> web.Response:
        return web.json_response(self.config_getter())

    async def handle_patch_config(self, request: web.Request) -> web.Response:
        patch = await _read_json(request)
        api_patch = patch.get("api")
        if isinstance(api_patch, dict) and "unix_socket" in api_patch:
            raw_sock = api_patch.get("unix_socket")
            if not isinstance(raw_sock, str) or not raw_sock.strip():
                return _json_error(_("Invalid api.unix_socket value."), 400)
            if not is_allowed_socket_path(Path(raw_sock)):
                return _json_error(
                    _("api.unix_socket must resolve inside a private user directory."), 400
                )
        updated = self.config_updater(patch)
        self.hub.publish(EVENT_CONFIG_CHANGED, updated)
        return web.json_response(updated)

    async def handle_events(self, request: web.Request) -> web.StreamResponse:
        try:
            queue = self.hub.subscribe()
        except TooManySubscribersError:
            return _json_error(_("Too many active event stream subscribers."), 429)
        resp = web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        try:
            await resp.prepare(request)
            await resp.write(b": connected\n\n")
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=_SSE_KEEPALIVE_SEC)
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
                    continue
                payload = json.dumps(event.to_dict(), ensure_ascii=False)
                chunk = f"event: {event.event_type}\ndata: {payload}\n\n".encode("utf-8")
                await resp.write(chunk)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError, RuntimeError):
            pass
        finally:
            self.hub.unsubscribe(queue)
        return resp

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    async def handle_list_tasks(self, request: web.Request) -> web.Response:
        q = request.query
        view = q.get("view") or None
        list_id = q.get("list_id") or None
        if not list_id and q.get("list"):
            list_id = self._resolve_list_id(q.get("list")) or "__nonexistent__"
        place_id = q.get("place_id") or None
        if not place_id and q.get("place"):
            place_id = self._resolve_place_id(q.get("place")) or "__nonexistent__"
        tag = q.get("tag") or None
        query = q.get("q") or None
        trash_filter = q.get("trash_filter") or "all"
        include_trashed = _parse_bool(q.get("include_trashed"), default=False)
        priority: Optional[int] = None
        if q.get("priority") not in (None, ""):
            try:
                priority = int(q["priority"])
            except ValueError:
                return _json_error(_("Priority must be an integer between 0 and 3."), 400)
            if not 0 <= priority <= 3:
                return _json_error(_("Priority must be an integer between 0 and 3."), 400)

        tasks = self.db.list_tasks(
            view=view,
            list_id=list_id,
            tag=tag,
            place_id=place_id,
            query=query,
            priority=priority,
            trash_filter=trash_filter,
            include_trashed=include_trashed,
        )
        return web.json_response({"tasks": [t.to_dict() for t in tasks]})

    async def handle_parse_task(self, request: web.Request) -> web.Response:
        body = await _read_json(request)
        text = body.get("text")
        if not isinstance(text, str):
            return _json_error(_("Field 'text' must be a string."), 400)
        locale = str(body.get("locale") or "en")
        now_dt: Optional[datetime] = None
        if body.get("now"):
            try:
                now_dt = datetime.fromisoformat(str(body["now"]).replace("Z", "+00:00"))
            except ValueError:
                return _json_error(_("Field 'now' must be a valid ISO-8601 timestamp."), 400)
        parsed = parse_task_input(text, now=now_dt, locale=locale)
        return web.json_response(parsed.to_dict())

    async def handle_create_task(self, request: web.Request) -> web.Response:
        body = await _read_json(request)
        parsed_data: dict[str, Any] = {}
        nlp_tags: list[str] = []

        raw_text = body.get("text")
        if raw_text is not None:
            if not isinstance(raw_text, str):
                return _json_error(_("Field 'text' must be a string."), 400)
            parsed = parse_task_input(raw_text, locale=str(body.get("locale") or "en"))
            parsed_data["title"] = parsed.title
            parsed_data["due_at"] = parsed.due_at
            parsed_data["end_at"] = parsed.end_at
            parsed_data["all_day"] = parsed.all_day
            parsed_data["rrule"] = parsed.rrule
            parsed_data["recurrence_mode"] = parsed.recurrence_mode
            parsed_data["priority"] = parsed.priority
            parsed_data["nag_enabled"] = parsed.nag_enabled
            nlp_tags = list(parsed.tags)
            if parsed.list_name:
                lid = self._resolve_list_id(parsed.list_name)
                if lid:
                    parsed_data["list_id"] = lid
            if parsed.place_name:
                pid = self._resolve_place_id(parsed.place_name)
                if pid:
                    parsed_data["place_id"] = pid

        title = str(body["title"] if "title" in body and body["title"] is not None else parsed_data.get("title", "")).strip()
        if not title:
            return _json_error(_("Task title cannot be empty."), 400)

        description = str(body.get("description") or "")

        list_id = body.get("list_id")
        if list_id is None and body.get("list"):
            list_id = self._resolve_list_id(str(body["list"]))
            if list_id is None:
                return _json_error(_("List not found."), 404)
        if list_id is None:
            list_id = parsed_data.get("list_id")
        if list_id is not None and self.db.get_list(str(list_id)) is None:
            return _json_error(_("List not found."), 404)

        place_id = body.get("place_id")
        if place_id is None and body.get("place"):
            place_id = self._resolve_place_id(str(body["place"]))
            if place_id is None:
                return _json_error(_("Place not found."), 404)
        if place_id is None:
            place_id = parsed_data.get("place_id")
        if place_id is not None and self.db.get_place(str(place_id)) is None:
            return _json_error(_("Place not found."), 404)

        raw_priority = body.get("priority")
        if raw_priority is None:
            raw_priority = parsed_data.get("priority")
        priority = 0 if raw_priority is None else int(raw_priority)
        if not 0 <= priority <= 3:
            return _json_error(_("Priority must be between 0 and 3."), 400)

        rec_mode = str(body.get("recurrence_mode") or parsed_data.get("recurrence_mode") or "calendar")
        if rec_mode not in ("calendar", "completion"):
            return _json_error(_("Invalid recurrence_mode; use 'calendar' or 'completion'."), 400)

        place_trigger = str(body.get("place_trigger") or "enter")
        if place_trigger not in ("enter", "leave", "both"):
            return _json_error(_("Invalid place_trigger; use 'enter', 'leave', or 'both'."), 400)

        explicit_tags = body.get("tags")
        if explicit_tags is not None and not isinstance(explicit_tags, list):
            return _json_error(_("Field 'tags' must be a list."), 400)
        combined_tags = _dedupe_tags(nlp_tags + [str(t) for t in (explicit_tags or [])])

        checklist = body.get("checklist")
        if checklist is not None:
            if not isinstance(checklist, list):
                return _json_error(_("Field 'checklist' must be a list."), 400)
            for item in checklist:
                if not isinstance(item, (str, dict)):
                    return _json_error(_("Checklist entries must be strings or objects."), 400)
                if isinstance(item, dict) and item.get("text") is not None and not isinstance(item["text"], str):
                    return _json_error(_("Checklist item 'text' must be a string."), 400)

        attachments = body.get("attachments")
        if attachments is not None:
            if not isinstance(attachments, list):
                return _json_error(_("Field 'attachments' must be a list."), 400)
            for att in attachments:
                if not isinstance(att, dict):
                    return _json_error(_("Attachment entries must be objects."), 400)
                att_kind = str(att.get("kind") or "url")
                att_target = str(att.get("target") or "").strip()
                if att_target:
                    validate_attachment_target(att_kind, att_target)

        cfg = self.config_getter()
        default_nag_interval = int(cfg.get("nag_default_interval_min", 10))

        cal_occ = 1
        if "calendar_occurrences" in body:
            parsed_occ, err_resp = _parse_bounded_int(
                body["calendar_occurrences"], "calendar_occurrences", 1, 30
            )
            if err_resp is not None:
                return err_resp
            assert parsed_occ is not None
            cal_occ = parsed_occ

        remind_offset_min = 0
        if "remind_offset_min" in body:
            parsed_rem, err_resp = _parse_bounded_int(
                body["remind_offset_min"], "remind_offset_min", 0, MAX_REMIND_OFFSET_MIN
            )
            if err_resp is not None:
                return err_resp
            assert parsed_rem is not None
            remind_offset_min = parsed_rem

        nag_interval_min = default_nag_interval
        if "nag_interval_min" in body:
            parsed_nag, err_resp = _parse_bounded_int(
                body["nag_interval_min"], "nag_interval_min", 1, MAX_NAG_INTERVAL_MIN
            )
            if err_resp is not None:
                return err_resp
            assert parsed_nag is not None
            nag_interval_min = parsed_nag

        raw_due_at = body["due_at"] if "due_at" in body else parsed_data.get("due_at")
        raw_end_at = body["end_at"] if "end_at" in body else parsed_data.get("end_at")
        try:
            due_at = validate_iso_datetime(raw_due_at, "due_at")
            end_at = validate_iso_datetime(raw_end_at, "end_at")
        except ValueError as exc:
            return _json_error(str(exc), 400)
        range_err = _validate_date_range(due_at, end_at)
        if range_err is not None:
            return range_err

        raw_rrule = body["rrule"] if "rrule" in body else parsed_data.get("rrule")
        try:
            rrule = validate_rrule(raw_rrule)
        except InvalidRRuleError as exc:
            return _json_error(str(exc), 400)

        task = self.db.create_task(
            title=title,
            description=description,
            list_id=str(list_id) if list_id is not None else None,
            priority=priority,
            pinned=bool(body.get("pinned", False)),
            due_at=due_at,
            end_at=end_at,
            all_day=bool(body["all_day"] if "all_day" in body else parsed_data.get("all_day", False)),
            remind_offset_min=remind_offset_min,
            nag_enabled=bool(
                body["nag_enabled"] if "nag_enabled" in body else parsed_data.get("nag_enabled", False)
            ),
            nag_interval_min=nag_interval_min,
            rrule=rrule,
            recurrence_mode=rec_mode,
            calendar_occurrences=cal_occ,
            is_habit=bool(body.get("is_habit", False)),
            place_id=str(place_id) if place_id is not None else None,
            place_trigger=place_trigger,
            checklist=checklist,
            tags=combined_tags,
            attachments=attachments,
        )
        data = task.to_dict()
        self.hub.publish(EVENT_TASK_CREATED, data)
        return web.json_response(data, status=201)

    async def handle_reorder_tasks(self, request: web.Request) -> web.Response:
        body = await _read_json(request)
        task_ids = body.get("task_ids")
        if not isinstance(task_ids, list) or not all(isinstance(tid, str) for tid in task_ids):
            return _json_error(_("Field 'task_ids' must be a list of strings."), 400)
        self.db.reorder_tasks(task_ids)
        self.hub.publish(EVENT_TASK_UPDATED, {"reordered": task_ids})
        return web.json_response({"ok": True})

    async def handle_get_task(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        task = self.db.get_task(task_id)
        if task is None:
            return _json_error(_("Task not found."), 404)
        return web.json_response(task.to_dict())

    async def handle_update_task(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        existing_task = self.db.get_task(task_id)
        if existing_task is None:
            return _json_error(_("Task not found."), 404)

        body = await _read_json(request)
        allowed = {
            "list_id",
            "title",
            "description",
            "priority",
            "pinned",
            "due_at",
            "end_at",
            "all_day",
            "remind_offset_min",
            "nag_enabled",
            "nag_interval_min",
            "snoozed_until",
            "rrule",
            "recurrence_mode",
            "calendar_occurrences",
            "is_habit",
            "place_id",
            "place_trigger",
            "place_armed",
            "position",
            "tags",
        }
        updates: dict[str, Any] = {k: v for k, v in body.items() if k in allowed}

        if "list" in body and "list_id" not in updates:
            if body["list"] is None:
                updates["list_id"] = None
            else:
                lid = self._resolve_list_id(str(body["list"]))
                if lid is None:
                    return _json_error(_("List not found."), 404)
                updates["list_id"] = lid
        if updates.get("list_id") is not None and self.db.get_list(str(updates["list_id"])) is None:
            return _json_error(_("List not found."), 404)

        if "place" in body and "place_id" not in updates:
            if body["place"] is None:
                updates["place_id"] = None
            else:
                pid = self._resolve_place_id(str(body["place"]))
                if pid is None:
                    return _json_error(_("Place not found."), 404)
                updates["place_id"] = pid
        if updates.get("place_id") is not None and self.db.get_place(str(updates["place_id"])) is None:
            return _json_error(_("Place not found."), 404)

        if "title" in updates:
            if updates["title"] is None or not str(updates["title"]).strip():
                return _json_error(_("Task title cannot be empty."), 400)
        if "description" in updates and updates["description"] is None:
            updates["description"] = ""
        if "priority" in updates and updates["priority"] is not None:
            prio = int(updates["priority"])
            if not 0 <= prio <= 3:
                return _json_error(_("Priority must be between 0 and 3."), 400)
            updates["priority"] = prio
        if "recurrence_mode" in updates and updates["recurrence_mode"] not in ("calendar", "completion"):
            return _json_error(_("Invalid recurrence_mode; use 'calendar' or 'completion'."), 400)
        if "calendar_occurrences" in updates:
            parsed_occ, err_resp = _parse_bounded_int(
                updates["calendar_occurrences"], "calendar_occurrences", 1, 30
            )
            if err_resp is not None:
                return err_resp
            updates["calendar_occurrences"] = parsed_occ
        if "remind_offset_min" in updates:
            parsed_rem, err_resp = _parse_bounded_int(
                updates["remind_offset_min"], "remind_offset_min", 0, MAX_REMIND_OFFSET_MIN
            )
            if err_resp is not None:
                return err_resp
            updates["remind_offset_min"] = parsed_rem
        if "nag_interval_min" in updates:
            parsed_nag, err_resp = _parse_bounded_int(
                updates["nag_interval_min"], "nag_interval_min", 1, MAX_NAG_INTERVAL_MIN
            )
            if err_resp is not None:
                return err_resp
            updates["nag_interval_min"] = parsed_nag
        for dt_field in ("due_at", "end_at", "snoozed_until"):
            if dt_field in updates:
                try:
                    updates[dt_field] = validate_iso_datetime(updates[dt_field], dt_field)
                except ValueError as exc:
                    return _json_error(str(exc), 400)
        if "due_at" in updates or "end_at" in updates:
            eff_due = updates["due_at"] if "due_at" in updates else existing_task.due_at
            eff_end = updates["end_at"] if "end_at" in updates else existing_task.end_at
            range_err = _validate_date_range(eff_due, eff_end)
            if range_err is not None:
                return range_err
        if "rrule" in updates:
            try:
                updates["rrule"] = validate_rrule(updates["rrule"])
            except InvalidRRuleError as exc:
                return _json_error(str(exc), 400)
        if "place_trigger" in updates and updates["place_trigger"] not in ("enter", "leave", "both"):
            return _json_error(_("Invalid place_trigger; use 'enter', 'leave', or 'both'."), 400)
        if "tags" in updates and not isinstance(updates["tags"], list):
            return _json_error(_("Field 'tags' must be a list."), 400)

        updated = self.db.update_task(task_id, **updates)
        if updated is None:
            return _json_error(_("Task not found."), 404)
        data = updated.to_dict()
        self.hub.publish(EVENT_TASK_UPDATED, data)
        return web.json_response(data)

    async def handle_delete_task(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        hard = _parse_bool(request.query.get("hard"), default=False)
        if hard:
            ok = self.db.hard_delete_task(task_id)
            if not ok:
                return _json_error(_("Task not found."), 404)
            payload = {"id": task_id, "hard": True}
            self.hub.publish(EVENT_TASK_DELETED, payload)
            return web.json_response({"ok": True, **payload})

        trashed = self.db.soft_delete_task(task_id)
        if trashed is None:
            return _json_error(_("Task not found."), 404)
        data = trashed.to_dict()
        self.hub.publish(EVENT_TASK_DELETED, {"id": task_id, "hard": False, "task": data})
        return web.json_response(data)

    async def handle_complete_task(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        trash_mode = bool(self.config_getter().get("trash_completed_mode", True))
        try:
            updated = self.db.complete_task(
                task_id,
                trash_completed_mode=trash_mode,
                next_due_fn=compute_next_occurrence,
            )
        except InvalidRRuleError as exc:
            return _json_error(str(exc), 400)
        if updated is None:
            return _json_error(_("Task not found."), 404)
        data = updated.to_dict()
        self.hub.publish(EVENT_TASK_COMPLETED, data)
        return web.json_response(data)

    async def handle_uncheck_task(self, request: web.Request) -> web.Response:
        return await self.handle_restore_task(request)

    async def handle_restore_task(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        updated = self.db.restore_task(task_id)
        if updated is None:
            return _json_error(_("Task not found."), 404)
        data = updated.to_dict()
        self.hub.publish(EVENT_TASK_RESTORED, data)
        return web.json_response(data)

    async def handle_skip_task(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        existing = self.db.get_task(task_id)
        if existing is None:
            return _json_error(_("Task not found."), 404)
        if not existing.rrule:
            return _json_error(_("Only recurring tasks can be skipped."), 400)
        trash_mode = bool(self.config_getter().get("trash_completed_mode", True))
        try:
            updated = self.db.skip_task(
                task_id,
                next_due_fn=compute_next_occurrence,
                trash_completed_mode=trash_mode,
            )
        except InvalidRRuleError as exc:
            return _json_error(str(exc), 400)
        if updated is None:
            return _json_error(_("Task not found."), 404)
        data = updated.to_dict()
        self.hub.publish(EVENT_TASK_UPDATED, data)
        return web.json_response(data)

    async def handle_snooze_task(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        if self.db.get_task(task_id) is None:
            return _json_error(_("Task not found."), 404)
        body = await _read_json(request)
        now_local = datetime.now(tzlocal())
        if "minutes" in body and body["minutes"] is not None:
            minutes, err_resp = _parse_bounded_int(
                body["minutes"], "minutes", 1, MAX_SNOOZE_MINUTES
            )
            if err_resp is not None:
                return err_resp
            assert minutes is not None
            try:
                target_dt = now_local + timedelta(minutes=minutes)
            except OverflowError:
                return _json_error(_("Field 'minutes' is out of range."), 400)
        else:
            until_spec = body.get("until")
            if not isinstance(until_spec, str) or not until_spec.strip():
                return _json_error(_("Field 'until' or 'minutes' is required."), 400)
            try:
                target_dt = compute_snooze_until(until_spec, now_local)
            except (ValueError, OverflowError) as exc:
                return _json_error(str(exc), 400)
        updated = self.db.update_task(
            task_id,
            snoozed_until=target_dt.replace(microsecond=0).isoformat(),
        )
        if updated is None:
            return _json_error(_("Task not found."), 404)
        data = updated.to_dict()
        self.hub.publish(EVENT_TASK_UPDATED, data)
        return web.json_response(data)

    # ------------------------------------------------------------------
    # Checklist & Attachments & Habits
    # ------------------------------------------------------------------

    async def handle_add_checklist_item(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        body = await _read_json(request)
        text = str(body.get("text") or "").strip()
        if not text:
            return _json_error(_("Checklist item text cannot be empty."), 400)
        item = self.db.add_checklist_item(task_id, text)
        if item is None:
            return _json_error(_("Task not found."), 404)
        task = self.db.get_task(task_id)
        if task:
            self.hub.publish(EVENT_TASK_UPDATED, task.to_dict())
        return web.json_response(item.to_dict(), status=201)

    async def handle_reorder_checklist(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        if self.db.get_task(task_id) is None:
            return _json_error(_("Task not found."), 404)
        body = await _read_json(request)
        item_ids = body.get("item_ids")
        if not isinstance(item_ids, list) or not all(isinstance(i, str) for i in item_ids):
            return _json_error(_("Field 'item_ids' must be a list of strings."), 400)
        self.db.reorder_checklist(task_id, item_ids)
        task = self.db.get_task(task_id)
        if task:
            self.hub.publish(EVENT_TASK_UPDATED, task.to_dict())
        return web.json_response({"ok": True})

    async def handle_update_checklist_item(self, request: web.Request) -> web.Response:
        item_id = request.match_info["item_id"]
        body = await _read_json(request)
        fields: dict[str, Any] = {}
        if "text" in body and body["text"] is not None:
            text = str(body["text"]).strip()
            if not text:
                return _json_error(_("Checklist item text cannot be empty."), 400)
            fields["text"] = text
        if "checked" in body and body["checked"] is not None:
            fields["checked"] = bool(body["checked"])
        elif body.get("toggle"):
            existing_item = self.db.get_checklist_item(item_id)
            if existing_item is None:
                return _json_error(_("Checklist item not found."), 404)
            fields["checked"] = not existing_item.checked
        if "position" in body and body["position"] is not None:
            fields["position"] = int(body["position"])

        updated = self.db.update_checklist_item(item_id, **fields)
        if updated is None:
            return _json_error(_("Checklist item not found."), 404)
        task = self.db.get_task(updated.task_id)
        if task:
            self.hub.publish(EVENT_TASK_UPDATED, task.to_dict())
        return web.json_response(updated.to_dict())

    async def handle_delete_checklist_item(self, request: web.Request) -> web.Response:
        item_id = request.match_info["item_id"]
        existing_item = self.db.get_checklist_item(item_id)
        if existing_item is None:
            return _json_error(_("Checklist item not found."), 404)
        task_id = existing_item.task_id
        self.db.delete_checklist_item(item_id)
        task = self.db.get_task(task_id)
        if task:
            self.hub.publish(EVENT_TASK_UPDATED, task.to_dict())
        return web.json_response({"ok": True, "id": item_id})

    async def handle_add_attachment(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        body = await _read_json(request)
        kind = str(body.get("kind") or "url")
        target = str(body.get("target") or "").strip()
        label = str(body.get("label") or "")
        validated_target = validate_attachment_target(kind, target)
        att = self.db.add_attachment(task_id, kind=kind, target=validated_target, label=label)
        if att is None:
            return _json_error(_("Task not found."), 404)
        task = self.db.get_task(task_id)
        if task:
            self.hub.publish(EVENT_TASK_UPDATED, task.to_dict())
        return web.json_response(att.to_dict(), status=201)

    async def handle_delete_attachment(self, request: web.Request) -> web.Response:
        attachment_id = request.match_info["attachment_id"]
        existing_att = self.db.get_attachment(attachment_id)
        if existing_att is None:
            return _json_error(_("Attachment not found."), 404)
        task_id = existing_att.task_id
        self.db.delete_attachment(attachment_id)
        task = self.db.get_task(task_id)
        if task:
            self.hub.publish(EVENT_TASK_UPDATED, task.to_dict())
        return web.json_response({"ok": True, "id": attachment_id})

    async def handle_get_task_habits(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        if self.db.get_task(task_id) is None:
            return _json_error(_("Task not found."), 404)
        logs = self.db.list_habit_logs(task_id)
        streak_current, streak_best = calculate_streaks(logs)
        return web.json_response(
            {
                "task_id": task_id,
                "streak_current": streak_current,
                "streak_best": streak_best,
                "logs": [entry.to_dict() for entry in logs],
            }
        )

    # ------------------------------------------------------------------
    # Lists
    # ------------------------------------------------------------------

    async def handle_list_lists(self, _request: web.Request) -> web.Response:
        return web.json_response({"lists": [lst.to_dict() for lst in self.db.list_lists()]})

    async def handle_create_list(self, request: web.Request) -> web.Response:
        body = await _read_json(request)
        name = str(body.get("name") or "").strip()
        if not name:
            return _json_error(_("List name cannot be empty."), 400)
        tlist = self.db.create_list(
            name=name,
            color=str(body.get("color") or "#3584e4"),
            icon=str(body.get("icon") or "view-list-symbolic"),
            position=int(body["position"]) if body.get("position") is not None else None,
        )
        data = tlist.to_dict()
        self.hub.publish(EVENT_LIST_CHANGED, {"action": "create", "list": data})
        return web.json_response(data, status=201)

    async def handle_update_list(self, request: web.Request) -> web.Response:
        list_id = request.match_info["list_id"]
        body = await _read_json(request)
        fields: dict[str, Any] = {}
        if "name" in body and body["name"] is not None:
            name = str(body["name"]).strip()
            if not name:
                return _json_error(_("List name cannot be empty."), 400)
            fields["name"] = name
        if "color" in body and body["color"] is not None:
            fields["color"] = str(body["color"])
        if "icon" in body and body["icon"] is not None:
            fields["icon"] = str(body["icon"])
        if "position" in body and body["position"] is not None:
            fields["position"] = int(body["position"])
        updated = self.db.update_list(list_id, **fields)
        if updated is None:
            return _json_error(_("List not found."), 404)
        data = updated.to_dict()
        self.hub.publish(EVENT_LIST_CHANGED, {"action": "update", "list": data})
        return web.json_response(data)

    async def handle_delete_list(self, request: web.Request) -> web.Response:
        list_id = request.match_info["list_id"]
        existing = self.db.get_list(list_id)
        if existing is None:
            return _json_error(_("List not found."), 404)
        if existing.is_default:
            return _json_error(_("The default Inbox list cannot be deleted."), 400)
        self.db.delete_list(list_id)
        self.hub.publish(EVENT_LIST_CHANGED, {"action": "delete", "id": list_id})
        return web.json_response({"ok": True, "id": list_id})

    # ------------------------------------------------------------------
    # Tags
    # ------------------------------------------------------------------

    async def handle_list_tags(self, _request: web.Request) -> web.Response:
        return web.json_response({"tags": [t.to_dict() for t in self.db.list_tags()]})

    async def handle_create_tag(self, request: web.Request) -> web.Response:
        body = await _read_json(request)
        name = str(body.get("name") or "").strip().lstrip("#")
        if not name:
            return _json_error(_("Tag name cannot be empty."), 400)
        tag = self.db.get_or_create_tag(name, color=str(body.get("color") or "#5e5c64"))
        data = tag.to_dict()
        self.hub.publish(EVENT_TAG_CHANGED, {"action": "create", "tag": data})
        return web.json_response(data, status=201)

    async def handle_delete_tag(self, request: web.Request) -> web.Response:
        tag_id = request.match_info["tag_id"]
        if not self.db.delete_tag(tag_id):
            return _json_error(_("Tag not found."), 404)
        self.hub.publish(EVENT_TAG_CHANGED, {"action": "delete", "id": tag_id})
        return web.json_response({"ok": True, "id": tag_id})

    # ------------------------------------------------------------------
    # Places
    # ------------------------------------------------------------------

    async def handle_list_places(self, _request: web.Request) -> web.Response:
        return web.json_response({"places": [p.to_dict() for p in self.db.list_places()]})

    async def handle_places_current(self, request: web.Request) -> web.Response:
        places = self.db.list_places()
        needs_geo = _parse_bool(request.query.get("geo"), default=False) or any(
            p.latitude is not None and p.longitude is not None for p in places
        )
        wifi = (
            await asyncio.to_thread(self.wifi_monitor.get_current_wifi)
            if self.wifi_monitor is not None
            else None
        )
        geo = (
            await asyncio.to_thread(self.geo_monitor.get_current_location)
            if needs_geo and self.geo_monitor is not None
            else None
        )
        matched = []
        for place in places:
            inside = (
                self.place_engine.is_inside(place.id)
                if self.place_engine is not None
                else False
            )
            if inside or place_matches(place, wifi, geo):
                matched.append(place.to_dict())
        return web.json_response(
            {
                "wifi": {
                    "ssid": wifi.ssid if wifi else None,
                    "bssid": wifi.bssid if wifi else None,
                },
                "geo": (
                    {
                        "latitude": geo.latitude,
                        "longitude": geo.longitude,
                        "accuracy_m": geo.accuracy_m,
                    }
                    if geo is not None
                    else None
                ),
                "matched_places": matched,
            }
        )

    async def handle_places_known_wifi(self, _request: web.Request) -> web.Response:
        networks = (
            await asyncio.to_thread(self.wifi_monitor.list_known_ssids)
            if self.wifi_monitor is not None
            else []
        )
        return web.json_response({"networks": networks})

    async def handle_create_place(self, request: web.Request) -> web.Response:
        body = await _read_json(request)
        name = str(body.get("name") or "").strip()
        if not name:
            return _json_error(_("Place name cannot be empty."), 400)
        ssids = body.get("wifi_ssids") or []
        bssids = body.get("wifi_bssids") or []
        if not isinstance(ssids, list) or not isinstance(bssids, list):
            return _json_error(_("Fields 'wifi_ssids' and 'wifi_bssids' must be lists."), 400)
        lat = (
            _validate_coord(body["latitude"], "latitude", -90.0, 90.0)
            if body.get("latitude") is not None
            else None
        )
        lon = (
            _validate_coord(body["longitude"], "longitude", -180.0, 180.0)
            if body.get("longitude") is not None
            else None
        )
        place = self.db.create_place(
            name=name,
            wifi_ssids=[str(s) for s in ssids],
            wifi_bssids=[str(b) for b in bssids],
            latitude=lat,
            longitude=lon,
            radius_m=int(body.get("radius_m", 150)),
        )
        data = place.to_dict()
        self.hub.publish(EVENT_PLACE_CHANGED, {"action": "create", "place": data})
        return web.json_response(data, status=201)

    async def handle_update_place(self, request: web.Request) -> web.Response:
        place_id = request.match_info["place_id"]
        body = await _read_json(request)
        fields: dict[str, Any] = {}
        for key in ("name", "wifi_ssids", "wifi_bssids", "latitude", "longitude", "radius_m"):
            if key in body:
                if key == "name":
                    val = str(body[key] or "").strip()
                    if not val:
                        return _json_error(_("Place name cannot be empty."), 400)
                    fields[key] = val
                elif key in ("wifi_ssids", "wifi_bssids"):
                    if not isinstance(body[key], list):
                        return _json_error(
                            _("Field '{field}' must be a list.").format(field=key), 400
                        )
                    fields[key] = [str(x) for x in body[key]]
                elif key == "latitude":
                    fields[key] = (
                        _validate_coord(body[key], "latitude", -90.0, 90.0)
                        if body[key] is not None
                        else None
                    )
                elif key == "longitude":
                    fields[key] = (
                        _validate_coord(body[key], "longitude", -180.0, 180.0)
                        if body[key] is not None
                        else None
                    )
                elif key == "radius_m" and body[key] is not None:
                    fields[key] = int(body[key])
        updated = self.db.update_place(place_id, **fields)
        if updated is None:
            return _json_error(_("Place not found."), 404)
        data = updated.to_dict()
        self.hub.publish(EVENT_PLACE_CHANGED, {"action": "update", "place": data})
        return web.json_response(data)

    async def handle_delete_place(self, request: web.Request) -> web.Response:
        place_id = request.match_info["place_id"]
        if not self.db.delete_place(place_id):
            return _json_error(_("Place not found."), 404)
        self.hub.publish(EVENT_PLACE_CHANGED, {"action": "delete", "id": place_id})
        return web.json_response({"ok": True, "id": place_id})

    # ------------------------------------------------------------------
    # Templates
    # ------------------------------------------------------------------

    async def handle_list_templates(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"templates": [tpl.to_dict() for tpl in self.db.list_templates()]}
        )

    async def handle_create_template(self, request: web.Request) -> web.Response:
        body = await _read_json(request)
        name = str(body.get("name") or "").strip()
        payload = body.get("payload")
        if not name:
            return _json_error(_("Template name cannot be empty."), 400)
        if not isinstance(payload, dict):
            return _json_error(_("Field 'payload' must be an object."), 400)
        tpl = self.db.create_template(name=name, payload=payload)
        data = tpl.to_dict()
        self.hub.publish(EVENT_TEMPLATE_CHANGED, {"action": "create", "template": data})
        return web.json_response(data, status=201)

    async def handle_delete_template(self, request: web.Request) -> web.Response:
        template_id = request.match_info["template_id"]
        if not self.db.delete_template(template_id):
            return _json_error(_("Template not found."), 404)
        self.hub.publish(EVENT_TEMPLATE_CHANGED, {"action": "delete", "id": template_id})
        return web.json_response({"ok": True, "id": template_id})

    async def handle_use_template(self, request: web.Request) -> web.Response:
        template_id = request.match_info["template_id"]
        task = self.db.instantiate_template(template_id)
        if task is None:
            return _json_error(_("Template not found."), 404)
        data = task.to_dict()
        self.hub.publish(EVENT_TASK_CREATED, data)
        return web.json_response(data, status=201)

    async def handle_save_task_template(self, request: web.Request) -> web.Response:
        task_id = request.match_info["task_id"]
        body = await _read_json(request, allow_empty=True)
        name = body.get("name")
        if name is not None:
            name = str(name).strip() or None
        tpl = self.db.save_task_as_template(task_id, name=name)
        if tpl is None:
            return _json_error(_("Task not found."), 404)
        data = tpl.to_dict()
        self.hub.publish(EVENT_TEMPLATE_CHANGED, {"action": "create", "template": data})
        return web.json_response(data, status=201)

    # ------------------------------------------------------------------
    # Trash
    # ------------------------------------------------------------------

    async def handle_empty_trash(self, request: web.Request) -> web.Response:
        body = await _read_json(request, allow_empty=True)
        reason = body.get("reason")
        if reason is not None and reason not in ("completed", "deleted"):
            return _json_error(_("Invalid reason; use 'completed' or 'deleted'."), 400)
        deleted = self.db.empty_trash(reason=reason)
        payload = {"ok": True, "reason": reason, "deleted": deleted}
        self.hub.publish(EVENT_TRASH_EMPTIED, payload)
        return web.json_response(payload)

    # ------------------------------------------------------------------
    # Pomodoro
    # ------------------------------------------------------------------

    def _require_pomodoro(self) -> PomodoroEngine:
        if self.pomodoro is None:
            raise web.HTTPServiceUnavailable(
                text=json.dumps({"error": _("Pomodoro timer is not available.")}),
                content_type="application/json",
            )
        return self.pomodoro

    async def handle_pomodoro_status(self, _request: web.Request) -> web.Response:
        return web.json_response(self._require_pomodoro().status())

    async def handle_pomodoro_start(self, request: web.Request) -> web.Response:
        pomo = self._require_pomodoro()
        body = await _read_json(request, allow_empty=True)
        task_id = body.get("task_id")
        if task_id is not None:
            task_id = str(task_id)
            if self.db.get_task(task_id) is None:
                return _json_error(_("Task not found."), 404)
        return web.json_response(pomo.start(task_id=task_id))

    async def handle_pomodoro_pause(self, _request: web.Request) -> web.Response:
        return web.json_response(self._require_pomodoro().pause())

    async def handle_pomodoro_resume(self, _request: web.Request) -> web.Response:
        return web.json_response(self._require_pomodoro().resume())

    async def handle_pomodoro_stop(self, request: web.Request) -> web.Response:
        pomo = self._require_pomodoro()
        body = await _read_json(request, allow_empty=True)
        record_partial = bool(body.get("record_partial", False))
        return web.json_response(pomo.stop(record_partial=record_partial))

    async def handle_pomodoro_skip(self, _request: web.Request) -> web.Response:
        return web.json_response(self._require_pomodoro().skip_phase())

    # ------------------------------------------------------------------
    # Export / Import & Sync
    # ------------------------------------------------------------------

    async def handle_export(self, request: web.Request) -> web.Response:
        fmt = (request.query.get("format") or "json").strip().lower()
        include_trashed = _parse_bool(request.query.get("include_trashed"), default=False)
        if fmt == "json":
            return web.Response(
                text=await asyncio.to_thread(export_json, self.db),
                content_type="application/json",
            )
        if fmt in ("md", "markdown"):
            return web.Response(
                text=await asyncio.to_thread(export_markdown, self.db, include_trashed=include_trashed),
                content_type="text/markdown",
            )
        if fmt == "ics":
            return web.Response(
                text=await asyncio.to_thread(export_ics, self.db, include_trashed=include_trashed),
                content_type="text/calendar",
            )
        return _json_error(_("Unsupported export format: {fmt}").format(fmt=fmt), 400)

    async def handle_import(self, request: web.Request) -> web.Response:
        body = await _read_json(request)
        fmt = str(body.get("format") or "").strip().lower()
        content = body.get("content")
        if not isinstance(content, str):
            return _json_error(_("Field 'content' must be a string."), 400)
        if fmt == "json":
            try:
                counts = await asyncio.to_thread(import_json, self.db, content)
            except (json.JSONDecodeError, ValueError) as exc:
                _log.warning("Invalid JSON import: %s", exc)
                return _json_error(_("Invalid JSON export."), 400)
        elif fmt == "ics":
            try:
                counts = await asyncio.to_thread(import_ics, self.db, content)
            except (ValueError, TypeError) as exc:
                _log.warning("Invalid iCalendar import: %s", exc)
                return _json_error(_("Invalid iCalendar data."), 400)
        else:
            return _json_error(_("Unsupported import format: {fmt}").format(fmt=fmt), 400)

        self.hub.publish(EVENT_TASK_UPDATED, {"source": "import", "format": fmt, "counts": counts})
        return web.json_response({"ok": True, "format": fmt, "counts": counts})

    async def handle_sync_providers(self, _request: web.Request) -> web.Response:
        providers = self.sync_engine.list_providers() if self.sync_engine is not None else []
        return web.json_response({"providers": providers})

    async def handle_calendar_status(self, _request: web.Request) -> web.Response:
        if self.mint_calendar is None:
            cfg = self.config_getter()
            mcal = cfg.get("mint_calendar") if isinstance(cfg.get("mint_calendar"), dict) else {}
            return web.json_response(
                {
                    "installed": False,
                    "enabled": bool(mcal.get("enabled", False)),
                    "calendar_exists": False,
                    "synced_events": 0,
                    "keep_completed": bool(mcal.get("keep_completed", False)),
                    "default_duration_min": int(mcal.get("default_duration_min", 15)),
                    "last_synced_at": None,
                    "last_error": None,
                }
            )
        st = await asyncio.to_thread(self.mint_calendar.status)
        return web.json_response(st)

    async def handle_calendar_sync(self, _request: web.Request) -> web.Response:
        if self.mint_calendar is None:
            return _json_error(_("Mint Calendar sync is not enabled on this daemon."), 400)
        st = await asyncio.to_thread(self.mint_calendar.sync_now)
        return web.json_response(st)

    # ------------------------------------------------------------------
    # UI Control Events
    # ------------------------------------------------------------------

    async def handle_ui_toggle(self, _request: web.Request) -> web.Response:
        self.hub.publish(EVENT_UI_TOGGLE, {})
        return web.json_response({"ok": True})

    async def handle_ui_open(self, request: web.Request) -> web.Response:
        body = await _read_json(request, allow_empty=True)
        payload: dict[str, Any] = {}
        if body.get("view") is not None:
            payload["view"] = str(body["view"])
        if body.get("task_id") is not None:
            payload["task_id"] = str(body["task_id"])
        self.hub.publish(EVENT_UI_OPEN, payload)
        return web.json_response({"ok": True})

    async def handle_ui_quick_add(self, request: web.Request) -> web.Response:
        body = await _read_json(request, allow_empty=True)
        payload: dict[str, Any] = {}
        if body.get("text") is not None:
            payload["text"] = str(body["text"])
        self.hub.publish(EVENT_UI_QUICK_ADD, payload)
        return web.json_response({"ok": True})
