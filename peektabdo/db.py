"""Thread-safe SQLite database layer with WAL mode, migrations, Trash mode, and change log."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from .config import get_default_backup_dir, get_default_db_path
from .models import (
    Attachment,
    ChangeLogEntry,
    ChecklistItem,
    HabitLog,
    Place,
    PomodoroSession,
    SyncMapping,
    Tag,
    Task,
    TaskList,
    Template,
    new_id,
    utc_now_iso,
)
from .recurrence import calculate_streaks, validate_rrule

SCHEMA_VERSION = 2
DEFAULT_INBOX_ID = "inbox"
MAX_REMIND_OFFSET_MIN = 43200  # 30 days
MAX_NAG_INTERVAL_MIN = 1440  # 24 hours
MAX_SNOOZE_MINUTES = 525600  # 365 days

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lists (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    color TEXT NOT NULL DEFAULT '#3584e4',
    icon TEXT NOT NULL DEFAULT 'mail-unread-symbolic',
    position INTEGER NOT NULL DEFAULT 0,
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS places (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    wifi_ssids TEXT NOT NULL DEFAULT '[]',
    wifi_bssids TEXT NOT NULL DEFAULT '[]',
    latitude REAL,
    longitude REAL,
    radius_m INTEGER NOT NULL DEFAULT 150,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    list_id TEXT REFERENCES lists(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'trashed')),
    trashed_reason TEXT CHECK (trashed_reason IS NULL OR trashed_reason IN ('deleted', 'completed')),
    priority INTEGER NOT NULL DEFAULT 0 CHECK (priority BETWEEN 0 AND 3),
    pinned INTEGER NOT NULL DEFAULT 0,
    due_at TEXT,
    end_at TEXT,
    all_day INTEGER NOT NULL DEFAULT 0,
    remind_offset_min INTEGER NOT NULL DEFAULT 0,
    nag_enabled INTEGER NOT NULL DEFAULT 0,
    nag_interval_min INTEGER NOT NULL DEFAULT 10,
    snoozed_until TEXT,
    last_notified_at TEXT,
    rrule TEXT,
    recurrence_mode TEXT NOT NULL DEFAULT 'calendar' CHECK (recurrence_mode IN ('calendar', 'completion')),
    calendar_occurrences INTEGER NOT NULL DEFAULT 1,
    is_habit INTEGER NOT NULL DEFAULT 0,
    streak_current INTEGER NOT NULL DEFAULT 0,
    streak_best INTEGER NOT NULL DEFAULT 0,
    place_id TEXT REFERENCES places(id) ON DELETE SET NULL,
    place_trigger TEXT NOT NULL DEFAULT 'enter' CHECK (place_trigger IN ('enter', 'leave', 'both')),
    place_armed INTEGER NOT NULL DEFAULT 1,
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    trashed_at TEXT,
    sync_version INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_due ON tasks(status, due_at);
CREATE INDEX IF NOT EXISTS idx_tasks_list ON tasks(list_id);
CREATE INDEX IF NOT EXISTS idx_tasks_place ON tasks(place_id);
CREATE INDEX IF NOT EXISTS idx_tasks_trashed_at ON tasks(trashed_at);

CREATE TABLE IF NOT EXISTS checklist_items (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    checked INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_checklist_task ON checklist_items(task_id, position);

CREATE TABLE IF NOT EXISTS tags (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    color TEXT NOT NULL DEFAULT '#5e5c64',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_tags (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    tag_id TEXT NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, tag_id)
);

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('file', 'url')),
    label TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_attachments_task ON attachments(task_id);

CREATE TABLE IF NOT EXISTS templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS habit_logs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    occurred_at TEXT NOT NULL,
    scheduled_for TEXT,
    skipped INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_habit_logs_task ON habit_logs(task_id, occurred_at);

CREATE TABLE IF NOT EXISTS pomodoro_sessions (
    id TEXT PRIMARY KEY,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    phase TEXT NOT NULL,
    duration_sec INTEGER NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    ended_at TEXT
);

CREATE TABLE IF NOT EXISTS sync_mappings (
    provider_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    local_id TEXT NOT NULL,
    remote_id TEXT NOT NULL,
    remote_etag TEXT,
    last_synced_at TEXT,
    PRIMARY KEY (provider_id, entity_type, local_id)
);

CREATE INDEX IF NOT EXISTS idx_sync_remote ON sync_mappings(provider_id, entity_type, remote_id);

CREATE TABLE IF NOT EXISTS change_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('create', 'update', 'delete')),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    val = ts.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def validate_attachment_target(kind: str, target: str) -> str:
    """Validate an attachment kind and target URI/path, rejecting dangerous schemes."""
    if kind not in ("file", "url"):
        raise ValueError("Attachment kind must be 'file' or 'url'")
    if not isinstance(target, str):
        raise ValueError("Attachment target must be a string")
    cleaned = target.strip()
    if not cleaned:
        raise ValueError("Attachment target cannot be empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        raise ValueError("Attachment target cannot contain control characters")
    if kind == "url":
        parsed = urllib.parse.urlparse(cleaned)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError("URL attachments must use http:// or https:// with a valid host")
    else:
        if cleaned.lower().startswith("file://"):
            parsed = urllib.parse.urlparse(cleaned)
            if parsed.netloc.lower() not in ("", "localhost") or not parsed.path:
                raise ValueError("file:// attachments must reference a local path")
        elif not os.path.isabs(cleaned):
            raise ValueError("File attachments must be an absolute local path or file:// URI")
    return cleaned


def validate_iso_datetime(value: Any, field_name: str = "timestamp") -> Optional[str]:
    """Validate an optional ISO-8601 date/time string."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"Field '{field_name}' must be a valid ISO-8601 timestamp")
    cleaned = value.strip()
    if not cleaned:
        return None
    if _parse_iso(cleaned) is None:
        raise ValueError(f"Field '{field_name}' must be a valid ISO-8601 timestamp")
    return cleaned


def clamp_remind_offset_min(value: Any) -> int:
    """Clamp reminder lead time in minutes to [0, MAX_REMIND_OFFSET_MIN]."""
    return max(0, min(MAX_REMIND_OFFSET_MIN, int(value)))


def clamp_nag_interval_min(value: Any) -> int:
    """Clamp Nag repeat interval in minutes to [1, MAX_NAG_INTERVAL_MIN]."""
    return max(1, min(MAX_NAG_INTERVAL_MIN, int(value)))


NextDueFn = Callable[[Task, datetime, bool], tuple[Optional[str], Optional[str]]]


