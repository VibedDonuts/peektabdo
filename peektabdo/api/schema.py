"""Shared REST API routes and SSE event constants."""

from __future__ import annotations

API_PREFIX = "/v1"

# Event names broadcast over SSE (/v1/events) and internal EventBus
EVENT_TASK_CREATED = "task.created"
EVENT_TASK_UPDATED = "task.updated"
EVENT_TASK_COMPLETED = "task.completed"
EVENT_TASK_DELETED = "task.deleted"
EVENT_TASK_RESTORED = "task.restored"
EVENT_LIST_CHANGED = "list.changed"
EVENT_TAG_CHANGED = "tag.changed"
EVENT_PLACE_CHANGED = "place.changed"
EVENT_PLACE_TRIGGERED = "place.triggered"
EVENT_TEMPLATE_CHANGED = "template.changed"
EVENT_REMINDER_TRIGGERED = "reminder.triggered"
EVENT_POMODORO_CHANGED = "pomodoro.changed"
EVENT_CONFIG_CHANGED = "config.changed"
EVENT_TRASH_EMPTIED = "trash.emptied"
EVENT_UI_TOGGLE = "ui.toggle"
EVENT_UI_OPEN = "ui.open"
EVENT_UI_QUICK_ADD = "ui.quick_add"

ALL_EVENTS = (
    EVENT_TASK_CREATED,
    EVENT_TASK_UPDATED,
    EVENT_TASK_COMPLETED,
    EVENT_TASK_DELETED,
    EVENT_TASK_RESTORED,
    EVENT_LIST_CHANGED,
    EVENT_TAG_CHANGED,
    EVENT_PLACE_CHANGED,
    EVENT_PLACE_TRIGGERED,
    EVENT_TEMPLATE_CHANGED,
    EVENT_REMINDER_TRIGGERED,
    EVENT_POMODORO_CHANGED,
    EVENT_CONFIG_CHANGED,
    EVENT_TRASH_EMPTIED,
    EVENT_UI_TOGGLE,
    EVENT_UI_OPEN,
    EVENT_UI_QUICK_ADD,
)

# Canonical REST endpoint paths
ROUTE_HEALTH = f"{API_PREFIX}/health"
ROUTE_CONFIG = f"{API_PREFIX}/config"
ROUTE_EVENTS = f"{API_PREFIX}/events"
ROUTE_TASKS = f"{API_PREFIX}/tasks"
ROUTE_TASKS_PARSE = f"{API_PREFIX}/tasks/parse"
ROUTE_TASKS_REORDER = f"{API_PREFIX}/tasks/reorder"
ROUTE_TASK = f"{API_PREFIX}/tasks/{{task_id}}"
ROUTE_TASK_COMPLETE = f"{API_PREFIX}/tasks/{{task_id}}/complete"
ROUTE_TASK_UNCHECK = f"{API_PREFIX}/tasks/{{task_id}}/uncheck"
ROUTE_TASK_SKIP = f"{API_PREFIX}/tasks/{{task_id}}/skip"
ROUTE_TASK_SNOOZE = f"{API_PREFIX}/tasks/{{task_id}}/snooze"
ROUTE_TASK_RESTORE = f"{API_PREFIX}/tasks/{{task_id}}/restore"
ROUTE_TASK_CHECKLIST = f"{API_PREFIX}/tasks/{{task_id}}/checklist"
ROUTE_TASK_CHECKLIST_REORDER = f"{API_PREFIX}/tasks/{{task_id}}/checklist/reorder"
ROUTE_CHECKLIST_ITEM = f"{API_PREFIX}/checklist/{{item_id}}"
ROUTE_TASK_ATTACHMENTS = f"{API_PREFIX}/tasks/{{task_id}}/attachments"
ROUTE_ATTACHMENT = f"{API_PREFIX}/attachments/{{attachment_id}}"
ROUTE_TASK_HABITS = f"{API_PREFIX}/tasks/{{task_id}}/habits"
ROUTE_LISTS = f"{API_PREFIX}/lists"
ROUTE_LIST = f"{API_PREFIX}/lists/{{list_id}}"
ROUTE_TAGS = f"{API_PREFIX}/tags"
ROUTE_TAG = f"{API_PREFIX}/tags/{{tag_id}}"
ROUTE_PLACES = f"{API_PREFIX}/places"
ROUTE_PLACES_CURRENT = f"{API_PREFIX}/places/current"
ROUTE_PLACES_KNOWN_WIFI = f"{API_PREFIX}/places/known-wifi"
ROUTE_PLACE = f"{API_PREFIX}/places/{{place_id}}"
ROUTE_TEMPLATES = f"{API_PREFIX}/templates"
ROUTE_TEMPLATE = f"{API_PREFIX}/templates/{{template_id}}"
ROUTE_TEMPLATE_USE = f"{API_PREFIX}/templates/{{template_id}}/use"
ROUTE_TEMPLATE_FROM_TASK = f"{API_PREFIX}/tasks/{{task_id}}/save-template"
ROUTE_TRASH_EMPTY = f"{API_PREFIX}/trash/empty"
ROUTE_POMODORO_STATUS = f"{API_PREFIX}/pomodoro/status"
ROUTE_POMODORO_START = f"{API_PREFIX}/pomodoro/start"
ROUTE_POMODORO_PAUSE = f"{API_PREFIX}/pomodoro/pause"
ROUTE_POMODORO_RESUME = f"{API_PREFIX}/pomodoro/resume"
ROUTE_POMODORO_STOP = f"{API_PREFIX}/pomodoro/stop"
ROUTE_POMODORO_SKIP = f"{API_PREFIX}/pomodoro/skip"
ROUTE_EXPORT = f"{API_PREFIX}/export"
ROUTE_IMPORT = f"{API_PREFIX}/import"
ROUTE_SYNC_PROVIDERS = f"{API_PREFIX}/sync/providers"
ROUTE_CALENDAR_STATUS = f"{API_PREFIX}/calendar/status"
ROUTE_CALENDAR_SYNC = f"{API_PREFIX}/calendar/sync"
ROUTE_UI_TOGGLE = f"{API_PREFIX}/ui/toggle"
ROUTE_UI_OPEN = f"{API_PREFIX}/ui/open"
ROUTE_UI_QUICK_ADD = f"{API_PREFIX}/ui/quick-add"
