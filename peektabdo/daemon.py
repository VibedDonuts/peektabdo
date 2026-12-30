"""Background daemon orchestrating PeekTabDo storage, scheduler, places, API, and D-Bus."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from dateutil.tz import tzlocal

from .api.dbus_service import DBusService
from .api.http_server import ApiServer, EventHub
from .api.schema import (
    EVENT_PLACE_CHANGED,
    EVENT_PLACE_TRIGGERED,
    EVENT_TASK_COMPLETED,
    EVENT_TASK_CREATED,
    EVENT_TASK_DELETED,
    EVENT_TASK_RESTORED,
    EVENT_TASK_UPDATED,
    EVENT_TRASH_EMPTIED,
    EVENT_UI_OPEN,
)
from .app_meta import APP_NAME, AUTHOR, VERSION
from .config import ensure_api_token, load_config, update_config
from .db import Database
from .i18n import _
from .mint_calendar import MintCalendarSync
from .models import AppEvent, Place, Task
from .notifications import (
    ACTION_COMPLETE,
    ACTION_OPEN,
    ACTION_SNOOZE_15M,
    ACTION_SNOOZE_1H,
    ACTION_SNOOZE_TOMORROW,
    NotificationManager,
)
from .places import GeoMonitor, PlaceEngine, WifiMonitor
from .pomodoro import PomodoroEngine
from .recurrence import compute_next_occurrence
from .scheduler import Scheduler, compute_snooze_until
from .sync import SyncEngine

_log = logging.getLogger(__name__)


class PeekTabDoDaemon:
    """Main asynchronous service hosting APIs, reminders, Pomodoro, and places."""

    def __init__(
        self,
        db_path: Optional[str | Path] = None,
        config_path: Optional[str | Path] = None,
        token_path: Optional[str | Path] = None,
        enable_dbus: bool = True,
        enable_notifications: bool = True,
        enable_places: bool = True,
        enable_mint_calendar: Optional[bool] = None,
        mint_calendar_data_dir: Optional[str | Path] = None,
        http_enabled: Optional[bool] = None,
        http_host: Optional[str] = None,
        http_port: Optional[int] = None,
        unix_socket: Optional[str | Path] = None,
        scheduler_interval_sec: float = 5.0,
        pomodoro_interval_sec: float = 1.0,
    ) -> None:
        self.config_path = Path(config_path).expanduser() if config_path else None
        self.token_path = Path(token_path).expanduser() if token_path else None
        self.config: dict[str, Any] = load_config(self.config_path)
        self.token: str = ensure_api_token(self.token_path)
        self.db = Database(Path(db_path).expanduser() if db_path else None)
        self.hub = EventHub()

        api_cfg = self.config.get("api", {})
        self.enable_dbus = bool(enable_dbus) and bool(api_cfg.get("dbus_enabled", True))
        self.enable_notifications = bool(enable_notifications)
        self.enable_places = bool(enable_places)
        self._scheduler_interval_sec = float(scheduler_interval_sec)
        self._pomodoro_interval_sec = float(pomodoro_interval_sec)

        loc_cfg = self.config.get("location", {})
        self.wifi_monitor = WifiMonitor(
            enabled=bool(loc_cfg.get("wifi_enabled", True)) if self.enable_places else False
        )
        self.geo_monitor = GeoMonitor(
            geoclue_enabled=bool(loc_cfg.get("geoclue_enabled", True)) if self.enable_places else False,
            ip_fallback_enabled=bool(loc_cfg.get("ip_fallback_enabled", False)) if self.enable_places else False,
        )
        self.place_engine = PlaceEngine(
            db=self.db,
            wifi_monitor=self.wifi_monitor,
            geo_monitor=self.geo_monitor,
            debounce_sec=float(loc_cfg.get("debounce_sec", 5)),
            on_trigger=self._on_place_triggered,
        )

        self.notifier: Optional[NotificationManager] = (
            NotificationManager(on_action=self._handle_notification_action)
            if self.enable_notifications
            else None
        )
        self.scheduler = Scheduler(
            db=self.db,
            config_getter=self.get_config,
            notifier=self.notifier,
            on_event=self.hub.publish,
        )
        self.pomodoro = PomodoroEngine(
            db=self.db,
            config_getter=self.get_config,
            on_event=self.hub.publish,
            notifier=self.notifier,
        )
        self.sync_engine = SyncEngine(
            db=self.db,
            state_path=self.db.path.parent / "sync_state.json",
        )
        if enable_mint_calendar is None:
            eff_mint_cal = db_path is None or mint_calendar_data_dir is not None
        else:
            eff_mint_cal = bool(enable_mint_calendar)
        self.mint_calendar: Optional[MintCalendarSync] = (
            MintCalendarSync(
                db=self.db,
                config_getter=self.get_config,
                data_dir=mint_calendar_data_dir,
            )
            if eff_mint_cal
            else None
        )

        api_cfg = self.config.get("api", {})
        eff_http_enabled = bool(api_cfg.get("http_enabled", True)) if http_enabled is None else bool(http_enabled)
        eff_http_host = str(api_cfg.get("host", "127.0.0.1")) if http_host is None else str(http_host)
        eff_http_port = int(api_cfg.get("port", 18742)) if http_port is None else int(http_port)
        eff_socket = api_cfg.get("unix_socket") if unix_socket is None else str(unix_socket)

        self.api_server = ApiServer(
            db=self.db,
            event_hub=self.hub,
            token=self.token,
            config_getter=self.get_config,
            config_updater=self.update_daemon_config,
            pomodoro=self.pomodoro,
            wifi_monitor=self.wifi_monitor,
            geo_monitor=self.geo_monitor,
            place_engine=self.place_engine,
            sync_engine=self.sync_engine,
            mint_calendar=self.mint_calendar,
            unix_socket_path=eff_socket,
            http_enabled=eff_http_enabled,
            http_host=eff_http_host,
            http_port=eff_http_port,
        )

        self.dbus_service: Optional[DBusService] = (
            DBusService(
                db=self.db,
                config_getter=self.get_config,
                publish_event=self.hub.publish,
                pomodoro=self.pomodoro,
            )
            if self.enable_dbus
            else None
        )
        if self.dbus_service is not None:
            self.hub.add_listener(self.dbus_service.emit_event)
        if self.mint_calendar is not None:
            self.hub.add_listener(self._on_hub_event)

        self._stop_event: Optional[asyncio.Event] = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._glib_loop: Any = None
        self._glib_thread: Optional[threading.Thread] = None
        self._api_restart_required = False
        self._started = False

    @property
    def api_restart_required(self) -> bool:
        """Return True if API listener settings changed and require daemon restart."""
        return self._api_restart_required

    def _start_glib_loop(self) -> None:
        if not (self.enable_dbus or self.enable_notifications):
            return
        try:
            from gi.repository import GLib  # type: ignore[import-untyped]
        except Exception:
            return
        if self._glib_thread is not None and self._glib_thread.is_alive():
            return
        ready = threading.Event()
        self._glib_loop = GLib.MainLoop()

        def _run() -> None:
            loop = self._glib_loop
            if loop is None:
                ready.set()
                return
            GLib.idle_add(lambda: (ready.set(), False)[1])
            loop.run()

        self._glib_thread = threading.Thread(
            target=_run, name="peektabdo-glib", daemon=True
        )
        self._glib_thread.start()
        ready.wait(timeout=2.0)

    def _stop_glib_loop(self) -> None:
        loop = self._glib_loop
        if loop is not None:
            try:
                if loop.is_running():
                    loop.quit()
            except Exception:
                pass
        thread = self._glib_thread
        if thread is not None:
            thread.join(timeout=2.0)
        self._glib_loop = None
        self._glib_thread = None

    @property
    def actual_http_port(self) -> Optional[int]:
        """Return the bound TCP port (useful when started with http_port=0)."""
        return self.api_server.actual_http_port

    @property
    def unix_socket_path(self) -> Optional[Path]:
        """Return the configured Unix domain socket path."""
        return self.api_server.unix_socket_path

    def get_config(self) -> dict[str, Any]:
        """Return the active configuration dictionary."""
        return self.config

    def _on_hub_event(self, event: AppEvent) -> None:
        if self.mint_calendar is None:
            return
        event_type = event.event_type
        payload = event.data
        if event_type == EVENT_TASK_UPDATED:
            if isinstance(payload, dict) and set(payload.keys()) == {"reordered"}:
                return
            self.mint_calendar.schedule_sync()
            return
        if event_type in (
            EVENT_TASK_CREATED,
            EVENT_TASK_COMPLETED,
            EVENT_TASK_DELETED,
            EVENT_TASK_RESTORED,
            EVENT_PLACE_CHANGED,
            EVENT_TRASH_EMPTIED,
        ):
            self.mint_calendar.schedule_sync()

    def update_daemon_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Persist a config patch and propagate runtime settings."""
        prev_api = dict(self.config.get("api", {}))
        prev_mcal = dict(self.config.get("mint_calendar", {}))
        prev_trash_mode = bool(self.config.get("trash_completed_mode", True))
        updated = update_config(patch, self.config_path)
        self.config = updated
        new_api = updated.get("api", {})
        if any(
            prev_api.get(k) != new_api.get(k)
            for k in ("http_enabled", "host", "port", "unix_socket")
        ):
            self._api_restart_required = True
            _log.warning(
                "API listener settings changed; restart the daemon to apply them."
            )
        loc_cfg = updated.get("location", {})
        self.place_engine.debounce_sec = float(loc_cfg.get("debounce_sec", 5))
        if self.enable_places:
            self.wifi_monitor.enabled = bool(loc_cfg.get("wifi_enabled", True))
            self.geo_monitor.geoclue_enabled = bool(loc_cfg.get("geoclue_enabled", True))
            self.geo_monitor.ip_fallback_enabled = bool(loc_cfg.get("ip_fallback_enabled", False))
        if self.mint_calendar is not None and (
            prev_mcal != updated.get("mint_calendar", {})
            or prev_trash_mode != bool(updated.get("trash_completed_mode", True))
        ):
            self.mint_calendar.schedule_sync()
        return updated

    def _on_place_triggered(self, place: Place, transition: str, tasks: list[Task]) -> None:
        self.hub.publish(
            EVENT_PLACE_TRIGGERED,
            {
                "place": place.to_dict(),
                "transition": transition,
                "tasks": [t.to_dict() for t in tasks],
            },
        )
        if self.notifier is not None:
            reason = f"place_{transition}"
            snooze_presets = self.config.get("notifications", {}).get("snooze_presets")
            for task in tasks:
                self.notifier.notify_task(
                    task,
                    urgent=bool(task.nag_enabled),
                    reason=reason,
                    snooze_presets=snooze_presets,
                )

    def _handle_notification_action(self, task_id: str, action_key: str) -> None:
        if self.notifier is not None:
            self.notifier.close_task_notification(task_id)

        notif_cfg = self.config.get("notifications") if isinstance(self.config.get("notifications"), dict) else {}
        confirm = bool(notif_cfg.get("confirm_actions", True))

        if action_key == ACTION_COMPLETE:
            trash_mode = bool(self.config.get("trash_completed_mode", True))
            updated = self.db.complete_task(
                task_id,
                trash_completed_mode=trash_mode,
                next_due_fn=compute_next_occurrence,
            )
            if updated is not None:
                self.hub.publish(EVENT_TASK_COMPLETED, updated.to_dict())
                if confirm and self.notifier is not None:
                    if updated.rrule and updated.status == "active":
                        body = _("Next occurrence scheduled")
                    elif updated.status == "trashed":
                        body = _("Moved to Trash")
                    else:
                        body = _("Marked as completed")
                    self.notifier.notify_feedback(
                        _("Completed: {title}").format(title=updated.title),
                        body,
                    )
            return

        if action_key.startswith("snooze_"):
            now_local = datetime.now(tzlocal())
            try:
                target = compute_snooze_until(action_key, now_local)
            except ValueError:
                return
            updated = self.db.update_task(
                task_id,
                snoozed_until=target.replace(microsecond=0).isoformat(),
            )
            if updated is not None:
                self.hub.publish(EVENT_TASK_UPDATED, updated.to_dict())
                if confirm and self.notifier is not None:
                    when_str = (
                        target.strftime("%H:%M")
                        if target.date() == now_local.date()
                        else target.strftime("%b %d %H:%M")
                    )
                    self.notifier.notify_feedback(
                        _("Snoozed: {title}").format(title=updated.title),
                        _("Reminder snoozed until {when}").format(when=when_str),
                    )
            return

        if action_key == ACTION_OPEN:
            self.hub.publish(EVENT_UI_OPEN, {"task_id": task_id})

    async def _pomodoro_loop(self, stop_event: asyncio.Event) -> None:
        wait_sec = max(0.2, self._pomodoro_interval_sec)
        while not stop_event.is_set():
            try:
                self.pomodoro.tick()
            except Exception:
                _log.exception("Pomodoro tick failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                continue

    async def _places_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.to_thread(self.place_engine.evaluate)
            except Exception:
                _log.exception("Places evaluation failed")
            interval = max(5.0, float(self.config.get("location", {}).get("poll_interval_sec", 60)))
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def start(self) -> None:
        """Start API listeners, D-Bus service, and background loops."""
        if self._started:
            return
        self._stop_event = asyncio.Event()
        self.hub.set_loop(asyncio.get_running_loop())
        await self.api_server.start()
        self._start_glib_loop()
        if self.dbus_service is not None:
            self.dbus_service.start()
        if self.mint_calendar is not None:
            try:
                await asyncio.to_thread(self.mint_calendar.sync_now)
            except Exception as exc:
                _log.warning("Initial Mint Calendar sync failed: %s", exc)

        self._tasks = [
            asyncio.create_task(
                self.scheduler.run(self._stop_event, interval_sec=self._scheduler_interval_sec),
                name="peektabdo-scheduler",
            ),
            asyncio.create_task(
                self._pomodoro_loop(self._stop_event),
                name="peektabdo-pomodoro",
            ),
        ]
        if self.enable_places:
            self._tasks.append(
                asyncio.create_task(
                    self._places_loop(self._stop_event),
                    name="peektabdo-places",
                )
            )
        self._started = True

    async def stop(self) -> None:
        """Gracefully stop background tasks, servers, D-Bus, notifications, and DB."""
        if self._stop_event is not None:
            self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()

        await self.api_server.stop()
        if self.dbus_service is not None:
            self.hub.remove_listener(self.dbus_service.emit_event)
            self.dbus_service.stop()
        if self.mint_calendar is not None:
            self.hub.remove_listener(self._on_hub_event)
            self.mint_calendar.shutdown()
        if self.notifier is not None:
            self.notifier.shutdown()
        self._stop_glib_loop()
        if self._started:
            self.db.close()
        self._started = False

    async def run_forever(self) -> None:
        """Start the daemon and block until SIGINT or SIGTERM is received."""
        await self.start()
        assert self._stop_event is not None
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._stop_event.set)
            except NotImplementedError:
                pass
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point for the peektabdo-daemon executable."""
    parser = argparse.ArgumentParser(
        prog="peektabdo-daemon",
        description=_("{app} background daemon (by {author})").format(
            app=APP_NAME, author=AUTHOR
        ),
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    parser.add_argument("--db", default=None, help=_("Path to SQLite database file."))
    parser.add_argument("--config", default=None, help=_("Path to JSON config file."))
    parser.add_argument("--token", default=None, help=_("Path to API Bearer token file."))
    parser.add_argument("--socket", default=None, help=_("Path to Unix domain socket."))
    parser.add_argument("--host", default=None, help=_("Loopback host for HTTP API."))
    parser.add_argument("--port", type=int, default=None, help=_("Port for HTTP API."))
    parser.add_argument("--no-http", action="store_true", help=_("Disable loopback HTTP listener."))
    parser.add_argument("--no-dbus", action="store_true", help=_("Disable D-Bus service."))
    parser.add_argument(
        "--no-notifications", action="store_true", help=_("Disable desktop notifications.")
    )
    parser.add_argument(
        "--no-places", action="store_true", help=_("Disable Wi-Fi/geofence monitoring.")
    )
    args = parser.parse_args(argv)

    daemon = PeekTabDoDaemon(
        db_path=args.db,
        config_path=args.config,
        token_path=args.token,
        enable_dbus=not args.no_dbus,
        enable_notifications=not args.no_notifications,
        enable_places=not args.no_places,
        http_enabled=False if args.no_http else None,
        http_host=args.host,
        http_port=args.port,
        unix_socket=args.socket,
    )
    try:
        asyncio.run(daemon.run_forever())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
