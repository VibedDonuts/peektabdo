"""Core data models for PeekTabDo."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
import uuid


def new_id() -> str:
    return str(uuid.uuid4())


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


TASK_STATUSES = ("active", "completed", "trashed")
TRASH_REASONS = ("deleted", "completed")
RECURRENCE_MODES = ("calendar", "completion")
PLACE_TRIGGERS = ("enter", "leave", "both")
ATTACHMENT_KINDS = ("file", "url")
PRIORITY_NONE = 0
PRIORITY_LOW = 1
PRIORITY_MEDIUM = 2
PRIORITY_HIGH = 3


@dataclass
class TaskList:
    id: str = field(default_factory=new_id)
    name: str = "Inbox"
    color: str = "#3584e4"
    icon: str = "mail-unread-symbolic"
    position: int = 0
    is_default: bool = False
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskList":
        return cls(
            id=str(data.get("id") or new_id()),
            name=str(data.get("name") or "Inbox"),
            color=str(data.get("color") or "#3584e4"),
            icon=str(data.get("icon") or "mail-unread-symbolic"),
            position=int(data.get("position", 0)),
            is_default=bool(data.get("is_default", False)),
            created_at=str(data.get("created_at") or utc_now_iso()),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )


@dataclass
class Tag:
    id: str = field(default_factory=new_id)
    name: str = ""
    color: str = "#5e5c64"
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Tag":
        return cls(
            id=str(data.get("id") or new_id()),
            name=str(data.get("name") or ""),
            color=str(data.get("color") or "#5e5c64"),
            created_at=str(data.get("created_at") or utc_now_iso()),
        )


@dataclass
class ChecklistItem:
    id: str = field(default_factory=new_id)
    task_id: str = ""
    text: str = ""
    checked: bool = False
    position: int = 0
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChecklistItem":
        return cls(
            id=str(data.get("id") or new_id()),
            task_id=str(data.get("task_id") or ""),
            text=str(data.get("text") or ""),
            checked=bool(data.get("checked", False)),
            position=int(data.get("position", 0)),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )


@dataclass
class Attachment:
    id: str = field(default_factory=new_id)
    task_id: str = ""
    kind: str = "url"  # "file" | "url"
    label: str = ""
    target: str = ""
    created_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Attachment":
        kind = str(data.get("kind") or "url")
        if kind not in ATTACHMENT_KINDS:
            kind = "url"
        return cls(
            id=str(data.get("id") or new_id()),
            task_id=str(data.get("task_id") or ""),
            kind=kind,
            label=str(data.get("label") or ""),
            target=str(data.get("target") or ""),
            created_at=str(data.get("created_at") or utc_now_iso()),
        )


@dataclass
class Place:
    id: str = field(default_factory=new_id)
    name: str = ""
    wifi_ssids: list[str] = field(default_factory=list)
    wifi_bssids: list[str] = field(default_factory=list)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    radius_m: int = 150
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Place":
        return cls(
            id=str(data.get("id") or new_id()),
            name=str(data.get("name") or ""),
            wifi_ssids=[str(s) for s in (data.get("wifi_ssids") or []) if str(s).strip()],
            wifi_bssids=[str(b).upper() for b in (data.get("wifi_bssids") or []) if str(b).strip()],
            latitude=float(data["latitude"]) if data.get("latitude") is not None else None,
            longitude=float(data["longitude"]) if data.get("longitude") is not None else None,
            radius_m=max(10, int(data.get("radius_m", 150))),
            created_at=str(data.get("created_at") or utc_now_iso()),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )


@dataclass
class Task:
    id: str = field(default_factory=new_id)
    list_id: Optional[str] = None
    title: str = ""
    description: str = ""
    status: str = "active"  # active | completed | trashed
    trashed_reason: Optional[str] = None  # deleted | completed | None
    priority: int = 0  # 0..3
    pinned: bool = False
    due_at: Optional[str] = None
    end_at: Optional[str] = None
    all_day: bool = False
    remind_offset_min: int = 0
    nag_enabled: bool = False
    nag_interval_min: int = 10
    snoozed_until: Optional[str] = None
    last_notified_at: Optional[str] = None
    rrule: Optional[str] = None
    recurrence_mode: str = "calendar"  # calendar | completion
    calendar_occurrences: int = 1
    is_habit: bool = False
    streak_current: int = 0
    streak_best: int = 0
    place_id: Optional[str] = None
    place_trigger: str = "enter"  # enter | leave | both
    place_armed: bool = True
    position: int = 0
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    completed_at: Optional[str] = None
    trashed_at: Optional[str] = None
    sync_version: int = 1
    checklist: list[ChecklistItem] = field(default_factory=list)
    tags: list[Tag] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "list_id": self.list_id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "trashed_reason": self.trashed_reason,
            "priority": self.priority,
            "pinned": self.pinned,
            "due_at": self.due_at,
            "end_at": self.end_at,
            "all_day": self.all_day,
            "remind_offset_min": self.remind_offset_min,
            "nag_enabled": self.nag_enabled,
            "nag_interval_min": self.nag_interval_min,
            "snoozed_until": self.snoozed_until,
            "last_notified_at": self.last_notified_at,
            "rrule": self.rrule,
            "recurrence_mode": self.recurrence_mode,
            "calendar_occurrences": self.calendar_occurrences,
            "is_habit": self.is_habit,
            "streak_current": self.streak_current,
            "streak_best": self.streak_best,
            "place_id": self.place_id,
            "place_trigger": self.place_trigger,
            "place_armed": self.place_armed,
            "position": self.position,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
            "trashed_at": self.trashed_at,
            "sync_version": self.sync_version,
            "checklist": [item.to_dict() for item in self.checklist],
            "tags": [tag.to_dict() for tag in self.tags],
            "attachments": [att.to_dict() for att in self.attachments],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        status = str(data.get("status") or "active")
        if status not in TASK_STATUSES:
            status = "active"
        reason = data.get("trashed_reason")
        if reason is not None and reason not in TRASH_REASONS:
            reason = "deleted"
        rec_mode = str(data.get("recurrence_mode") or "calendar")
        if rec_mode not in RECURRENCE_MODES:
            rec_mode = "calendar"
        place_trigger = str(data.get("place_trigger") or "enter")
        if place_trigger not in PLACE_TRIGGERS:
            place_trigger = "enter"
        return cls(
            id=str(data.get("id") or new_id()),
            list_id=data.get("list_id"),
            title=str(data.get("title") or ""),
            description=str(data.get("description") or ""),
            status=status,
            trashed_reason=reason,
            priority=max(0, min(3, int(data.get("priority", 0)))),
            pinned=bool(data.get("pinned", False)),
            due_at=data.get("due_at"),
            end_at=data.get("end_at"),
            all_day=bool(data.get("all_day", False)),
            remind_offset_min=max(0, int(data.get("remind_offset_min", 0))),
            nag_enabled=bool(data.get("nag_enabled", False)),
            nag_interval_min=max(1, int(data.get("nag_interval_min", 10))),
            snoozed_until=data.get("snoozed_until"),
            last_notified_at=data.get("last_notified_at"),
            rrule=data.get("rrule"),
            recurrence_mode=rec_mode,
            calendar_occurrences=max(1, min(30, int(data.get("calendar_occurrences", 1) or 1))),
            is_habit=bool(data.get("is_habit", False)),
            streak_current=max(0, int(data.get("streak_current", 0))),
            streak_best=max(0, int(data.get("streak_best", 0))),
            place_id=data.get("place_id"),
            place_trigger=place_trigger,
            place_armed=bool(data.get("place_armed", True)),
            position=int(data.get("position", 0)),
            created_at=str(data.get("created_at") or utc_now_iso()),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
            completed_at=data.get("completed_at"),
            trashed_at=data.get("trashed_at"),
            sync_version=max(1, int(data.get("sync_version", 1))),
            checklist=[
                ChecklistItem.from_dict(item) if isinstance(item, dict) else item
                for item in (data.get("checklist") or [])
            ],
            tags=[
                Tag.from_dict(tag) if isinstance(tag, dict) else tag
                for tag in (data.get("tags") or [])
            ],
            attachments=[
                Attachment.from_dict(att) if isinstance(att, dict) else att
                for att in (data.get("attachments") or [])
            ],
        )


@dataclass
class Template:
    id: str = field(default_factory=new_id)
    name: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HabitLog:
    id: str = field(default_factory=new_id)
    task_id: str = ""
    occurred_at: str = field(default_factory=utc_now_iso)
    scheduled_for: Optional[str] = None
    skipped: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PomodoroSession:
    id: str = field(default_factory=new_id)
    task_id: Optional[str] = None
    phase: str = "work"
    duration_sec: int = 1500
    completed: bool = False
    started_at: str = field(default_factory=utc_now_iso)
    ended_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SyncMapping:
    provider_id: str
    entity_type: str
    local_id: str
    remote_id: str
    remote_etag: Optional[str] = None
    last_synced_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ChangeLogEntry:
    seq: int
    entity_type: str
    entity_id: str
    operation: str  # create | update | delete
    payload: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedToken:
    start: int
    end: int
    kind: str  # date | time | recurrence | tag | list | place | priority | nag
    label: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedTaskInput:
    title: str
    due_at: Optional[str] = None
    end_at: Optional[str] = None
    all_day: bool = False
    rrule: Optional[str] = None
    recurrence_mode: str = "calendar"
    tags: list[str] = field(default_factory=list)
    list_name: Optional[str] = None
    place_name: Optional[str] = None
    priority: Optional[int] = None
    nag_enabled: bool = False
    tokens: list[ParsedToken] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "due_at": self.due_at,
            "end_at": self.end_at,
            "all_day": self.all_day,
            "rrule": self.rrule,
            "recurrence_mode": self.recurrence_mode,
            "tags": self.tags,
            "list_name": self.list_name,
            "place_name": self.place_name,
            "priority": self.priority,
            "nag_enabled": self.nag_enabled,
            "tokens": [t.to_dict() for t in self.tokens],
        }


@dataclass
class AppEvent:
    event_type: str
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