class Database:
    """Thread-safe SQLite repository for PeekTabDo."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else get_default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()
        self._tx_depth = 0
        if not self.path.exists():
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            except FileExistsError:
                pass
        self._conn = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            timeout=10.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._initialize()
        self._enforce_private_permissions()

    def _enforce_private_permissions(self) -> None:
        for candidate in (
            self.path,
            Path(f"{self.path}-wal"),
            Path(f"{self.path}-shm"),
        ):
            if candidate.exists():
                try:
                    os.chmod(candidate, 0o600)
                except OSError:
                    pass

    def _maybe_commit(self) -> None:
        if self._tx_depth == 0:
            self._conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Execute a block atomically inside a single SQLite transaction (reentrant)."""
        with self._lock:
            is_outer = self._tx_depth == 0
            if is_outer and not self._conn.in_transaction:
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield
            except BaseException:
                self._tx_depth -= 1
                if is_outer:
                    try:
                        self._conn.rollback()
                    except sqlite3.Error:
                        pass
                raise
            else:
                self._tx_depth -= 1
                if is_outer:
                    self._conn.commit()

    def _initialize(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.executescript(_SCHEMA_SQL)
            task_cols = {
                row["name"] for row in self._conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "calendar_occurrences" not in task_cols:
                self._conn.execute(
                    "ALTER TABLE tasks ADD COLUMN calendar_occurrences INTEGER NOT NULL DEFAULT 1"
                )
            cur = self._conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            current_version = cur[0] if cur and cur[0] is not None else 0
            if current_version < SCHEMA_VERSION:
                self._conn.execute(
                    "INSERT OR REPLACE INTO schema_version(version, applied_at) VALUES (?, ?)",
                    (SCHEMA_VERSION, utc_now_iso()),
                )
            # Ensure default Inbox list exists
            row = self._conn.execute("SELECT id FROM lists WHERE is_default = 1").fetchone()
            if not row:
                now = utc_now_iso()
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO lists(id, name, color, icon, position, is_default, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (DEFAULT_INBOX_ID, "Inbox", "#3584e4", "mail-unread-symbolic", 0, 1, now, now),
                )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _log_change(self, entity_type: str, entity_id: str, operation: str, payload: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO change_log(entity_type, entity_id, operation, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (entity_type, entity_id, operation, json.dumps(payload), utc_now_iso()),
        )

    def _scrub_task_change_log(self, task_id: str) -> None:
        """Replace prior task create/update payloads with a minimal tombstone."""
        self._conn.execute(
            "UPDATE change_log SET payload = ? WHERE entity_type = 'task' AND entity_id = ?",
            (json.dumps({"id": task_id}), task_id),
        )

    def _get_default_list_id(self) -> str:
        row = self._conn.execute("SELECT id FROM lists WHERE is_default = 1 LIMIT 1").fetchone()
        return row["id"] if row else DEFAULT_INBOX_ID

    # ------------------------------------------------------------------
    # Lists
    # ------------------------------------------------------------------

    def list_lists(self) -> list[TaskList]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM lists ORDER BY is_default DESC, position ASC, name ASC"
            ).fetchall()
            return [self._row_to_list(r) for r in rows]

    def get_list(self, list_id: str) -> Optional[TaskList]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM lists WHERE id = ?", (list_id,)).fetchone()
            return self._row_to_list(row) if row else None

    def find_list_by_name(self, name: str) -> Optional[TaskList]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM lists WHERE lower(name) = lower(?) LIMIT 1", (name.strip(),)
            ).fetchone()
            return self._row_to_list(row) if row else None

    def create_list(
        self,
        name: str,
        color: str = "#3584e4",
        icon: str = "view-list-symbolic",
        list_id: Optional[str] = None,
        position: Optional[int] = None,
        is_default: bool = False,
    ) -> TaskList:
        with self._lock:
            now = utc_now_iso()
            lid = list_id or new_id()
            if position is None:
                max_pos = self._conn.execute("SELECT COALESCE(MAX(position), 0) FROM lists").fetchone()[0]
                position = int(max_pos) + 1
            tlist = TaskList(
                id=lid,
                name=name.strip(),
                color=color,
                icon=icon,
                position=position,
                is_default=is_default,
                created_at=now,
                updated_at=now,
            )
            self._conn.execute(
                """
                INSERT INTO lists(id, name, color, icon, position, is_default, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tlist.id,
                    tlist.name,
                    tlist.color,
                    tlist.icon,
                    tlist.position,
                    int(tlist.is_default),
                    tlist.created_at,
                    tlist.updated_at,
                ),
            )
            self._log_change("list", tlist.id, "create", tlist.to_dict())
            self._maybe_commit()
            return tlist

    def update_list(self, list_id: str, **fields: Any) -> Optional[TaskList]:
        allowed = {"name", "color", "icon", "position"}
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        with self._lock:
            existing = self.get_list(list_id)
            if not existing:
                return None
            if not updates:
                return existing
            updates["updated_at"] = utc_now_iso()
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            params = list(updates.values()) + [list_id]
            self._conn.execute(f"UPDATE lists SET {set_clause} WHERE id = ?", params)
            updated = self.get_list(list_id)
            if updated:
                self._log_change("list", list_id, "update", updated.to_dict())
            self._maybe_commit()
            return updated

    def delete_list(self, list_id: str) -> bool:
        with self._lock:
            existing = self.get_list(list_id)
            if not existing or existing.is_default:
                return False
            default_id = self._get_default_list_id()
            affected_ids = [
                r["id"]
                for r in self._conn.execute(
                    "SELECT id FROM tasks WHERE list_id = ?", (list_id,)
                ).fetchall()
            ]
            now = utc_now_iso()
            self._conn.execute(
                "UPDATE tasks SET list_id = ?, updated_at = ?, sync_version = sync_version + 1 WHERE list_id = ?",
                (default_id, now, list_id),
            )
            for tid in affected_ids:
                task = self._get_task_unlocked(tid)
                if task:
                    self._log_change("task", tid, "update", task.to_dict())
            self._conn.execute("DELETE FROM lists WHERE id = ?", (list_id,))
            self._log_change("list", list_id, "delete", {"id": list_id})
            self._maybe_commit()
            return True

    # ------------------------------------------------------------------
    # Tags
    # ------------------------------------------------------------------

    def list_tags(self) -> list[Tag]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tags ORDER BY name ASC").fetchall()
            return [self._row_to_tag(r) for r in rows]

    def get_or_create_tag(self, name: str, color: str = "#5e5c64") -> Tag:
        cleaned = name.strip().lstrip("#")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tags WHERE lower(name) = lower(?) LIMIT 1", (cleaned,)
            ).fetchone()
            if row:
                return self._row_to_tag(row)
            tag = Tag(id=new_id(), name=cleaned, color=color, created_at=utc_now_iso())
            self._conn.execute(
                "INSERT INTO tags(id, name, color, created_at) VALUES (?, ?, ?, ?)",
                (tag.id, tag.name, tag.color, tag.created_at),
            )
            self._log_change("tag", tag.id, "create", tag.to_dict())
            self._maybe_commit()
            return tag

    def list_all_tags(self) -> list[Tag]:
        """Return all tags ordered by name."""
        return self.list_tags()

    def set_task_tags(self, task_id: str, tag_names: list[str]) -> list[Tag]:
        with self._lock:
            self._conn.execute("DELETE FROM task_tags WHERE task_id = ?", (task_id,))
            tags: list[Tag] = []
            seen: set[str] = set()
            for raw_name in tag_names:
                name = str(raw_name).strip().lstrip("#")
                if not name or name.lower() in seen:
                    continue
                seen.add(name.lower())
                tag = self.get_or_create_tag(name)
                self._conn.execute(
                    "INSERT OR IGNORE INTO task_tags(task_id, tag_id) VALUES (?, ?)",
                    (task_id, tag.id),
                )
                tags.append(tag)
            self._touch_task(task_id)
            self._maybe_commit()
            return tags

    def delete_tag(self, tag_id: str) -> bool:
        with self._lock:
            affected_ids = [
                r["task_id"]
                for r in self._conn.execute(
                    "SELECT task_id FROM task_tags WHERE tag_id = ?", (tag_id,)
                ).fetchall()
            ]
            cur = self._conn.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
            if cur.rowcount:
                for tid in affected_ids:
                    self._touch_task(tid)
                self._log_change("tag", tag_id, "delete", {"id": tag_id})
                self._maybe_commit()
                return True
            return False

    # ------------------------------------------------------------------
    # Places
    # ------------------------------------------------------------------

    def list_places(self) -> list[Place]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM places ORDER BY name ASC").fetchall()
            return [self._row_to_place(r) for r in rows]

    def get_place(self, place_id: str) -> Optional[Place]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM places WHERE id = ?", (place_id,)).fetchone()
            return self._row_to_place(row) if row else None

    def find_place_by_name(self, name: str) -> Optional[Place]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM places WHERE lower(name) = lower(?) LIMIT 1", (name.strip(),)
            ).fetchone()
            return self._row_to_place(row) if row else None

    def create_place(
        self,
        name: str,
        wifi_ssids: Optional[list[str]] = None,
        wifi_bssids: Optional[list[str]] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        radius_m: int = 150,
        place_id: Optional[str] = None,
    ) -> Place:
        with self._lock:
            now = utc_now_iso()
            place = Place(
                id=place_id or new_id(),
                name=name.strip(),
                wifi_ssids=[str(s).strip() for s in (wifi_ssids or []) if str(s).strip()],
                wifi_bssids=[str(b).strip().upper() for b in (wifi_bssids or []) if str(b).strip()],
                latitude=float(latitude) if latitude is not None else None,
                longitude=float(longitude) if longitude is not None else None,
                radius_m=max(10, int(radius_m)),
                created_at=now,
                updated_at=now,
            )
            self._conn.execute(
                """
                INSERT INTO places(id, name, wifi_ssids, wifi_bssids, latitude, longitude, radius_m, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    place.id,
                    place.name,
                    json.dumps(place.wifi_ssids),
                    json.dumps(place.wifi_bssids),
                    place.latitude,
                    place.longitude,
                    place.radius_m,
                    place.created_at,
                    place.updated_at,
                ),
            )
            self._log_change("place", place.id, "create", place.to_dict())
            self._maybe_commit()
            return place

    def update_place(self, place_id: str, **fields: Any) -> Optional[Place]:
        allowed = {"name", "wifi_ssids", "wifi_bssids", "latitude", "longitude", "radius_m"}
        with self._lock:
            existing = self.get_place(place_id)
            if not existing:
                return None
            updates: dict[str, Any] = {}
            for k, v in fields.items():
                if k not in allowed:
                    continue
                if k == "wifi_ssids":
                    updates[k] = json.dumps([str(s).strip() for s in (v or []) if str(s).strip()])
                elif k == "wifi_bssids":
                    updates[k] = json.dumps([str(b).strip().upper() for b in (v or []) if str(b).strip()])
                elif k == "radius_m" and v is not None:
                    updates[k] = max(10, int(v))
                else:
                    updates[k] = v
            if not updates:
                return existing
            updates["updated_at"] = utc_now_iso()
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            self._conn.execute(
                f"UPDATE places SET {set_clause} WHERE id = ?",
                list(updates.values()) + [place_id],
            )
            updated = self.get_place(place_id)
            if updated:
                self._log_change("place", place_id, "update", updated.to_dict())
            self._maybe_commit()
            return updated

    def delete_place(self, place_id: str) -> bool:
        with self._lock:
            affected_ids = [
                r["id"]
                for r in self._conn.execute(
                    "SELECT id FROM tasks WHERE place_id = ?", (place_id,)
                ).fetchall()
            ]
            cur = self._conn.execute("DELETE FROM places WHERE id = ?", (place_id,))
            if cur.rowcount:
                for tid in affected_ids:
                    self._touch_task(tid)
                self._log_change("place", place_id, "delete", {"id": place_id})
                self._maybe_commit()
                return True
            return False

    def get_tasks_for_place(self, place_id: str) -> list[Task]:
        """Return non-trashed tasks bound to a specific place."""
        return self.list_tasks(place_id=place_id)

    def list_all_tasks_raw(self) -> list[Task]:
        """Return all tasks across all statuses including trashed."""
        return self.list_tasks(include_trashed=True)

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    def create_task(
        self,
        title: str,
        description: str = "",
        list_id: Optional[str] = None,
        priority: int = 0,
        pinned: bool = False,
        due_at: Optional[str] = None,
        end_at: Optional[str] = None,
        all_day: bool = False,
        remind_offset_min: int = 0,
        nag_enabled: bool = False,
        nag_interval_min: int = 10,
        rrule: Optional[str] = None,
        recurrence_mode: str = "calendar",
        calendar_occurrences: int = 1,
        is_habit: bool = False,
        place_id: Optional[str] = None,
        place_trigger: str = "enter",
        checklist: Optional[list[str | dict[str, Any]]] = None,
        tags: Optional[list[str]] = None,
        attachments: Optional[list[dict[str, Any]]] = None,
        task_id: Optional[str] = None,
        status: str = "active",
        trashed_reason: Optional[str] = None,
        completed_at: Optional[str] = None,
        trashed_at: Optional[str] = None,
        streak_current: int = 0,
        streak_best: int = 0,
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
    ) -> Task:
        # Validate all inputs before opening the transaction or inserting any row.
        norm_due_at = validate_iso_datetime(due_at, "due_at")
        norm_end_at = validate_iso_datetime(end_at, "end_at")
        norm_rrule = validate_rrule(rrule)
        norm_remind = clamp_remind_offset_min(remind_offset_min)
        norm_nag_interval = clamp_nag_interval_min(nag_interval_min)
        validated_attachments: list[tuple[str, str, str, str]] = []
        if attachments:
            for att in attachments:
                if not isinstance(att, dict):
                    raise ValueError("Attachment entries must be objects")
                kind = str(att.get("kind") or "url")
                target = str(att.get("target") or "").strip()
                if not target:
                    continue
                validated_target = validate_attachment_target(kind, target)
                validated_attachments.append(
                    (
                        str(att.get("id") or new_id()),
                        kind,
                        str(att.get("label") or validated_target),
                        validated_target,
                    )
                )

        with self.transaction():
            now = utc_now_iso()
            tid = task_id or new_id()
            lid = list_id or self._get_default_list_id()
            max_pos = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) FROM tasks WHERE list_id = ?", (lid,)
            ).fetchone()[0]
            self._conn.execute(
                """
                INSERT INTO tasks(
                    id, list_id, title, description, status, trashed_reason, priority, pinned,
                    due_at, end_at, all_day, remind_offset_min, nag_enabled, nag_interval_min,
                    snoozed_until, last_notified_at, rrule, recurrence_mode, calendar_occurrences, is_habit,
                    streak_current, streak_best, place_id, place_trigger, place_armed,
                    position, created_at, updated_at, completed_at, trashed_at, sync_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    lid,
                    title.strip(),
                    description or "",
                    status,
                    trashed_reason,
                    max(0, min(3, int(priority))),
                    int(bool(pinned)),
                    norm_due_at,
                    norm_end_at,
                    int(bool(all_day)),
                    norm_remind,
                    int(bool(nag_enabled)),
                    norm_nag_interval,
                    None,
                    None,
                    norm_rrule,
                    recurrence_mode if recurrence_mode in ("calendar", "completion") else "calendar",
                    max(1, min(30, int(calendar_occurrences or 1))),
                    int(bool(is_habit)),
                    max(0, int(streak_current)),
                    max(0, int(streak_best)),
                    place_id,
                    place_trigger if place_trigger in ("enter", "leave", "both") else "enter",
                    1,
                    int(max_pos) + 1,
                    created_at or now,
                    updated_at or now,
                    completed_at,
                    trashed_at,
                    1,
                ),
            )
            if checklist:
                for idx, item in enumerate(checklist):
                    if isinstance(item, str):
                        text, checked, cid = item.strip(), False, new_id()
                    else:
                        text = str(item.get("text") or "").strip()
                        checked = bool(item.get("checked", False))
                        raw_cid = item.get("id")
                        cid = str(raw_cid) if raw_cid else new_id()
                    if not text:
                        continue
                    existing_ci = self._conn.execute(
                        "SELECT task_id FROM checklist_items WHERE id = ?", (cid,)
                    ).fetchone()
                    if existing_ci is not None:
                        cid = new_id()
                    self._conn.execute(
                        "INSERT INTO checklist_items(id, task_id, text, checked, position, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (cid, tid, text, int(checked), idx, now),
                    )
            if tags:
                seen: set[str] = set()
                for raw_tag in tags:
                    tname = str(raw_tag).strip().lstrip("#")
                    if not tname or tname.lower() in seen:
                        continue
                    seen.add(tname.lower())
                    row = self._conn.execute(
                        "SELECT id FROM tags WHERE lower(name) = lower(?)", (tname,)
                    ).fetchone()
                    if row:
                        tag_id = row["id"]
                    else:
                        tag_id = new_id()
                        self._conn.execute(
                            "INSERT INTO tags(id, name, color, created_at) VALUES (?, ?, ?, ?)",
                            (tag_id, tname, "#5e5c64", now),
                        )
                    self._conn.execute(
                        "INSERT OR IGNORE INTO task_tags(task_id, tag_id) VALUES (?, ?)",
                        (tid, tag_id),
                    )
            for att_id, kind, label, validated_target in validated_attachments:
                self._conn.execute(
                    "INSERT INTO attachments(id, task_id, kind, label, target, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (att_id, tid, kind, label, validated_target, now),
                )
            task = self._get_task_unlocked(tid)
            assert task is not None
            self._log_change("task", tid, "create", task.to_dict())
            return task

    def get_task(self, task_id: str) -> Optional[Task]:
        with self._lock:
            return self._get_task_unlocked(task_id)

    def _get_task_unlocked(self, task_id: str) -> Optional[Task]:
        row = self._conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return None
        return self._hydrate_task(row)

    def update_task(self, task_id: str, **fields: Any) -> Optional[Task]:
        allowed = {
            "list_id",
            "title",
            "description",
            "status",
            "trashed_reason",
            "priority",
            "pinned",
            "due_at",
            "end_at",
            "all_day",
            "remind_offset_min",
            "nag_enabled",
            "nag_interval_min",
            "snoozed_until",
            "last_notified_at",
            "rrule",
            "recurrence_mode",
            "calendar_occurrences",
            "is_habit",
            "streak_current",
            "streak_best",
            "place_id",
            "place_trigger",
            "place_armed",
            "position",
            "completed_at",
            "trashed_at",
        }
        bool_cols = {"pinned", "all_day", "nag_enabled", "is_habit", "place_armed"}
        with self.transaction():
            existing = self._get_task_unlocked(task_id)
            if not existing:
                return None
            updates: dict[str, Any] = {}
            for k, v in fields.items():
                if k not in allowed:
                    continue
                if k in bool_cols:
                    updates[k] = int(bool(v))
                elif k == "list_id":
                    updates[k] = self._get_default_list_id() if v is None else v
                elif k == "priority" and v is not None:
                    updates[k] = max(0, min(3, int(v)))
                elif k == "nag_interval_min" and v is not None:
                    updates[k] = clamp_nag_interval_min(v)
                elif k == "remind_offset_min" and v is not None:
                    updates[k] = clamp_remind_offset_min(v)
                elif k == "rrule":
                    updates[k] = validate_rrule(v)
                elif k in ("due_at", "end_at", "snoozed_until"):
                    updates[k] = validate_iso_datetime(v, k)
                elif k == "calendar_occurrences":
                    updates[k] = 1 if v is None else max(1, min(30, int(v)))
                elif k == "title" and v is not None:
                    updates[k] = str(v).strip()
                elif k == "description" and v is not None:
                    updates[k] = str(v)
                else:
                    updates[k] = v

            tags_arg = fields.get("tags")
            if "due_at" in updates and updates["due_at"] != existing.due_at:
                if "last_notified_at" not in updates:
                    updates["last_notified_at"] = None
                if "snoozed_until" not in updates:
                    updates["snoozed_until"] = None
            if updates:
                updates["updated_at"] = utc_now_iso()
                updates["sync_version"] = existing.sync_version + 1
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                self._conn.execute(
                    f"UPDATE tasks SET {set_clause} WHERE id = ?",
                    list(updates.values()) + [task_id],
                )
            elif tags_arg is not None:
                self._conn.execute(
                    "UPDATE tasks SET updated_at = ?, sync_version = ? WHERE id = ?",
                    (utc_now_iso(), existing.sync_version + 1, task_id),
                )

            if tags_arg is not None:
                self._conn.execute("DELETE FROM task_tags WHERE task_id = ?", (task_id,))
                now = utc_now_iso()
                seen: set[str] = set()
                for raw_tag in tags_arg:
                    tname = str(raw_tag).strip().lstrip("#")
                    if not tname or tname.lower() in seen:
                        continue
                    seen.add(tname.lower())
                    row = self._conn.execute(
                        "SELECT id FROM tags WHERE lower(name) = lower(?)", (tname,)
                    ).fetchone()
                    tag_id = row["id"] if row else new_id()
                    if not row:
                        self._conn.execute(
                            "INSERT INTO tags(id, name, color, created_at) VALUES (?, ?, ?, ?)",
                            (tag_id, tname, "#5e5c64", now),
                        )
                    self._conn.execute(
                        "INSERT OR IGNORE INTO task_tags(task_id, tag_id) VALUES (?, ?)",
                        (task_id, tag_id),
                    )

            updated = self._get_task_unlocked(task_id)
            if updated:
                self._log_change("task", task_id, "update", updated.to_dict())
            return updated

    def complete_task(
        self,
        task_id: str,
        trash_completed_mode: bool = True,
        next_due_fn: Optional[NextDueFn] = None,
        completed_at: Optional[datetime] = None,
    ) -> Optional[Task]:
        """Complete a task.

        Non-recurring tasks move to Trash (trashed_reason='completed') when
        trash_completed_mode is True, or status='completed' otherwise.
        Recurring tasks log a completion, update streaks, reset checklist items,
        and advance due_at/end_at using next_due_fn.
        """
        with self.transaction():
            task = self._get_task_unlocked(task_id)
            if not task:
                return None
            if task.status == "trashed":
                return task
            now_dt = completed_at or datetime.now(timezone.utc)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            now_iso = now_dt.replace(microsecond=0).isoformat()

            if task.rrule:
                next_due: Optional[str] = task.due_at
                next_end: Optional[str] = task.end_at
                exhausted = False
                if next_due_fn is not None:
                    next_due, next_end = next_due_fn(task, now_dt, False)
                    if next_due is None:
                        exhausted = True
                self._conn.execute(
                    "INSERT INTO habit_logs(id, task_id, occurred_at, scheduled_for, skipped) VALUES (?, ?, ?, ?, 0)",
                    (new_id(), task_id, now_iso, task.due_at),
                )
                logs = self.list_habit_logs(task_id)
                calc_current, calc_best = calculate_streaks(logs, rrule=task.rrule)
                new_streak = calc_current
                new_best = max(task.streak_best, calc_best)
                if exhausted:
                    if trash_completed_mode:
                        self._conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'trashed', trashed_reason = 'completed',
                                completed_at = ?, trashed_at = ?, snoozed_until = NULL,
                                last_notified_at = NULL, streak_current = ?, streak_best = ?,
                                updated_at = ?, sync_version = ?
                            WHERE id = ?
                            """,
                            (now_iso, now_iso, new_streak, new_best, now_iso, task.sync_version + 1, task_id),
                        )
                    else:
                        self._conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'completed', trashed_reason = NULL,
                                completed_at = ?, trashed_at = NULL, snoozed_until = NULL,
                                last_notified_at = NULL, streak_current = ?, streak_best = ?,
                                updated_at = ?, sync_version = ?
                            WHERE id = ?
                            """,
                            (now_iso, new_streak, new_best, now_iso, task.sync_version + 1, task_id),
                        )
                else:
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET due_at = ?, end_at = ?, snoozed_until = NULL, last_notified_at = NULL,
                            streak_current = ?, streak_best = ?, place_armed = 1,
                            status = 'active', trashed_reason = NULL, trashed_at = NULL,
                            completed_at = ?, updated_at = ?, sync_version = ?
                        WHERE id = ?
                        """,
                        (
                            next_due,
                            next_end,
                            new_streak,
                            new_best,
                            now_iso,
                            now_iso,
                            task.sync_version + 1,
                            task_id,
                        ),
                    )
                    self._conn.execute(
                        "UPDATE checklist_items SET checked = 0, updated_at = ? WHERE task_id = ?",
                        (now_iso, task_id),
                    )
            elif trash_completed_mode:
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'trashed', trashed_reason = 'completed',
                        completed_at = ?, trashed_at = ?, snoozed_until = NULL,
                        updated_at = ?, sync_version = ?
                    WHERE id = ?
                    """,
                    (now_iso, now_iso, now_iso, task.sync_version + 1, task_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'completed', trashed_reason = NULL,
                        completed_at = ?, trashed_at = NULL, snoozed_until = NULL,
                        updated_at = ?, sync_version = ?
                    WHERE id = ?
                    """,
                    (now_iso, now_iso, task.sync_version + 1, task_id),
                )

            updated = self._get_task_unlocked(task_id)
            if updated:
                self._log_change("task", task_id, "update", updated.to_dict())
            return updated

    def skip_task(
        self,
        task_id: str,
        next_due_fn: Optional[NextDueFn] = None,
        skipped_at: Optional[datetime] = None,
        trash_completed_mode: bool = True,
    ) -> Optional[Task]:
        """Skip the current occurrence of a recurring task without breaking its streak."""
        with self.transaction():
            task = self._get_task_unlocked(task_id)
            if not task or not task.rrule:
                return None
            now_dt = skipped_at or datetime.now(timezone.utc)
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
            now_iso = now_dt.replace(microsecond=0).isoformat()
            next_due: Optional[str] = task.due_at
            next_end: Optional[str] = task.end_at
            exhausted = False
            if next_due_fn is not None:
                next_due, next_end = next_due_fn(task, now_dt, True)
                if next_due is None:
                    exhausted = True
            self._conn.execute(
                "INSERT INTO habit_logs(id, task_id, occurred_at, scheduled_for, skipped) VALUES (?, ?, ?, ?, 1)",
                (new_id(), task_id, now_iso, task.due_at),
            )
            if exhausted:
                if trash_completed_mode:
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'trashed', trashed_reason = 'completed',
                            completed_at = ?, trashed_at = ?, snoozed_until = NULL,
                            last_notified_at = NULL, updated_at = ?, sync_version = ?
                        WHERE id = ?
                        """,
                        (now_iso, now_iso, now_iso, task.sync_version + 1, task_id),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE tasks
                        SET status = 'completed', trashed_reason = NULL,
                            completed_at = ?, trashed_at = NULL, snoozed_until = NULL,
                            last_notified_at = NULL, updated_at = ?, sync_version = ?
                        WHERE id = ?
                        """,
                        (now_iso, now_iso, task.sync_version + 1, task_id),
                    )
            else:
                self._conn.execute(
                    """
                    UPDATE tasks
                    SET due_at = ?, end_at = ?, snoozed_until = NULL, last_notified_at = NULL,
                        place_armed = 1, updated_at = ?, sync_version = ?
                    WHERE id = ?
                    """,
                    (next_due, next_end, now_iso, task.sync_version + 1, task_id),
                )
                self._conn.execute(
                    "UPDATE checklist_items SET checked = 0, updated_at = ? WHERE task_id = ?",
                    (now_iso, task_id),
                )
            updated = self._get_task_unlocked(task_id)
            if updated:
                self._log_change("task", task_id, "update", updated.to_dict())
            return updated

    def soft_delete_task(self, task_id: str) -> Optional[Task]:
        with self._lock:
            task = self._get_task_unlocked(task_id)
            if not task:
                return None
            now = utc_now_iso()
            self._conn.execute(
                """
                UPDATE tasks
                SET status = 'trashed', trashed_reason = 'deleted',
                    trashed_at = ?, snoozed_until = NULL, updated_at = ?, sync_version = ?
                WHERE id = ?
                """,
                (now, now, task.sync_version + 1, task_id),
            )
            updated = self._get_task_unlocked(task_id)
            if updated:
                self._log_change("task", task_id, "update", updated.to_dict())
            self._maybe_commit()
            return updated

    def restore_task(self, task_id: str) -> Optional[Task]:
        with self._lock:
            task = self._get_task_unlocked(task_id)
            if not task:
                return None
            now = utc_now_iso()
            self._conn.execute(
                """
                UPDATE tasks
                SET status = 'active', trashed_reason = NULL,
                    trashed_at = NULL, completed_at = NULL, last_notified_at = NULL,
                    updated_at = ?, sync_version = ?
                WHERE id = ?
                """,
                (now, task.sync_version + 1, task_id),
            )
            updated = self._get_task_unlocked(task_id)
            if updated:
                self._log_change("task", task_id, "update", updated.to_dict())
            self._maybe_commit()
            return updated

    def hard_delete_task(self, task_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            if cur.rowcount:
                self._scrub_task_change_log(task_id)
                self._log_change("task", task_id, "delete", {"id": task_id})
                self._maybe_commit()
                return True
            return False

    def empty_trash(self, reason: Optional[str] = None) -> int:
        with self._lock:
            if reason in ("deleted", "completed"):
                ids = [
                    r["id"]
                    for r in self._conn.execute(
                        "SELECT id FROM tasks WHERE status = 'trashed' AND trashed_reason = ?",
                        (reason,),
                    ).fetchall()
                ]
                cur = self._conn.execute(
                    "DELETE FROM tasks WHERE status = 'trashed' AND trashed_reason = ?",
                    (reason,),
                )
            else:
                ids = [
                    r["id"]
                    for r in self._conn.execute(
                        "SELECT id FROM tasks WHERE status = 'trashed'"
                    ).fetchall()
                ]
                cur = self._conn.execute("DELETE FROM tasks WHERE status = 'trashed'")
            for tid in ids:
                self._scrub_task_change_log(tid)
                self._log_change("task", tid, "delete", {"id": tid})
            self._maybe_commit()
            return cur.rowcount

    def purge_expired_trash(self, retention_days: int, now: Optional[datetime] = None) -> int:
        if retention_days <= 0:
            return 0
        ref = now or datetime.now(timezone.utc)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        cutoff = ref - timedelta(days=retention_days)
        purged = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, trashed_at FROM tasks WHERE status = 'trashed'"
            ).fetchall()
            for r in rows:
                t_dt = _parse_iso(r["trashed_at"])
                if t_dt and t_dt <= cutoff:
                    self._conn.execute("DELETE FROM tasks WHERE id = ?", (r["id"],))
                    self._scrub_task_change_log(r["id"])
                    self._log_change("task", r["id"], "delete", {"id": r["id"]})
                    purged += 1
            if purged:
                self._maybe_commit()
        return purged

    def reorder_tasks(self, task_ids: list[str]) -> None:
        """Reorder submitted tasks within their existing slots in the global order."""
        seen: set[str] = set()
        submitted: list[str] = []
        for tid in task_ids:
            if tid and tid not in seen:
                seen.add(tid)
                submitted.append(tid)
        if not submitted:
            return
        with self.transaction():
            rows = self._conn.execute(
                "SELECT id, position FROM tasks ORDER BY position ASC, created_at ASC, id ASC"
            ).fetchall()
            if not rows:
                return
            all_ids = [r["id"] for r in rows]
            old_pos = {r["id"]: int(r["position"]) for r in rows}
            all_set = set(all_ids)
            valid_submitted = [tid for tid in submitted if tid in all_set]
            if not valid_submitted:
                return
            submitted_set = set(valid_submitted)
            slots = [idx for idx, tid in enumerate(all_ids) if tid in submitted_set]
            new_order = list(all_ids)
            for slot_idx, tid in zip(slots, valid_submitted):
                new_order[slot_idx] = tid
            now = utc_now_iso()
            for pos, tid in enumerate(new_order):
                if old_pos[tid] == pos:
                    continue
                self._conn.execute(
                    "UPDATE tasks SET position = ?, updated_at = ?, sync_version = sync_version + 1 WHERE id = ?",
                    (pos, now, tid),
                )
                task = self._get_task_unlocked(tid)
                if task:
                    self._log_change("task", tid, "update", task.to_dict())

    def list_tasks(
        self,
        view: Optional[str] = None,
        list_id: Optional[str] = None,
        tag: Optional[str] = None,
        place_id: Optional[str] = None,
        query: Optional[str] = None,
        priority: Optional[int] = None,
        trash_filter: str = "all",
        include_trashed: bool = False,
        now: Optional[datetime] = None,
    ) -> list[Task]:
        """Query tasks by smart view, list, tag, place, priority, or search text."""
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []

            if view == "trash":
                clauses.append("t.status = 'trashed'")
                if trash_filter in ("completed", "deleted"):
                    clauses.append("t.trashed_reason = ?")
                    params.append(trash_filter)
            elif view == "completed":
                clauses.append("t.status = 'completed'")
            elif view in ("inbox", "today", "upcoming", "overdue", "places", "habits"):
                clauses.append("t.status = 'active'")
                if view == "inbox":
                    default_id = self._get_default_list_id()
                    clauses.append("(t.list_id = ? OR t.list_id IS NULL)")
                    params.append(default_id)
                elif view == "places":
                    clauses.append("t.place_id IS NOT NULL")
                elif view == "habits":
                    clauses.append("(t.is_habit = 1 OR t.rrule IS NOT NULL)")
            elif not include_trashed:
                clauses.append("t.status != 'trashed'")

            if list_id:
                clauses.append("t.list_id = ?")
                params.append(list_id)
            if place_id:
                clauses.append("t.place_id = ?")
                params.append(place_id)
            if priority is not None:
                clauses.append("t.priority = ?")
                params.append(int(priority))
            if tag:
                clauses.append(
                    """
                    EXISTS (
                        SELECT 1 FROM task_tags tt
                        JOIN tags tg ON tg.id = tt.tag_id
                        WHERE tt.task_id = t.id AND lower(tg.name) = lower(?)
                    )
                    """
                )
                params.append(tag.strip().lstrip("#"))
            if query and query.strip():
                escaped = (
                    query.strip()
                    .replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                like = f"%{escaped}%"
                clauses.append(
                    """
                    (
                        t.title LIKE ? ESCAPE '\\' COLLATE NOCASE
                        OR t.description LIKE ? ESCAPE '\\' COLLATE NOCASE
                        OR EXISTS (
                            SELECT 1 FROM checklist_items ci
                            WHERE ci.task_id = t.id AND ci.text LIKE ? ESCAPE '\\' COLLATE NOCASE
                        )
                        OR EXISTS (
                            SELECT 1 FROM task_tags tt
                            JOIN tags tg ON tg.id = tt.tag_id
                            WHERE tt.task_id = t.id AND tg.name LIKE ? ESCAPE '\\' COLLATE NOCASE
                        )
                    )
                    """
                )
                params.extend([like, like, like, like])

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._conn.execute(
                f"""
                SELECT t.* FROM tasks t
                {where_sql}
                ORDER BY t.pinned DESC, t.position ASC, t.priority DESC,
                         CASE WHEN t.due_at IS NULL THEN 1 ELSE 0 END ASC,
                         t.due_at ASC, t.created_at ASC
                """,
                params,
            ).fetchall()
            tasks = [self._hydrate_task(r) for r in rows]

        # Date-based smart view filtering in local timezone
        if view in ("today", "upcoming", "overdue"):
            ref = now or datetime.now().astimezone()
            if ref.tzinfo is None:
                ref = ref.astimezone()
            local_today = ref.date()
            upcoming_end = local_today + timedelta(days=7)
            filtered: list[Task] = []
            for task in tasks:
                due_dt = _parse_iso(task.due_at)
                if not due_dt:
                    continue
                due_local = due_dt.astimezone(ref.tzinfo)
                if view == "today":
                    if due_local.date() <= local_today:
                        filtered.append(task)
                elif view == "upcoming":
                    if local_today <= due_local.date() <= upcoming_end:
                        filtered.append(task)
                elif view == "overdue":
                    if task.all_day:
                        if due_local.date() < local_today:
                            filtered.append(task)
                    elif due_dt < ref.astimezone(timezone.utc):
                        filtered.append(task)
            return filtered
        return tasks

    # ------------------------------------------------------------------
    # Checklist items
    # ------------------------------------------------------------------

    def get_checklist_item(self, item_id: str) -> Optional[ChecklistItem]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM checklist_items WHERE id = ?", (item_id,)
            ).fetchone()
            return self._row_to_checklist(row) if row else None

    def add_checklist_item(self, task_id: str, text: str) -> Optional[ChecklistItem]:
        with self._lock:
            if not self._conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                return None
            max_pos = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) FROM checklist_items WHERE task_id = ?", (task_id,)
            ).fetchone()[0]
            item = ChecklistItem(
                id=new_id(),
                task_id=task_id,
                text=text.strip(),
                checked=False,
                position=int(max_pos) + 1,
                updated_at=utc_now_iso(),
            )
            self._conn.execute(
                "INSERT INTO checklist_items(id, task_id, text, checked, position, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (item.id, item.task_id, item.text, 0, item.position, item.updated_at),
            )
            self._touch_task(task_id)
            self._maybe_commit()
            return item

    def update_checklist_item(self, item_id: str, **fields: Any) -> Optional[ChecklistItem]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM checklist_items WHERE id = ?", (item_id,)).fetchone()
            if not row:
                return None
            updates: dict[str, Any] = {}
            if "text" in fields and fields["text"] is not None:
                updates["text"] = str(fields["text"]).strip()
            if "checked" in fields and fields["checked"] is not None:
                updates["checked"] = int(bool(fields["checked"]))
            if "position" in fields and fields["position"] is not None:
                updates["position"] = int(fields["position"])
            if updates:
                updates["updated_at"] = utc_now_iso()
                set_clause = ", ".join(f"{k} = ?" for k in updates)
                self._conn.execute(
                    f"UPDATE checklist_items SET {set_clause} WHERE id = ?",
                    list(updates.values()) + [item_id],
                )
                self._touch_task(row["task_id"])
                self._maybe_commit()
            updated = self._conn.execute("SELECT * FROM checklist_items WHERE id = ?", (item_id,)).fetchone()
            return self._row_to_checklist(updated) if updated else None

    def delete_checklist_item(self, item_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT task_id FROM checklist_items WHERE id = ?", (item_id,)).fetchone()
            if not row:
                return False
            self._conn.execute("DELETE FROM checklist_items WHERE id = ?", (item_id,))
            self._touch_task(row["task_id"])
            self._maybe_commit()
            return True

    def reorder_checklist(self, task_id: str, item_ids: list[str]) -> None:
        with self._lock:
            now = utc_now_iso()
            for pos, iid in enumerate(item_ids):
                self._conn.execute(
                    "UPDATE checklist_items SET position = ?, updated_at = ? WHERE id = ? AND task_id = ?",
                    (pos, now, iid, task_id),
                )
            self._touch_task(task_id)
            self._maybe_commit()

    def replace_task_checklist(self, task_id: str, items: list[str | dict[str, Any]]) -> None:
        """Atomically replace a task's checklist without stealing IDs from other tasks."""
        with self.transaction():
            if not self._conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                return
            self._conn.execute("DELETE FROM checklist_items WHERE task_id = ?", (task_id,))
            now = utc_now_iso()
            used_ids: set[str] = set()
            for idx, ci in enumerate(items):
                if isinstance(ci, str):
                    text, checked, raw_cid, pos = ci.strip(), False, None, idx
                elif isinstance(ci, dict):
                    text = str(ci.get("text") or "").strip()
                    checked = bool(ci.get("checked", False))
                    raw_cid = ci.get("id")
                    pos = int(ci.get("position", idx))
                else:
                    raise ValueError("Checklist entries must be strings or objects")
                if not text:
                    continue
                cid = str(raw_cid) if raw_cid else new_id()
                if cid in used_ids:
                    cid = new_id()
                else:
                    existing_owner = self._conn.execute(
                        "SELECT task_id FROM checklist_items WHERE id = ?", (cid,)
                    ).fetchone()
                    if existing_owner is not None:
                        cid = new_id()
                used_ids.add(cid)
                self._conn.execute(
                    """
                    INSERT INTO checklist_items(id, task_id, text, checked, position, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cid, task_id, text, int(checked), pos, now),
                )
            self._touch_task(task_id)

    def _touch_task(self, task_id: str) -> None:
        row = self._conn.execute("SELECT sync_version FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return
        self._conn.execute(
            "UPDATE tasks SET updated_at = ?, sync_version = ? WHERE id = ?",
            (utc_now_iso(), int(row["sync_version"]) + 1, task_id),
        )
        task = self._get_task_unlocked(task_id)
        if task:
            self._log_change("task", task_id, "update", task.to_dict())

    # ------------------------------------------------------------------
    # Attachments
    # ------------------------------------------------------------------

    def get_attachment(self, attachment_id: str) -> Optional[Attachment]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM attachments WHERE id = ?", (attachment_id,)
            ).fetchone()
            return self._row_to_attachment(row) if row else None

    def add_attachment(self, task_id: str, kind: str, target: str, label: str = "") -> Optional[Attachment]:
        validated_target = validate_attachment_target(kind, target)
        with self._lock:
            if not self._conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                return None
            att = Attachment(
                id=new_id(),
                task_id=task_id,
                kind=kind,
                label=(label or validated_target).strip(),
                target=validated_target,
                created_at=utc_now_iso(),
            )
            self._conn.execute(
                "INSERT INTO attachments(id, task_id, kind, label, target, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (att.id, att.task_id, att.kind, att.label, att.target, att.created_at),
            )
            self._touch_task(task_id)
            self._maybe_commit()
            return att

    def delete_attachment(self, attachment_id: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT task_id FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
            if not row:
                return False
            self._conn.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
            self._touch_task(row["task_id"])
            self._maybe_commit()
            return True

    # ------------------------------------------------------------------
    # Templates
    # ------------------------------------------------------------------

    def list_templates(self) -> list[Template]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM templates ORDER BY name ASC").fetchall()
            return [self._row_to_template(r) for r in rows]

    def get_template(self, template_id: str) -> Optional[Template]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM templates WHERE id = ?", (template_id,)).fetchone()
            return self._row_to_template(row) if row else None

    def create_template(self, name: str, payload: dict[str, Any]) -> Template:
        with self._lock:
            now = utc_now_iso()
            tpl = Template(id=new_id(), name=name.strip(), payload=payload, created_at=now, updated_at=now)
            self._conn.execute(
                "INSERT INTO templates(id, name, payload, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (tpl.id, tpl.name, json.dumps(tpl.payload), tpl.created_at, tpl.updated_at),
            )
            self._maybe_commit()
            return tpl

    def upsert_template(
        self,
        name: str,
        payload: dict[str, Any],
        template_id: Optional[str] = None,
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
    ) -> Template:
        """Create or update a template by ID or case-insensitive name."""
        cleaned_name = name.strip()
        with self._lock:
            existing: Optional[Template] = None
            if template_id:
                existing = self.get_template(template_id)
            if existing is None:
                row = self._conn.execute(
                    "SELECT * FROM templates WHERE lower(name) = lower(?) LIMIT 1",
                    (cleaned_name,),
                ).fetchone()
                if row:
                    existing = self._row_to_template(row)
            now = utc_now_iso()
            if existing is not None:
                eff_updated = str(updated_at or now)
                self._conn.execute(
                    "UPDATE templates SET name = ?, payload = ?, updated_at = ? WHERE id = ?",
                    (cleaned_name, json.dumps(payload), eff_updated, existing.id),
                )
                self._maybe_commit()
                return Template(
                    id=existing.id,
                    name=cleaned_name,
                    payload=payload,
                    created_at=existing.created_at,
                    updated_at=eff_updated,
                )
            tid = template_id or new_id()
            eff_created = str(created_at or now)
            eff_updated = str(updated_at or now)
            self._conn.execute(
                "INSERT INTO templates(id, name, payload, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (tid, cleaned_name, json.dumps(payload), eff_created, eff_updated),
            )
            self._maybe_commit()
            return Template(
                id=tid,
                name=cleaned_name,
                payload=payload,
                created_at=eff_created,
                updated_at=eff_updated,
            )

    def save_task_as_template(self, task_id: str, name: Optional[str] = None) -> Optional[Template]:
        task = self.get_task(task_id)
        if not task:
            return None
        payload = {
            "title": task.title,
            "description": task.description,
            "list_id": task.list_id,
            "priority": task.priority,
            "rrule": task.rrule,
            "recurrence_mode": task.recurrence_mode,
            "is_habit": task.is_habit,
            "nag_enabled": task.nag_enabled,
            "nag_interval_min": task.nag_interval_min,
            "tags": [t.name for t in task.tags],
            "checklist": [c.text for c in task.checklist],
        }
        return self.create_template(name or task.title, payload)

    def instantiate_template(self, template_id: str) -> Optional[Task]:
        tpl = self.get_template(template_id)
        if not tpl:
            return None
        p = tpl.payload
        raw_list_id = p.get("list_id")
        list_id = str(raw_list_id) if raw_list_id and self.get_list(str(raw_list_id)) else None
        return self.create_task(
            title=str(p.get("title") or tpl.name),
            description=str(p.get("description") or ""),
            list_id=list_id,
            priority=int(p.get("priority", 0)),
            rrule=p.get("rrule"),
            recurrence_mode=str(p.get("recurrence_mode") or "calendar"),
            is_habit=bool(p.get("is_habit", False)),
            nag_enabled=bool(p.get("nag_enabled", False)),
            nag_interval_min=int(p.get("nag_interval_min", 10)),
            tags=list(p.get("tags") or []),
            checklist=list(p.get("checklist") or []),
        )

    def delete_template(self, template_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM templates WHERE id = ?", (template_id,))
            self._maybe_commit()
            return bool(cur.rowcount)

    def import_habit_log(
        self,
        task_id: str,
        occurred_at: str,
        scheduled_for: Optional[str] = None,
        skipped: bool = False,
        log_id: Optional[str] = None,
    ) -> bool:
        """Insert a habit log idempotently during import, returning True if inserted."""
        with self._lock:
            if not self._conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone():
                return False
            lid = log_id or new_id()
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO habit_logs(id, task_id, occurred_at, scheduled_for, skipped)
                VALUES (?, ?, ?, ?, ?)
                """,
                (lid, task_id, occurred_at, scheduled_for, int(bool(skipped))),
            )
            self._maybe_commit()
            return bool(cur.rowcount)

    # ------------------------------------------------------------------
    # Habit logs & Pomodoro sessions
    # ------------------------------------------------------------------

    def list_habit_logs(self, task_id: Optional[str] = None) -> list[HabitLog]:
        with self._lock:
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM habit_logs WHERE task_id = ? ORDER BY occurred_at ASC", (task_id,)
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM habit_logs ORDER BY occurred_at ASC").fetchall()
            return [
                HabitLog(
                    id=r["id"],
                    task_id=r["task_id"],
                    occurred_at=r["occurred_at"],
                    scheduled_for=r["scheduled_for"],
                    skipped=bool(r["skipped"]),
                )
                for r in rows
            ]

    def record_pomodoro_session(self, session: PomodoroSession) -> PomodoroSession:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pomodoro_sessions(id, task_id, phase, duration_sec, completed, started_at, ended_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.id,
                    session.task_id,
                    session.phase,
                    int(session.duration_sec),
                    int(bool(session.completed)),
                    session.started_at,
                    session.ended_at,
                ),
            )
            self._maybe_commit()
            return session

    def list_pomodoro_sessions(self, task_id: Optional[str] = None, limit: int = 50) -> list[PomodoroSession]:
        with self._lock:
            if task_id:
                rows = self._conn.execute(
                    "SELECT * FROM pomodoro_sessions WHERE task_id = ? ORDER BY started_at DESC LIMIT ?",
                    (task_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM pomodoro_sessions ORDER BY started_at DESC LIMIT ?", (limit,)
                ).fetchall()
            return [
                PomodoroSession(
                    id=r["id"],
                    task_id=r["task_id"],
                    phase=r["phase"],
                    duration_sec=int(r["duration_sec"]),
                    completed=bool(r["completed"]),
                    started_at=r["started_at"],
                    ended_at=r["ended_at"],
                )
                for r in rows
            ]

    # ------------------------------------------------------------------
    # Sync mappings & change log
    # ------------------------------------------------------------------

    def upsert_sync_mapping(self, mapping: SyncMapping) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_mappings(provider_id, entity_type, local_id, remote_id, remote_etag, last_synced_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_id, entity_type, local_id) DO UPDATE SET
                    remote_id = excluded.remote_id,
                    remote_etag = excluded.remote_etag,
                    last_synced_at = excluded.last_synced_at
                """,
                (
                    mapping.provider_id,
                    mapping.entity_type,
                    mapping.local_id,
                    mapping.remote_id,
                    mapping.remote_etag,
                    mapping.last_synced_at or utc_now_iso(),
                ),
            )
            self._maybe_commit()

    def get_sync_mapping(
        self, provider_id: str, entity_type: str, local_id: Optional[str] = None, remote_id: Optional[str] = None
    ) -> Optional[SyncMapping]:
        with self._lock:
            if local_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM sync_mappings WHERE provider_id = ? AND entity_type = ? AND local_id = ?",
                    (provider_id, entity_type, local_id),
                ).fetchone()
            elif remote_id is not None:
                row = self._conn.execute(
                    "SELECT * FROM sync_mappings WHERE provider_id = ? AND entity_type = ? AND remote_id = ?",
                    (provider_id, entity_type, remote_id),
                ).fetchone()
            else:
                return None
            if not row:
                return None
            return SyncMapping(
                provider_id=row["provider_id"],
                entity_type=row["entity_type"],
                local_id=row["local_id"],
                remote_id=row["remote_id"],
                remote_etag=row["remote_etag"],
                last_synced_at=row["last_synced_at"],
            )

    def get_changes_since(self, since_seq: int = 0, limit: int = 500) -> list[ChangeLogEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM change_log WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (int(since_seq), int(limit)),
            ).fetchall()
            return [
                ChangeLogEntry(
                    seq=int(r["seq"]),
                    entity_type=r["entity_type"],
                    entity_id=r["entity_id"],
                    operation=r["operation"],
                    payload=json.loads(r["payload"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    def latest_change_seq(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM change_log").fetchone()
            return int(row[0]) if row else 0

    # ------------------------------------------------------------------
    # Backup
    # ------------------------------------------------------------------

    def backup_database(self, backup_dir: Optional[Path] = None, keep: int = 7) -> Path:
        target_dir = Path(backup_dir) if backup_dir is not None else get_default_backup_dir()
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(target_dir, 0o700)
        except OSError:
            pass
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        backup_path = target_dir / f"peektabdo_{stamp}.db"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".peektabdo_backup_", suffix=".db", dir=str(target_dir)
        )
        try:
            os.fchmod(fd, 0o600)
            os.close(fd)
            with self._lock:
                dst = sqlite3.connect(tmp_name)
                try:
                    self._conn.backup(dst)
                finally:
                    dst.close()
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, backup_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        backups = sorted(target_dir.glob("peektabdo_*.db"), key=lambda p: p.name, reverse=True)
        for old in backups[max(1, keep) :]:
            try:
                old.unlink()
            except OSError:
                pass
        return backup_path

    # ------------------------------------------------------------------
    # Row hydration helpers
    # ------------------------------------------------------------------

    def _hydrate_task(self, row: sqlite3.Row) -> Task:
        tid = row["id"]
        cl_rows = self._conn.execute(
            "SELECT * FROM checklist_items WHERE task_id = ? ORDER BY position ASC, id ASC",
            (tid,),
        ).fetchall()
        tag_rows = self._conn.execute(
            """
            SELECT tg.* FROM tags tg
            JOIN task_tags tt ON tt.tag_id = tg.id
            WHERE tt.task_id = ?
            ORDER BY tg.name ASC
            """,
            (tid,),
        ).fetchall()
        att_rows = self._conn.execute(
            "SELECT * FROM attachments WHERE task_id = ? ORDER BY created_at ASC",
            (tid,),
        ).fetchall()
        return Task(
            id=row["id"],
            list_id=row["list_id"],
            title=row["title"],
            description=row["description"] or "",
            status=row["status"],
            trashed_reason=row["trashed_reason"],
            priority=int(row["priority"]),
            pinned=bool(row["pinned"]),
            due_at=row["due_at"],
            end_at=row["end_at"],
            all_day=bool(row["all_day"]),
            remind_offset_min=int(row["remind_offset_min"]),
            nag_enabled=bool(row["nag_enabled"]),
            nag_interval_min=int(row["nag_interval_min"]),
            snoozed_until=row["snoozed_until"],
            last_notified_at=row["last_notified_at"],
            rrule=row["rrule"],
            recurrence_mode=row["recurrence_mode"],
            calendar_occurrences=int(row["calendar_occurrences"]),
            is_habit=bool(row["is_habit"]),
            streak_current=int(row["streak_current"]),
            streak_best=int(row["streak_best"]),
            place_id=row["place_id"],
            place_trigger=row["place_trigger"],
            place_armed=bool(row["place_armed"]),
            position=int(row["position"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
            trashed_at=row["trashed_at"],
            sync_version=int(row["sync_version"]),
            checklist=[self._row_to_checklist(r) for r in cl_rows],
            tags=[self._row_to_tag(r) for r in tag_rows],
            attachments=[self._row_to_attachment(r) for r in att_rows],
        )

    @staticmethod
    def _row_to_list(row: sqlite3.Row) -> TaskList:
        return TaskList(
            id=row["id"],
            name=row["name"],
            color=row["color"],
            icon=row["icon"],
            position=int(row["position"]),
            is_default=bool(row["is_default"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_tag(row: sqlite3.Row) -> Tag:
        return Tag(id=row["id"], name=row["name"], color=row["color"], created_at=row["created_at"])

    @staticmethod
    def _row_to_checklist(row: sqlite3.Row) -> ChecklistItem:
        return ChecklistItem(
            id=row["id"],
            task_id=row["task_id"],
            text=row["text"],
            checked=bool(row["checked"]),
            position=int(row["position"]),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_attachment(row: sqlite3.Row) -> Attachment:
        return Attachment(
            id=row["id"],
            task_id=row["task_id"],
            kind=row["kind"],
            label=row["label"],
            target=row["target"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_place(row: sqlite3.Row) -> Place:
        return Place(
            id=row["id"],
            name=row["name"],
            wifi_ssids=json.loads(row["wifi_ssids"] or "[]"),
            wifi_bssids=json.loads(row["wifi_bssids"] or "[]"),
            latitude=row["latitude"],
            longitude=row["longitude"],
            radius_m=int(row["radius_m"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_template(row: sqlite3.Row) -> Template:
        return Template(
            id=row["id"],
            name=row["name"],
            payload=json.loads(row["payload"] or "{}"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
