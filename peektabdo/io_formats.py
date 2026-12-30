"""JSON, Markdown, and iCalendar (.ics VTODO) import/export formats for PeekTabDo."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from typing import Any, Optional

from dateutil.tz import tzlocal
from icalendar import Calendar, Todo, vRecur

from .db import Database
from .models import Task, utc_now_iso

EXPORT_FORMAT_VERSION = 1
CHECKLIST_PROP = "X-PEEKTABDO-CHECKLIST"
LIST_PROP = "X-PEEKTABDO-LIST"
END_PROP = "X-PEEKTABDO-END"
TRASHED_REASON_PROP = "X-PEEKTABDO-TRASHED-REASON"
RECURRENCE_MODE_PROP = "X-PEEKTABDO-RECURRENCE-MODE"
IS_HABIT_PROP = "X-PEEKTABDO-IS-HABIT"
PINNED_PROP = "X-PEEKTABDO-PINNED"
ALL_DAY_PROP = "X-PEEKTABDO-ALL-DAY"

_PRIORITY_TO_ICAL = {0: 0, 1: 9, 2: 5, 3: 1}


def _ical_priority_to_local(val: Any) -> int:
    if val is None:
        return 0
    try:
        num = int(val)
    except (TypeError, ValueError):
        return 0
    if num <= 0:
        return 0
    if num <= 4:
        return 3
    if num == 5:
        return 2
    return 1


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _extract_categories(raw: Any) -> list[str]:
    if raw is None:
        return []
    result: list[str] = []
    items = raw if isinstance(raw, list) else [raw]
    for item in items:
        cats = getattr(item, "cats", None)
        if cats is not None:
            for c in cats:
                name = str(c).strip().lstrip("#")
                if name:
                    result.append(name)
        else:
            for part in str(item).split(","):
                name = part.strip().lstrip("#")
                if name:
                    result.append(name)
    seen: set[str] = set()
    unique: list[str] = []
    for name in result:
        key = name.lower()
        if key not in seen:
            seen.add(key)
            unique.append(name)
    return unique


# ----------------------------------------------------------------------
# JSON Export / Import
# ----------------------------------------------------------------------


def export_json(db: Database) -> str:
    """Export the full PeekTabDo database to a formatted JSON string."""
    data = {
        "format": "peektabdo-export",
        "version": EXPORT_FORMAT_VERSION,
        "exported_at": utc_now_iso(),
        "lists": [lst.to_dict() for lst in db.list_lists()],
        "tags": [tag.to_dict() for tag in db.list_tags()],
        "places": [place.to_dict() for place in db.list_places()],
        "tasks": [task.to_dict() for task in db.list_tasks(include_trashed=True)],
        "templates": [tpl.to_dict() for tpl in db.list_templates()],
        "habit_logs": [log.to_dict() for log in db.list_habit_logs()],
    }
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def import_json(db: Database, raw_json: str) -> dict[str, int]:
    """Import an PeekTabDo JSON export idempotently, merging by ID or name."""
    payload = json.loads(raw_json)
    if not isinstance(payload, dict):
        raise ValueError("JSON export must be an object")

    counts = {
        "lists": 0,
        "tags": 0,
        "places": 0,
        "tasks": 0,
        "templates": 0,
        "habit_logs": 0,
    }

    list_id_map: dict[str, str] = {}
    default_list = next((lst for lst in db.list_lists() if lst.is_default), None)
    for item in payload.get("lists") or []:
        if not isinstance(item, dict):
            continue
        src_id = str(item.get("id") or "")
        name = str(item.get("name") or "Inbox").strip()
        existing = db.get_list(src_id) if src_id else None
        if existing is None and item.get("is_default") and default_list is not None:
            existing = default_list
        if existing is None:
            existing = db.find_list_by_name(name)
        if existing is not None:
            db.update_list(
                existing.id,
                name=name,
                color=item.get("color", existing.color),
                icon=item.get("icon", existing.icon),
                position=item.get("position", existing.position),
            )
            if src_id:
                list_id_map[src_id] = existing.id
        else:
            created = db.create_list(
                name=name,
                color=str(item.get("color") or "#3584e4"),
                icon=str(item.get("icon") or "view-list-symbolic"),
                list_id=src_id or None,
                position=int(item.get("position", 0)),
                is_default=False,
            )
            if src_id:
                list_id_map[src_id] = created.id
        counts["lists"] += 1

    for item in payload.get("tags") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        db.get_or_create_tag(name, color=str(item.get("color") or "#5e5c64"))
        counts["tags"] += 1

    place_id_map: dict[str, str] = {}
    for item in payload.get("places") or []:
        if not isinstance(item, dict):
            continue
        src_id = str(item.get("id") or "")
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        existing_place = db.get_place(src_id) if src_id else None
        if existing_place is None:
            existing_place = db.find_place_by_name(name)
        if existing_place is not None:
            db.update_place(
                existing_place.id,
                name=name,
                wifi_ssids=item.get("wifi_ssids") or [],
                wifi_bssids=item.get("wifi_bssids") or [],
                latitude=item.get("latitude"),
                longitude=item.get("longitude"),
                radius_m=int(item.get("radius_m", existing_place.radius_m)),
            )
            if src_id:
                place_id_map[src_id] = existing_place.id
        else:
            created_place = db.create_place(
                name=name,
                wifi_ssids=item.get("wifi_ssids") or [],
                wifi_bssids=item.get("wifi_bssids") or [],
                latitude=item.get("latitude"),
                longitude=item.get("longitude"),
                radius_m=int(item.get("radius_m", 150)),
                place_id=src_id or None,
            )
            if src_id:
                place_id_map[src_id] = created_place.id
        counts["places"] += 1

    for item in payload.get("tasks") or []:
        if not isinstance(item, dict):
            continue
        src_id = str(item.get("id") or "")
        raw_list_id = item.get("list_id")
        mapped_list_id = list_id_map.get(str(raw_list_id), raw_list_id) if raw_list_id else None
        if mapped_list_id and not db.get_list(str(mapped_list_id)):
            mapped_list_id = None

        raw_place_id = item.get("place_id")
        mapped_place_id = (
            place_id_map.get(str(raw_place_id), raw_place_id) if raw_place_id else None
        )
        if mapped_place_id and not db.get_place(str(mapped_place_id)):
            mapped_place_id = None

        raw_tags = item.get("tags")
        if isinstance(raw_tags, list):
            tag_names = []
            for t in raw_tags:
                val = t.get("name") if isinstance(t, dict) else t
                cleaned = str(val or "").strip().lstrip("#")
                if cleaned:
                    tag_names.append(cleaned)
        else:
            tag_names = _extract_categories(raw_tags)
        checklist = list(item.get("checklist") or [])
        attachments = list(item.get("attachments") or [])

        existing_task = db.get_task(src_id) if src_id else None
        if existing_task is not None:
            db.update_task(
                existing_task.id,
                list_id=mapped_list_id,
                title=str(item.get("title") or existing_task.title),
                description=str(item.get("description") or ""),
                status=str(item.get("status") or existing_task.status),
                trashed_reason=item.get("trashed_reason"),
                priority=int(item.get("priority", existing_task.priority)),
                pinned=bool(item.get("pinned", existing_task.pinned)),
                due_at=item.get("due_at"),
                end_at=item.get("end_at"),
                all_day=bool(item.get("all_day", False)),
                remind_offset_min=int(item.get("remind_offset_min", 0)),
                nag_enabled=bool(item.get("nag_enabled", False)),
                nag_interval_min=int(item.get("nag_interval_min", 10)),
                rrule=item.get("rrule"),
                recurrence_mode=str(item.get("recurrence_mode") or "calendar"),
                calendar_occurrences=max(1, min(30, int(item.get("calendar_occurrences", 1) or 1))),
                is_habit=bool(item.get("is_habit", False)),
                streak_current=int(item.get("streak_current", 0)),
                streak_best=int(item.get("streak_best", 0)),
                place_id=mapped_place_id,
                place_trigger=str(item.get("place_trigger") or "enter"),
                position=int(item.get("position", existing_task.position)),
                completed_at=item.get("completed_at"),
                trashed_at=item.get("trashed_at"),
                tags=tag_names,
            )
            # Replace checklist items cleanly while preserving IDs and checked state
            for old_ci in existing_task.checklist:
                db.delete_checklist_item(old_ci.id)
            with db._lock:
                now = utc_now_iso()
                for idx, ci in enumerate(checklist):
                    if isinstance(ci, str):
                        text, checked, cid, pos = ci.strip(), False, None, idx
                    else:
                        text = str(ci.get("text") or "").strip()
                        checked = bool(ci.get("checked", False))
                        cid = ci.get("id")
                        pos = int(ci.get("position", idx))
                    if not text:
                        continue
                    from .models import new_id

                    db._conn.execute(
                        """
                        INSERT OR REPLACE INTO checklist_items(id, task_id, text, checked, position, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (str(cid or new_id()), existing_task.id, text, int(checked), pos, now),
                    )
                db._conn.commit()

            existing_att_keys = {(a.kind, a.target) for a in existing_task.attachments}
            for att in attachments:
                if not isinstance(att, dict):
                    continue
                target = str(att.get("target") or "").strip()
                kind = str(att.get("kind") or "url")
                if kind not in ("file", "url") or not target:
                    continue
                if (kind, target) not in existing_att_keys:
                    db.add_attachment(
                        existing_task.id,
                        kind=kind,
                        target=target,
                        label=str(att.get("label") or target),
                    )
        else:
            db.create_task(
                task_id=src_id or None,
                list_id=mapped_list_id,
                title=str(item.get("title") or ""),
                description=str(item.get("description") or ""),
                status=str(item.get("status") or "active"),
                trashed_reason=item.get("trashed_reason"),
                priority=int(item.get("priority", 0)),
                pinned=bool(item.get("pinned", False)),
                due_at=item.get("due_at"),
                end_at=item.get("end_at"),
                all_day=bool(item.get("all_day", False)),
                remind_offset_min=int(item.get("remind_offset_min", 0)),
                nag_enabled=bool(item.get("nag_enabled", False)),
                nag_interval_min=int(item.get("nag_interval_min", 10)),
                rrule=item.get("rrule"),
                recurrence_mode=str(item.get("recurrence_mode") or "calendar"),
                calendar_occurrences=max(1, min(30, int(item.get("calendar_occurrences", 1) or 1))),
                is_habit=bool(item.get("is_habit", False)),
                streak_current=int(item.get("streak_current", 0)),
                streak_best=int(item.get("streak_best", 0)),
                place_id=mapped_place_id,
                place_trigger=str(item.get("place_trigger") or "enter"),
                checklist=checklist,
                tags=tag_names,
                attachments=attachments,
                completed_at=item.get("completed_at"),
                trashed_at=item.get("trashed_at"),
                created_at=item.get("created_at"),
                updated_at=item.get("updated_at"),
            )
        counts["tasks"] += 1

    existing_templates_by_name = {t.name.lower(): t for t in db.list_templates()}
    for item in payload.get("templates") or []:
        if not isinstance(item, dict):
            continue
        tpl_id = str(item.get("id") or "")
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        tpl_payload = dict(item.get("payload") or {})
        raw_lid = tpl_payload.get("list_id")
        if raw_lid and str(raw_lid) in list_id_map:
            tpl_payload["list_id"] = list_id_map[str(raw_lid)]
        existing_tpl = db.get_template(tpl_id) if tpl_id else None
        if existing_tpl is None:
            existing_tpl = existing_templates_by_name.get(name.lower())
        if existing_tpl is not None:
            with db._lock:
                db._conn.execute(
                    "UPDATE templates SET name = ?, payload = ?, updated_at = ? WHERE id = ?",
                    (name, json.dumps(tpl_payload), utc_now_iso(), existing_tpl.id),
                )
                db._conn.commit()
        else:
            with db._lock:
                now = utc_now_iso()
                from .models import new_id

                db._conn.execute(
                    "INSERT INTO templates(id, name, payload, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        tpl_id or new_id(),
                        name,
                        json.dumps(tpl_payload),
                        str(item.get("created_at") or now),
                        str(item.get("updated_at") or now),
                    ),
                )
                db._conn.commit()
        counts["templates"] += 1

    for item in payload.get("habit_logs") or []:
        if not isinstance(item, dict):
            continue
        task_id = str(item.get("task_id") or "")
        if not task_id or db.get_task(task_id) is None:
            continue
        log_id = str(item.get("id") or "")
        if not log_id:
            from .models import new_id

            log_id = new_id()
        with db._lock:
            cur = db._conn.execute(
                """
                INSERT OR IGNORE INTO habit_logs(id, task_id, occurred_at, scheduled_for, skipped)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    log_id,
                    task_id,
                    str(item.get("occurred_at") or utc_now_iso()),
                    item.get("scheduled_for"),
                    int(bool(item.get("skipped", False))),
                ),
            )
            db._conn.commit()
            if cur.rowcount:
                counts["habit_logs"] += 1

    return counts


# ----------------------------------------------------------------------
# Markdown Export
# ----------------------------------------------------------------------


def _format_markdown_task(task: Task) -> list[str]:
    is_done = task.status == "completed" or (
        task.status == "trashed" and task.trashed_reason == "completed"
    )
    box = "x" if is_done else " "
    prio_marker = {3: "!!! ", 2: "!! ", 1: "! "}.get(task.priority, "")
    meta_parts: list[str] = []
    if task.due_at:
        due_str = task.due_at[:10] if task.all_day else task.due_at
        meta_parts.append(f"due: {due_str}")
    if task.rrule:
        meta_parts.append(f"repeat: `{task.rrule}`")
    if task.tags:
        meta_parts.append(" ".join(f"#{t.name}" for t in task.tags))
    if task.status == "trashed":
        reason = task.trashed_reason or "deleted"
        meta_parts.append(f"(trashed: {reason})")

    line = f"- [{box}] {prio_marker}{task.title}"
    if meta_parts:
        line += " — " + " | ".join(meta_parts)

    lines = [line]
    if task.description and task.description.strip():
        for desc_line in task.description.splitlines():
            lines.append(f"  > {desc_line}" if desc_line else "  >")
    for item in task.checklist:
        cbox = "x" if item.checked else " "
        lines.append(f"  - [{cbox}] {item.text}")
    return lines


def export_markdown(db: Database, include_trashed: bool = False) -> str:
    """Export tasks grouped by list as clean Markdown."""
    lists = db.list_lists()
    tasks = db.list_tasks(include_trashed=include_trashed)
    by_list: dict[str, list[Task]] = {}
    trashed: list[Task] = []

    for task in tasks:
        if task.status == "trashed":
            trashed.append(task)
            continue
        lid = task.list_id or "inbox"
        by_list.setdefault(lid, []).append(task)

    out: list[str] = ["# PeekTabDo", ""]
    known_ids = {lst.id for lst in lists}

    for lst in lists:
        group = by_list.get(lst.id, [])
        if not group:
            continue
        out.append(f"## {lst.name}")
        out.append("")
        for task in group:
            out.extend(_format_markdown_task(task))
        out.append("")

    for lid, group in by_list.items():
        if lid in known_ids or not group:
            continue
        out.append("## Other")
        out.append("")
        for task in group:
            out.extend(_format_markdown_task(task))
        out.append("")

    if include_trashed and trashed:
        out.append("## Trash")
        out.append("")
        for task in trashed:
            out.extend(_format_markdown_task(task))
        out.append("")

    return "\n".join(out).rstrip() + "\n"


# ----------------------------------------------------------------------
# iCalendar (.ics VTODO) Export / Import
# ----------------------------------------------------------------------


def export_ics(db: Database, include_trashed: bool = False) -> str:
    """Export tasks as an RFC 5545 iCalendar containing VTODO components."""
    cal = Calendar()
    cal.add("prodid", "-//AtomicDonuts//PeekTabDo//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")

    list_names = {lst.id: lst.name for lst in db.list_lists()}
    tasks = db.list_tasks(include_trashed=include_trashed)

    for task in tasks:
        todo = Todo()
        todo.add("uid", task.id)
        todo.add("summary", task.title)
        if task.description:
            todo.add("description", task.description)

        if task.due_at:
            dt = _parse_iso_dt(task.due_at)
            if dt is not None:
                todo.add("due", dt.date() if task.all_day else dt)

        if task.end_at:
            todo.add(END_PROP, task.end_at)

        if task.all_day:
            todo.add(ALL_DAY_PROP, "1")

        if task.rrule:
            rule_str = task.rrule.strip()
            if rule_str.upper().startswith("RRULE:"):
                rule_str = rule_str[6:]
            todo.add("rrule", vRecur.from_ical(rule_str))
            todo.add(RECURRENCE_MODE_PROP, task.recurrence_mode)

        ical_prio = _PRIORITY_TO_ICAL.get(task.priority, 0)
        if ical_prio > 0:
            todo.add("priority", ical_prio)

        if task.tags:
            todo.add("categories", [t.name for t in task.tags])

        if task.status == "completed" or (
            task.status == "trashed" and task.trashed_reason == "completed"
        ):
            todo.add("status", "COMPLETED")
        elif task.status == "trashed":
            todo.add("status", "CANCELLED")
        else:
            todo.add("status", "NEEDS-ACTION")

        if task.status == "trashed" and task.trashed_reason:
            todo.add(TRASHED_REASON_PROP, task.trashed_reason)

        if task.completed_at:
            cdt = _parse_iso_dt(task.completed_at)
            if cdt is not None:
                todo.add("completed", cdt)

        created_dt = _parse_iso_dt(task.created_at)
        if created_dt is not None:
            todo.add("created", created_dt)

        updated_dt = _parse_iso_dt(task.updated_at)
        if updated_dt is not None:
            todo.add("last-modified", updated_dt)

        if task.list_id and task.list_id in list_names:
            todo.add(LIST_PROP, list_names[task.list_id])

        if task.is_habit:
            todo.add(IS_HABIT_PROP, "1")

        if task.pinned:
            todo.add(PINNED_PROP, "1")

        if task.checklist:
            checklist_data = [
                {
                    "id": item.id,
                    "text": item.text,
                    "checked": item.checked,
                    "position": item.position,
                }
                for item in task.checklist
            ]
            todo.add(CHECKLIST_PROP, json.dumps(checklist_data, ensure_ascii=False))

        cal.add_component(todo)

    return cal.to_ical().decode("utf-8")


def _get_ics_prop(component: Any, prop_name: str) -> Any:
    """Read an X-PEEKTABDO-* property, falling back to legacy X-EDGE-TODO-* on import."""
    val = component.get(prop_name)
    if val is not None:
        return val
    if prop_name.startswith("X-PEEKTABDO-"):
        return component.get("X-EDGE-TODO-" + prop_name[len("X-PEEKTABDO-") :])
    return None


def import_ics(db: Database, raw_ics: str) -> dict[str, int]:
    """Import VTODO components from an iCalendar (.ics) string into PeekTabDo."""
    cal = Calendar.from_ical(raw_ics)
    counts = {"tasks": 0, "created": 0, "updated": 0, "lists": 0, "skipped": 0}

    for component in cal.walk("VTODO"):
        title = str(component.get("SUMMARY") or "").strip()
        if not title:
            counts["skipped"] += 1
            continue

        uid = str(component.get("UID") or "").strip() or None
        description = str(component.get("DESCRIPTION") or "")
        priority = _ical_priority_to_local(component.get("PRIORITY"))
        tags = _extract_categories(component.get("CATEGORIES"))

        due_at: Optional[str] = None
        all_day = str(_get_ics_prop(component, ALL_DAY_PROP) or "") == "1"
        due_prop = component.get("DUE")
        if due_prop is not None:
            due_val = due_prop.dt
            if isinstance(due_val, datetime):
                if due_val.tzinfo is None:
                    due_val = due_val.replace(tzinfo=timezone.utc)
                due_at = due_val.replace(microsecond=0).isoformat()
            elif isinstance(due_val, date):
                all_day = True
                due_at = datetime(due_val.year, due_val.month, due_val.day, tzinfo=tzlocal()).isoformat()

        end_prop = _get_ics_prop(component, END_PROP)
        end_at = str(end_prop) if end_prop else None

        rrule: Optional[str] = None
        rrule_prop = component.get("RRULE")
        if rrule_prop is not None:
            if isinstance(rrule_prop, list):
                rrule_prop = rrule_prop[0]
            raw_rule = rrule_prop.to_ical().decode("utf-8").strip()
            if raw_rule:
                rrule = raw_rule if raw_rule.upper().startswith("RRULE:") else f"RRULE:{raw_rule}"

        recurrence_mode = str(_get_ics_prop(component, RECURRENCE_MODE_PROP) or "calendar")
        if recurrence_mode not in ("calendar", "completion"):
            recurrence_mode = "calendar"

        raw_status = str(component.get("STATUS") or "NEEDS-ACTION").upper()
        trashed_reason_prop = _get_ics_prop(component, TRASHED_REASON_PROP)
        trashed_reason: Optional[str] = str(trashed_reason_prop) if trashed_reason_prop else None
        if raw_status == "COMPLETED":
            if trashed_reason == "completed":
                status = "trashed"
            else:
                status = "completed"
                trashed_reason = None
        elif raw_status == "CANCELLED":
            status = "trashed"
            trashed_reason = trashed_reason or "deleted"
        else:
            status = "active"
            trashed_reason = None

        completed_at: Optional[str] = None
        comp_prop = component.get("COMPLETED")
        if comp_prop is not None:
            cv = comp_prop.dt
            if isinstance(cv, datetime):
                if cv.tzinfo is None:
                    cv = cv.replace(tzinfo=timezone.utc)
                completed_at = cv.replace(microsecond=0).isoformat()

        created_at: Optional[str] = None
        cr_prop = component.get("CREATED")
        if cr_prop is not None:
            crv = cr_prop.dt
            if isinstance(crv, datetime):
                if crv.tzinfo is None:
                    crv = crv.replace(tzinfo=timezone.utc)
                created_at = crv.replace(microsecond=0).isoformat()

        updated_at: Optional[str] = None
        lm_prop = component.get("LAST-MODIFIED")
        if lm_prop is not None:
            lmv = lm_prop.dt
            if isinstance(lmv, datetime):
                if lmv.tzinfo is None:
                    lmv = lmv.replace(tzinfo=timezone.utc)
                updated_at = lmv.replace(microsecond=0).isoformat()

        is_habit = str(_get_ics_prop(component, IS_HABIT_PROP) or "") == "1"
        pinned = str(_get_ics_prop(component, PINNED_PROP) or "") == "1"

        list_id: Optional[str] = None
        list_name_prop = _get_ics_prop(component, LIST_PROP)
        if list_name_prop is not None:
            lname = str(list_name_prop).strip()
            if lname:
                existing_list = db.find_list_by_name(lname)
                if existing_list is None:
                    existing_list = db.create_list(lname)
                    counts["lists"] += 1
                list_id = existing_list.id

        checklist: list[dict[str, Any]] = []
        checklist_prop = _get_ics_prop(component, CHECKLIST_PROP)
        if checklist_prop is not None:
            try:
                parsed_cl = json.loads(str(checklist_prop))
                if isinstance(parsed_cl, list):
                    checklist = [
                        item for item in parsed_cl if isinstance(item, dict) and str(item.get("text") or "").strip()
                    ]
            except (json.JSONDecodeError, TypeError):
                checklist = []

        existing_task = db.get_task(uid) if uid else None
        if existing_task is not None:
            db.update_task(
                existing_task.id,
                list_id=list_id if list_id is not None else existing_task.list_id,
                title=title,
                description=description,
                status=status,
                trashed_reason=trashed_reason,
                priority=priority,
                pinned=pinned,
                due_at=due_at,
                end_at=end_at,
                all_day=all_day,
                rrule=rrule,
                recurrence_mode=recurrence_mode,
                is_habit=is_habit,
                completed_at=completed_at,
                tags=tags,
            )
            if checklist_prop is not None:
                for old_ci in existing_task.checklist:
                    db.delete_checklist_item(old_ci.id)
                with db._lock:
                    now = utc_now_iso()
                    from .models import new_id

                    for idx, ci in enumerate(checklist):
                        db._conn.execute(
                            """
                            INSERT OR REPLACE INTO checklist_items(id, task_id, text, checked, position, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (
                                str(ci.get("id") or new_id()),
                                existing_task.id,
                                str(ci["text"]).strip(),
                                int(bool(ci.get("checked", False))),
                                int(ci.get("position", idx)),
                                now,
                            ),
                        )
                    db._conn.commit()
            counts["updated"] += 1
        else:
            db.create_task(
                task_id=uid,
                list_id=list_id,
                title=title,
                description=description,
                status=status,
                trashed_reason=trashed_reason,
                priority=priority,
                pinned=pinned,
                due_at=due_at,
                end_at=end_at,
                all_day=all_day,
                rrule=rrule,
                recurrence_mode=recurrence_mode,
                is_habit=is_habit,
                checklist=checklist,
                tags=tags,
                completed_at=completed_at,
                created_at=created_at,
                updated_at=updated_at,
            )
            counts["created"] += 1
        counts["tasks"] += 1

    return counts
