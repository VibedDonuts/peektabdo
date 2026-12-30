"""One-way automatic sync of dated PeekTabDo tasks into Mint Calendar (Clockenstein).

Author: AtomicDonuts
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from dateutil.tz import tzlocal

from .db import Database
from .models import Task, utc_now_iso
from .recurrence import expand_occurrences

_log = logging.getLogger(__name__)

CLOCKENSTEIN_BUS_NAME = "org.x.clockenstein.Calendar.Service"
CLOCKENSTEIN_BUS_PATH = "/org/x/clockenstein/Calendar/Service"
CLOCKENSTEIN_BUS_INTERFACE = "org.x.clockenstein.Calendar.Service"
CLOCKENSTEIN_DEFAULT_COLOR = "#2aa198"

CALENDAR_PROVIDER = "local"
CALENDAR_ACCOUNT_ID = "local"
CALENDAR_ID = "peektabdo"


def resolve_clockenstein_data_dir(data_dir: Optional[str | Path] = None) -> Path:
    """Return the Clockenstein data directory."""
    if data_dir is not None:
        return Path(data_dir).expanduser()
    env_dir = os.environ.get("CLOCKENSTEIN_DATA_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir.strip()).expanduser()
    return Path.home() / ".local" / "share" / "clockenstein"


def is_clockenstein_installed(data_dir: Optional[str | Path] = None) -> bool:
    """Return True when Clockenstein Calendar appears to be available."""
    if data_dir is not None:
        target = Path(data_dir).expanduser()
        return (target / "calendars.db").exists() or target.exists()
    resolved = resolve_clockenstein_data_dir()
    return (
        (resolved / "calendars.db").exists()
        or shutil.which("clockenstein-calendar") is not None
        or Path("/usr/share/clockenstein").exists()
    )


def notify_clockenstein_changed() -> bool:
    """Ask Clockenstein's session D-Bus service to emit Changed."""
    try:
        import gi  # type: ignore[import-untyped]

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib  # type: ignore[import-untyped]

        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        connection.call_sync(
            CLOCKENSTEIN_BUS_NAME,
            CLOCKENSTEIN_BUS_PATH,
            CLOCKENSTEIN_BUS_INTERFACE,
            "NotifyChanged",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )
        return True
    except Exception as exc:
        _log.debug("Could not notify Clockenstein over D-Bus: %s", exc)
        return False


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS accounts (
        provider TEXT NOT NULL, id TEXT NOT NULL, name TEXT NOT NULL,
        details TEXT NOT NULL, PRIMARY KEY (provider, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS calendars (
        provider TEXT NOT NULL, account_id TEXT NOT NULL, id TEXT NOT NULL,
        name TEXT NOT NULL, color TEXT NOT NULL, visible INTEGER NOT NULL,
        reminders INTEGER NOT NULL, writable INTEGER NOT NULL,
        is_primary INTEGER NOT NULL, sync_range TEXT NOT NULL,
        last_sync INTEGER, sync_error TEXT NOT NULL, revision TEXT NOT NULL,
        PRIMARY KEY (provider, account_id, id),
        FOREIGN KEY (provider, account_id) REFERENCES accounts(provider, id)
            ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        provider TEXT NOT NULL, account_id TEXT NOT NULL, calendar_id TEXT NOT NULL,
        event_key TEXT NOT NULL, uid TEXT NOT NULL, summary TEXT NOT NULL,
        location TEXT NOT NULL, description TEXT NOT NULL,
        all_day INTEGER NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
        editable INTEGER NOT NULL, event_type TEXT NOT NULL, remote_url TEXT,
        modified INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (provider, account_id, calendar_id, event_key),
        FOREIGN KEY (provider, account_id, calendar_id)
            REFERENCES calendars(provider, account_id, id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS events_uid ON events(provider, account_id, uid)",
)


def _ensure_clockenstein_schema(conn: sqlite3.Connection) -> None:
    """Ensure Clockenstein's SQLite schema v1 and default local account exist without implicit COMMIT."""
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 1:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(events)").fetchall()}
        if "modified" not in columns:
            conn.execute("ALTER TABLE events ADD COLUMN modified INTEGER NOT NULL DEFAULT 0")
        conn.execute("PRAGMA user_version = 1")
    conn.execute(
        "INSERT OR IGNORE INTO accounts(provider, id, name, details) VALUES (?, ?, ?, ?)",
        (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, "local", "{}"),
    )
    has_local = conn.execute(
        "SELECT 1 FROM calendars WHERE provider = ? LIMIT 1",
        (CALENDAR_PROVIDER,),
    ).fetchone()
    if not has_local:
        conn.execute(
            """
            INSERT INTO calendars (
                provider, account_id, id, name, color, visible, reminders,
                writable, is_primary, sync_range, last_sync, sync_error, revision
            ) VALUES (?, ?, ?, ?, ?, 1, 1, 1, 0, 'normal', NULL, '', ?)
            """,
            (
                CALENDAR_PROVIDER,
                CALENDAR_ACCOUNT_ID,
                "personal",
                "Personal",
                CLOCKENSTEIN_DEFAULT_COLOR,
                uuid.uuid4().hex,
            ),
        )


def _format_description(task: Task) -> str:
    """Build plain event description with bulleted checklist items (no tickboxes)."""
    parts: list[str] = []
    desc = (task.description or "").strip()
    if desc:
        parts.append(desc)
    if task.checklist:
        items = sorted(task.checklist, key=lambda item: (item.position, item.id))
        bullets = [f"• {item.text.strip()}" for item in items if (item.text or "").strip()]
        if bullets:
            parts.append("\n".join(bullets))
    return "\n\n".join(parts)


class MintCalendarSync:
    """Mirrors dated PeekTabDo tasks into a read-only local Clockenstein calendar."""

    def __init__(
        self,
        db: Database,
        config_getter: Callable[[], dict[str, Any]],
        *,
        data_dir: Optional[str | Path] = None,
        notify_fn: Optional[Callable[[], Any]] = None,
        debounce_sec: float = 0.3,
    ) -> None:
        self._db = db
        self._config_getter = config_getter
        self._explicit_data_dir = Path(data_dir).expanduser() if data_dir is not None else None
        self._data_dir = resolve_clockenstein_data_dir(self._explicit_data_dir)
        self._db_path = self._data_dir / "calendars.db"
        self._notify_fn = notify_fn if notify_fn is not None else notify_clockenstein_changed
        self._debounce_sec = max(0.05, float(debounce_sec))

        self._lock = threading.RLock()
        self._timer: Optional[threading.Timer] = None
        self._last_synced_at: Optional[str] = None
        self._last_error: Optional[str] = None
        self._stopped = False

    def _get_settings(self) -> dict[str, Any]:
        cfg = self._config_getter()
        raw = cfg.get("mint_calendar") if isinstance(cfg, dict) else None
        section = raw if isinstance(raw, dict) else {}
        try:
            duration = max(5, min(240, int(section.get("default_duration_min", 15))))
        except (TypeError, ValueError):
            duration = 15
        name = str(section.get("calendar_name") or "PeekTabDo").strip() or "PeekTabDo"
        color = str(section.get("calendar_color") or "#3584e4").strip() or "#3584e4"
        return {
            "enabled": bool(section.get("enabled", True)),
            "keep_completed": bool(section.get("keep_completed", False)),
            "default_duration_min": duration,
            "calendar_name": name,
            "calendar_color": color,
        }

    def _is_available(self) -> bool:
        if self._explicit_data_dir is not None:
            return True
        return is_clockenstein_installed(None)

    def _connect(self) -> sqlite3.Connection:
        self._data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self._data_dir, 0o700)
        except OSError:
            pass
        existed = self._db_path.exists()
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        if not existed:
            try:
                os.chmod(self._db_path, 0o600)
            except OSError:
                pass
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _call_notify(self) -> None:
        try:
            self._notify_fn()
        except Exception as exc:
            _log.debug("Mint Calendar notify callback failed: %s", exc)

    def schedule_sync(self) -> None:
        """Schedule a debounced background sync."""
        with self._lock:
            if self._stopped:
                return
            if self._timer is not None:
                self._timer.cancel()
            timer = threading.Timer(self._debounce_sec, self._run_scheduled_sync)
            timer.daemon = True
            self._timer = timer
            timer.start()

    def _run_scheduled_sync(self) -> None:
        with self._lock:
            self._timer = None
            if self._stopped:
                return
            self.sync_now()

    def shutdown(self) -> None:
        """Cancel pending timer and wait for any in-flight sync to complete."""
        with self._lock:
            self._stopped = True
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
        # Acquire lock briefly to wait for any running _run_scheduled_sync()
        with self._lock:
            pass

    def _build_desired_events(self, settings: dict[str, Any]) -> dict[str, tuple[Any, ...]]:
        """Return mapping event_key -> comparable row tuple for all mirrored events."""
        keep_completed = bool(settings["keep_completed"])
        default_duration_min = int(settings["default_duration_min"])
        local_tz = tzlocal()

        tasks = self._db.list_tasks(include_trashed=True)
        place_names = {p.id: p.name for p in self._db.list_places()}
        desired: dict[str, tuple[Any, ...]] = {}

        for task in tasks:
            if not task.due_at:
                continue
            if task.status == "active":
                include = True
            elif keep_completed and (
                task.status == "completed"
                or (task.status == "trashed" and task.trashed_reason == "completed")
            ):
                include = True
            else:
                include = False
            if not include:
                continue

            occurrences = expand_occurrences(
                task,
                count=max(1, min(30, int(task.calendar_occurrences or 1))),
                tz=local_tz,
            )
            if not occurrences:
                continue

            summary = task.title
            location = place_names.get(task.place_id, "") if task.place_id else ""
            description = _format_description(task)
            all_day_int = 1 if task.all_day else 0

            for idx, (start_dt, end_dt) in enumerate(occurrences):
                event_key = f"peektabdo-{task.id}" if idx == 0 else f"peektabdo-{task.id}#{idx}"
                uid = event_key

                if task.all_day:
                    start_local = start_dt.astimezone(local_tz)
                    start_str = start_local.date().isoformat()
                    if end_dt is not None:
                        end_candidate = end_dt.astimezone(local_tz).date()
                        end_date = end_candidate if end_candidate >= start_local.date() else start_local.date()
                    else:
                        end_date = start_local.date()
                    end_str = end_date.isoformat()
                else:
                    start_local = start_dt.astimezone(local_tz).replace(microsecond=0)
                    if end_dt is not None and end_dt > start_dt:
                        end_local = end_dt.astimezone(local_tz).replace(microsecond=0)
                    else:
                        end_local = start_local + timedelta(minutes=default_duration_min)
                        if end_local.date() > start_local.date():
                            clamped = start_local.replace(hour=23, minute=59, second=0, microsecond=0)
                            end_local = clamped if clamped >= start_local else start_local
                    start_str = start_local.isoformat()
                    end_str = end_local.isoformat()

                desired[event_key] = (
                    uid,
                    summary,
                    location,
                    description,
                    all_day_int,
                    start_str,
                    end_str,
                    0,  # editable
                    "default",  # event_type
                )

        return desired

    def sync_now(self) -> dict[str, Any]:
        """Synchronize dated PeekTabDo tasks into Clockenstein immediately."""
        notify_needed = False
        st: dict[str, Any]
        with self._lock:
            settings = self._get_settings()
            if not self._is_available():
                st = self._build_status_unlocked(settings, installed=False)
                st["changed"] = False
                return st

            if not settings["enabled"]:
                removed = self._remove_calendar_unlocked()
                self._last_error = None
                st = self._build_status_unlocked(settings, installed=True)
                st["changed"] = removed
                notify_needed = removed
            else:
                changed = False
                conn: Optional[sqlite3.Connection] = None
                try:
                    desired = self._build_desired_events(settings)
                    conn = self._connect()
                    conn.execute("BEGIN IMMEDIATE")
                    _ensure_clockenstein_schema(conn)

                    cal_row = conn.execute(
                        """
                        SELECT id FROM calendars
                        WHERE provider = ? AND account_id = ? AND id = ?
                        """,
                        (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
                    ).fetchone()
                    cal_existed = cal_row is not None
                    if not cal_existed:
                        conn.execute(
                            """
                            INSERT INTO calendars (
                                provider, account_id, id, name, color, visible, reminders,
                                writable, is_primary, sync_range, last_sync, sync_error, revision
                            ) VALUES (?, ?, ?, ?, ?, 1, 0, 0, 0, 'normal', NULL, '', ?)
                            """,
                            (
                                CALENDAR_PROVIDER,
                                CALENDAR_ACCOUNT_ID,
                                CALENDAR_ID,
                                settings["calendar_name"],
                                settings["calendar_color"],
                                uuid.uuid4().hex,
                            ),
                        )
                        changed = True

                    existing_rows = conn.execute(
                        """
                        SELECT event_key, uid, summary, location, description,
                               all_day, start, end, editable, event_type
                        FROM events
                        WHERE provider = ? AND account_id = ? AND calendar_id = ?
                        """,
                        (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
                    ).fetchall()
                    existing: dict[str, tuple[Any, ...]] = {
                        row["event_key"]: (
                            row["uid"],
                            row["summary"],
                            row["location"],
                            row["description"],
                            int(row["all_day"]),
                            row["start"],
                            row["end"],
                            int(row["editable"]),
                            row["event_type"],
                        )
                        for row in existing_rows
                    }

                    if cal_existed and desired == existing:
                        conn.commit()
                        self._last_error = None
                        st = self._build_status_unlocked(settings, installed=True, conn=conn)
                        st["changed"] = False
                        return st

                    stale_keys = [k for k in existing if k not in desired]
                    for key in stale_keys:
                        conn.execute(
                            """
                            DELETE FROM events
                            WHERE provider = ? AND account_id = ? AND calendar_id = ? AND event_key = ?
                            """,
                            (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID, key),
                        )
                        changed = True

                    now_epoch = int(datetime.now(timezone.utc).timestamp())
                    for key, tup in desired.items():
                        if existing.get(key) == tup:
                            continue
                        uid, summary, location, description, all_day_int, start_str, end_str, editable, event_type = tup
                        conn.execute(
                            """
                            INSERT INTO events (
                                provider, account_id, calendar_id, event_key, uid,
                                summary, location, description, all_day, start, end,
                                editable, event_type, remote_url, modified
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                            ON CONFLICT (provider, account_id, calendar_id, event_key) DO UPDATE SET
                                uid=excluded.uid, summary=excluded.summary, location=excluded.location,
                                description=excluded.description, all_day=excluded.all_day,
                                start=excluded.start, end=excluded.end, editable=excluded.editable,
                                event_type=excluded.event_type, modified=excluded.modified
                            """,
                            (
                                CALENDAR_PROVIDER,
                                CALENDAR_ACCOUNT_ID,
                                CALENDAR_ID,
                                key,
                                uid,
                                summary,
                                location,
                                description,
                                all_day_int,
                                start_str,
                                end_str,
                                editable,
                                event_type,
                                now_epoch,
                            ),
                        )
                        changed = True

                    if changed:
                        conn.execute(
                            """
                            UPDATE calendars SET revision = ?
                            WHERE provider = ? AND account_id = ? AND id = ?
                            """,
                            (uuid.uuid4().hex, CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
                        )
                    conn.commit()

                    self._last_error = None
                    if changed:
                        self._last_synced_at = utc_now_iso()
                    st = self._build_status_unlocked(settings, installed=True, conn=conn)
                    st["changed"] = changed
                    notify_needed = changed
                except Exception as exc:
                    if conn is not None:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                    self._last_error = str(exc)
                    _log.warning("Mint Calendar sync failed: %s", exc)
                    st = self._build_status_unlocked(settings, installed=True)
                    st["changed"] = False
                    return st
                finally:
                    if conn is not None:
                        conn.close()

        if notify_needed:
            self._call_notify()
        return st

    def _remove_calendar_unlocked(self) -> bool:
        if not self._db_path.exists():
            return False
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = self._connect()
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute(
                """
                SELECT 1 FROM calendars
                WHERE provider = ? AND account_id = ? AND id = ?
                """,
                (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
            ).fetchone()
            if not exists:
                conn.commit()
                return False

            local_count = conn.execute(
                "SELECT COUNT(*) FROM calendars WHERE provider = ?",
                (CALENDAR_PROVIDER,),
            ).fetchone()[0]
            if local_count > 1:
                conn.execute(
                    """
                    DELETE FROM calendars
                    WHERE provider = ? AND account_id = ? AND id = ?
                    """,
                    (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM events
                    WHERE provider = ? AND account_id = ? AND calendar_id = ?
                    """,
                    (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
                )
                conn.execute(
                    """
                    UPDATE calendars SET revision = ?
                    WHERE provider = ? AND account_id = ? AND id = ?
                    """,
                    (uuid.uuid4().hex, CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
                )
            conn.commit()
            self._last_error = None
            return True
        except Exception as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            self._last_error = str(exc)
            _log.warning("Failed to remove PeekTabDo calendar from Clockenstein: %s", exc)
            return False
        finally:
            if conn is not None:
                conn.close()

    def remove_calendar(self) -> bool:
        """Remove the dedicated PeekTabDo calendar (or clear its events if sole local calendar)."""
        with self._lock:
            removed = self._remove_calendar_unlocked()
        if removed:
            self._call_notify()
        return removed

    def _build_status_unlocked(
        self,
        settings: dict[str, Any],
        *,
        installed: bool,
        conn: Optional[sqlite3.Connection] = None,
    ) -> dict[str, Any]:
        cal_exists = False
        synced_events = 0
        own_conn = False
        active_conn = conn
        try:
            if active_conn is None and self._db_path.exists():
                ro_uri = self._db_path.resolve().as_uri() + "?mode=ro"
                active_conn = sqlite3.connect(ro_uri, uri=True, timeout=2.0)
                own_conn = True
            if active_conn is not None:
                tbl = active_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'calendars'"
                ).fetchone()
                if tbl:
                    cal_row = active_conn.execute(
                        "SELECT 1 FROM calendars WHERE provider = ? AND account_id = ? AND id = ?",
                        (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
                    ).fetchone()
                    cal_exists = cal_row is not None
                    if cal_exists:
                        synced_events = int(
                            active_conn.execute(
                                "SELECT COUNT(*) FROM events WHERE provider = ? AND account_id = ? AND calendar_id = ?",
                                (CALENDAR_PROVIDER, CALENDAR_ACCOUNT_ID, CALENDAR_ID),
                            ).fetchone()[0]
                        )
        except Exception as exc:
            _log.debug("Could not inspect Clockenstein status: %s", exc)
        finally:
            if own_conn and active_conn is not None:
                active_conn.close()

        return {
            "installed": installed,
            "enabled": bool(settings["enabled"]),
            "calendar_exists": cal_exists,
            "synced_events": synced_events,
            "keep_completed": bool(settings["keep_completed"]),
            "default_duration_min": int(settings["default_duration_min"]),
            "last_synced_at": self._last_synced_at,
            "last_error": self._last_error,
        }

    def status(self) -> dict[str, Any]:
        """Return current Mint Calendar sync status."""
        with self._lock:
            settings = self._get_settings()
            return self._build_status_unlocked(settings, installed=self._is_available())
