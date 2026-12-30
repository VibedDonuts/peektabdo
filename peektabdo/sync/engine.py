"""Synchronization engine managing providers, conflict resolution, and echo suppression."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..config import atomic_write_text
from ..db import Database
from ..models import ChangeLogEntry, SyncMapping, new_id, utc_now_iso
from .base import ConflictStrategy, RemoteItem, SyncProvider, SyncResult

_ENTITY_ORDER = {"list": 0, "place": 1, "tag": 2, "task": 3}


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    val = str(ts).strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _normalize_tag_names(tags: Any) -> list[str]:
    names: list[str] = []
    if not tags:
        return names
    for item in tags:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip().lstrip("#")
        else:
            name = str(item).strip().lstrip("#")
        if name:
            names.append(name)
    return names


def _normalize_checklist(checklist: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not checklist:
        return items
    for idx, item in enumerate(checklist):
        if isinstance(item, str):
            text = item.strip()
            if text:
                items.append({"id": new_id(), "text": text, "checked": False, "position": idx})
        elif isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            if text:
                items.append(
                    {
                        "id": str(item.get("id") or new_id()),
                        "text": text,
                        "checked": bool(item.get("checked", False)),
                        "position": int(item.get("position", idx)),
                    }
                )
    return items


def _normalize_attachments(attachments: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not attachments:
        return items
    for item in attachments:
        if isinstance(item, dict):
            target = str(item.get("target") or "").strip()
            if not target:
                continue
            kind = str(item.get("kind") or "url")
            if kind not in ("file", "url"):
                kind = "url"
            items.append(
                {
                    "id": str(item.get("id") or new_id()),
                    "kind": kind,
                    "label": str(item.get("label") or target),
                    "target": target,
                }
            )
    return items


def _task_signature(data: dict[str, Any]) -> dict[str, Any]:
    checklist = _normalize_checklist(data.get("checklist"))
    tags = sorted(t.lower() for t in _normalize_tag_names(data.get("tags")))
    attachments = sorted(
        (a["kind"], a["target"], a["label"]) for a in _normalize_attachments(data.get("attachments"))
    )
    return {
        "list_id": data.get("list_id"),
        "title": str(data.get("title") or "").strip(),
        "description": str(data.get("description") or ""),
        "status": str(data.get("status") or "active"),
        "trashed_reason": data.get("trashed_reason"),
        "priority": int(data.get("priority", 0)),
        "pinned": bool(data.get("pinned", False)),
        "due_at": data.get("due_at"),
        "end_at": data.get("end_at"),
        "all_day": bool(data.get("all_day", False)),
        "remind_offset_min": int(data.get("remind_offset_min", 0)),
        "nag_enabled": bool(data.get("nag_enabled", False)),
        "nag_interval_min": int(data.get("nag_interval_min", 10)),
        "rrule": data.get("rrule"),
        "recurrence_mode": str(data.get("recurrence_mode") or "calendar"),
        "calendar_occurrences": int(data.get("calendar_occurrences", 1) or 1),
        "is_habit": bool(data.get("is_habit", False)),
        "streak_current": int(data.get("streak_current", 0)),
        "streak_best": int(data.get("streak_best", 0)),
        "place_id": data.get("place_id"),
        "place_trigger": str(data.get("place_trigger") or "enter"),
        "place_armed": bool(data.get("place_armed", True)),
        "snoozed_until": data.get("snoozed_until"),
        "position": int(data.get("position", 0)),
        "completed_at": data.get("completed_at"),
        "trashed_at": data.get("trashed_at"),
        # Note: last_notified_at is intentionally treated as local ephemeral state.
        "checklist": [(c["text"], c["checked"], c["position"]) for c in checklist],
        "tags": tags,
        "attachments": attachments,
    }


def _list_signature(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(data.get("name") or "").strip(),
        "color": str(data.get("color") or "#3584e4"),
        "icon": str(data.get("icon") or "mail-unread-symbolic"),
        "position": int(data.get("position", 0)),
    }


def _place_signature(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(data.get("name") or "").strip(),
        "wifi_ssids": list(data.get("wifi_ssids") or []),
        "wifi_bssids": [str(b).upper() for b in (data.get("wifi_bssids") or [])],
        "latitude": data.get("latitude"),
        "longitude": data.get("longitude"),
        "radius_m": int(data.get("radius_m", 150)),
    }


class SyncEngine:
    """Orchestrates bidirectional sync across registered SyncProvider plugins."""

    def __init__(
        self,
        db: Database,
        conflict_strategy: ConflictStrategy = ConflictStrategy.LAST_WRITE_WINS,
        state_path: Optional[Path] = None,
    ) -> None:
        self.db = db
        self.conflict_strategy = conflict_strategy
        self.state_path = Path(state_path) if state_path is not None else None
        self._providers: dict[str, SyncProvider] = {}
        self._state: dict[str, dict[str, Any]] = {}
        self._load_state()

    def _load_state(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._state = raw
        except (OSError, json.JSONDecodeError):
            self._state = {}

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        atomic_write_text(self.state_path, json.dumps(self._state, indent=2) + "\n", mode=0o600)

    def _provider_state(self, provider_id: str) -> dict[str, Any]:
        return self._state.setdefault(
            provider_id,
            {
                "cursor": None,
                "last_pushed_seq": 0,
                "last_synced_at": None,
                "suppressed_seqs": [],
            },
        )

    def register_provider(self, provider: SyncProvider) -> None:
        self._providers[provider.provider_id] = provider
        self._provider_state(provider.provider_id)

    def unregister_provider(self, provider_id: str) -> bool:
        return self._providers.pop(provider_id, None) is not None

    def get_provider(self, provider_id: str) -> Optional[SyncProvider]:
        return self._providers.get(provider_id)

    def list_providers(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for pid, provider in sorted(self._providers.items()):
            st = self._provider_state(pid)
            result.append(
                {
                    "provider_id": pid,
                    "display_name": provider.display_name,
                    "capabilities": dict(provider.capabilities),
                    "cursor": st.get("cursor"),
                    "last_pushed_seq": int(st.get("last_pushed_seq", 0)),
                    "last_synced_at": st.get("last_synced_at"),
                }
            )
        return result

    def sync_provider(self, provider_id: str) -> SyncResult:
        """Pull remote changes, resolve conflicts, push local changes, and update mappings."""
        provider = self._providers.get(provider_id)
        if provider is None:
            raise KeyError(f"Sync provider '{provider_id}' is not registered")

        state = self._provider_state(provider_id)
        synced_at = utc_now_iso()
        errors: list[str] = []
        pulled = 0
        pushed = 0
        conflicts = 0
        cursor = state.get("cursor")

        if not provider.authenticate():
            return SyncResult(
                provider_id=provider_id,
                pulled=0,
                pushed=0,
                conflicts=0,
                errors=[f"Authentication failed for provider '{provider_id}'"],
                cursor=cursor,
                synced_at=synced_at,
            )

        last_pushed_seq = int(state.get("last_pushed_seq", 0))
        suppressed_seqs: set[int] = set(int(s) for s in state.get("suppressed_seqs", []))
        pre_pull_changes = self._collect_pending_changes(last_pushed_seq, suppressed_seqs)
        pending_local_keys: set[tuple[str, str]] = {
            (c.entity_type, c.entity_id) for c in pre_pull_changes
        }
        max_pre_pull_seq = max((c.seq for c in pre_pull_changes), default=last_pushed_seq)

        # Pull phase
        pulled_winning_remote_keys: set[tuple[str, str]] = set()
        force_push_keys: set[tuple[str, str]] = set()
        newly_suppressed_seqs: set[int] = set()
        pull_succeeded = False

        try:
            pull_result = provider.pull(cursor)
            pull_succeeded = True
            cursor = pull_result.next_cursor
            ordered_items = sorted(
                pull_result.items,
                key=lambda item: _ENTITY_ORDER.get(item.entity_type, 99),
            )
            for item in ordered_items:
                seq_before = self.db.latest_change_seq()
                dup_keys_for_item: set[tuple[str, str]] = set()
                applied_key: Optional[tuple[str, str]] = None
                try:
                    did_pull, did_conflict, local_id, won_remote, should_push_local, extra_push = (
                        self._apply_remote_item(
                            provider_id=provider_id,
                            item=item,
                            pending_local_keys=pending_local_keys,
                            synced_at=synced_at,
                        )
                    )
                    if local_id:
                        applied_key = (item.entity_type, local_id)
                    if did_conflict:
                        conflicts += 1
                    if did_pull:
                        pulled += 1
                    if won_remote and local_id:
                        pulled_winning_remote_keys.add((item.entity_type, local_id))
                    if should_push_local and local_id:
                        force_push_keys.add((item.entity_type, local_id))
                    for extra_id in extra_push:
                        force_push_keys.add((item.entity_type, extra_id))
                        dup_keys_for_item.add((item.entity_type, extra_id))
                except Exception as exc:
                    errors.append(f"pull {item.entity_type}:{item.remote_id}: {exc}")
                finally:
                    seq_after = self.db.latest_change_seq()
                    if seq_after > seq_before:
                        for entry in self.db.get_changes_since(
                            seq_before, limit=max(100, seq_after - seq_before + 1)
                        ):
                            key = (entry.entity_type, entry.entity_id)
                            if key in dup_keys_for_item:
                                continue
                            if applied_key is not None and key == applied_key:
                                newly_suppressed_seqs.add(entry.seq)
        except Exception as exc:
            errors.append(f"pull failed: {exc}")

        suppressed_seqs.update(newly_suppressed_seqs)

        # Freeze the push snapshot sequence before collecting pending changes so any
        # concurrent local write committed after this point stays unsynced for next run.
        snapshot_seq = self.db.latest_change_seq()
        all_pending = self._collect_pending_changes(
            last_pushed_seq, suppressed_seqs, max_seq=snapshot_seq
        )
        # Keep only the latest entry per (entity_type, entity_id)
        coalesced: dict[tuple[str, str], ChangeLogEntry] = {}
        for entry in all_pending:
            key = (entry.entity_type, entry.entity_id)
            if key in pulled_winning_remote_keys:
                continue
            coalesced[key] = entry

        # Ensure conflict winners on the local side are pushed even if they had no pending change
        for entity_type, local_id in force_push_keys:
            key = (entity_type, local_id)
            if key in coalesced or key in pulled_winning_remote_keys:
                continue
            synthetic = self._make_synthetic_entry(entity_type, local_id)
            if synthetic is not None:
                coalesced[key] = synthetic

        # Push in dependency order (lists/places/tags before tasks)
        to_push = sorted(
            coalesced.values(),
            key=lambda e: (_ENTITY_ORDER.get(e.entity_type, 99), e.seq),
        )

        # High-water mark never advances past the snapshot actually inspected for push.
        observed_max_seq = max(max_pre_pull_seq, snapshot_seq)
        # Only suppress seqs that originated from remote pull writes (not new duplicate copies)
        push_had_errors = False
        mapped_keys: set[tuple[str, str]] = set()
        if to_push:
            try:
                push_result = provider.push(to_push)
                pushed = push_result.pushed
                errors.extend(push_result.errors)
                for entity_type, local_id, remote_id, etag in push_result.mappings:
                    mapped_keys.add((entity_type, local_id))
                    self.db.upsert_sync_mapping(
                        SyncMapping(
                            provider_id=provider_id,
                            entity_type=entity_type,
                            local_id=local_id,
                            remote_id=remote_id,
                            remote_etag=etag,
                            last_synced_at=synced_at,
                        )
                    )
                if push_result.errors:
                    push_had_errors = True
            except Exception as exc:
                errors.append(f"push failed: {exc}")
                push_had_errors = True

        if pull_succeeded:
            state["cursor"] = cursor
        if not push_had_errors:
            state["last_pushed_seq"] = max(last_pushed_seq, observed_max_seq)
            state["suppressed_seqs"] = []
        else:
            failed_seqs = [
                e.seq
                for e in to_push
                if (e.entity_type, e.entity_id) not in mapped_keys and e.seq > last_pushed_seq
            ]
            if failed_seqs:
                new_last_seq = max(last_pushed_seq, min(failed_seqs) - 1)
            else:
                new_last_seq = last_pushed_seq
            new_suppressed = {s for s in suppressed_seqs if s > new_last_seq}
            for e in to_push:
                if (e.entity_type, e.entity_id) in mapped_keys and e.seq > new_last_seq:
                    new_suppressed.add(e.seq)
            state["last_pushed_seq"] = new_last_seq
            state["suppressed_seqs"] = sorted(new_suppressed)
        state["last_synced_at"] = synced_at
        self._save_state()

        return SyncResult(
            provider_id=provider_id,
            pulled=pulled,
            pushed=pushed,
            conflicts=conflicts,
            errors=errors,
            cursor=state.get("cursor"),
            synced_at=synced_at,
        )

    def _collect_pending_changes(
        self,
        since_seq: int,
        suppressed_seqs: set[int],
        max_seq: Optional[int] = None,
    ) -> list[ChangeLogEntry]:
        entries: list[ChangeLogEntry] = []
        cursor = since_seq
        while True:
            batch = self.db.get_changes_since(cursor, limit=500)
            if not batch:
                break
            for entry in batch:
                if max_seq is not None and entry.seq > max_seq:
                    return entries
                cursor = entry.seq
                if entry.seq in suppressed_seqs:
                    continue
                entries.append(entry)
            if len(batch) < 500:
                break
        return entries

    def _make_synthetic_entry(
        self, entity_type: str, local_id: str
    ) -> Optional[ChangeLogEntry]:
        seq = self.db.latest_change_seq()
        if entity_type == "task":
            task = self.db.get_task(local_id)
            if not task:
                return None
            return ChangeLogEntry(
                seq=seq,
                entity_type="task",
                entity_id=local_id,
                operation="update",
                payload=task.to_dict(),
                created_at=task.updated_at,
            )
        if entity_type == "list":
            tlist = self.db.get_list(local_id)
            if not tlist:
                return None
            return ChangeLogEntry(
                seq=seq,
                entity_type="list",
                entity_id=local_id,
                operation="update",
                payload=tlist.to_dict(),
                created_at=tlist.updated_at,
            )
        if entity_type == "place":
            place = self.db.get_place(local_id)
            if not place:
                return None
            return ChangeLogEntry(
                seq=seq,
                entity_type="place",
                entity_id=local_id,
                operation="update",
                payload=place.to_dict(),
                created_at=place.updated_at,
            )
        return None

    def _apply_remote_item(
        self,
        provider_id: str,
        item: RemoteItem,
        pending_local_keys: set[tuple[str, str]],
        synced_at: str,
    ) -> tuple[bool, bool, Optional[str], bool, bool, list[str]]:
        """Apply a single RemoteItem.

        Returns (pulled, conflicted, local_id, won_remote, should_push_local, extra_push_ids).
        """
        etype = item.entity_type
        if etype not in ("task", "list", "place", "tag"):
            return (False, False, None, False, False, [])

        mapping = self.db.get_sync_mapping(provider_id, etype, remote_id=item.remote_id)
        local_id = mapping.local_id if mapping else str(item.payload.get("id") or item.remote_id)
        local_entity = self._get_local_entity(etype, local_id)
        has_local_change = (etype, local_id) in pending_local_keys

        # If remote etag is unchanged since last sync, there is nothing to pull and no conflict.
        if (
            mapping is not None
            and item.operation == "upsert"
            and item.etag is not None
            and mapping.remote_etag == item.etag
        ):
            return (False, False, local_id, not has_local_change, False, [])

        # Remote delete
        if item.operation == "delete":
            if local_entity is None:
                return (False, False, local_id, True, False, [])
            if mapping is None or has_local_change:
                winner = self._resolve_conflict(
                    local_updated_at=getattr(local_entity, "updated_at", None),
                    remote_updated_at=item.updated_at,
                )
                if winner == "local":
                    return (False, True, local_id, False, True, [])
                if winner == "duplicate":
                    dup_id = self._duplicate_local_entity(etype, local_entity)
                    return (False, True, local_id, False, True, [dup_id] if dup_id else [])
                self._delete_local_entity(etype, local_id)
                return (True, True, local_id, True, False, [])
            self._delete_local_entity(etype, local_id)
            return (True, False, local_id, True, False, [])

        # Remote upsert, no local copy yet
        if local_entity is None:
            created_id = self._create_local_entity(provider_id, etype, local_id, item)
            self.db.upsert_sync_mapping(
                SyncMapping(
                    provider_id=provider_id,
                    entity_type=etype,
                    local_id=created_id,
                    remote_id=item.remote_id,
                    remote_etag=item.etag,
                    last_synced_at=synced_at,
                )
            )
            return (True, False, created_id, True, False, [])

        # Both exist: check if payload is already identical
        if self._entities_equal(etype, local_entity, item.payload, provider_id=provider_id):
            self.db.upsert_sync_mapping(
                SyncMapping(
                    provider_id=provider_id,
                    entity_type=etype,
                    local_id=local_id,
                    remote_id=item.remote_id,
                    remote_etag=item.etag,
                    last_synced_at=synced_at,
                )
            )
            return (False, False, local_id, True, False, [])

        # Fast-forward if previously synced and local wasn't modified
        if mapping is not None and not has_local_change:
            self._update_local_entity(provider_id, etype, local_id, item)
            self.db.upsert_sync_mapping(
                SyncMapping(
                    provider_id=provider_id,
                    entity_type=etype,
                    local_id=local_id,
                    remote_id=item.remote_id,
                    remote_etag=item.etag,
                    last_synced_at=synced_at,
                )
            )
            return (True, False, local_id, True, False, [])

        # True conflict!
        winner = self._resolve_conflict(
            local_updated_at=getattr(local_entity, "updated_at", None),
            remote_updated_at=item.updated_at,
        )
        if winner == "local":
            self.db.upsert_sync_mapping(
                SyncMapping(
                    provider_id=provider_id,
                    entity_type=etype,
                    local_id=local_id,
                    remote_id=item.remote_id,
                    remote_etag=item.etag,
                    last_synced_at=synced_at,
                )
            )
            return (False, True, local_id, False, True, [])

        if winner == "duplicate":
            dup_id = self._duplicate_local_entity(etype, local_entity)
            self._update_local_entity(provider_id, etype, local_id, item)
            self.db.upsert_sync_mapping(
                SyncMapping(
                    provider_id=provider_id,
                    entity_type=etype,
                    local_id=local_id,
                    remote_id=item.remote_id,
                    remote_etag=item.etag,
                    last_synced_at=synced_at,
                )
            )
            return (True, True, local_id, True, False, [dup_id] if dup_id else [])

        # winner == "remote"
        self._update_local_entity(provider_id, etype, local_id, item)
        self.db.upsert_sync_mapping(
            SyncMapping(
                provider_id=provider_id,
                entity_type=etype,
                local_id=local_id,
                remote_id=item.remote_id,
                remote_etag=item.etag,
                last_synced_at=synced_at,
            )
        )
        return (True, True, local_id, True, False, [])

    def _resolve_conflict(
        self,
        local_updated_at: Optional[str],
        remote_updated_at: Optional[str],
    ) -> str:
        """Return 'local', 'remote', or 'duplicate'."""
        if self.conflict_strategy == ConflictStrategy.LOCAL_WINS:
            return "local"
        if self.conflict_strategy == ConflictStrategy.REMOTE_WINS:
            return "remote"
        if self.conflict_strategy == ConflictStrategy.DUPLICATE:
            return "duplicate"
        # LAST_WRITE_WINS
        local_dt = _parse_iso(local_updated_at)
        remote_dt = _parse_iso(remote_updated_at)
        if local_dt and remote_dt:
            return "local" if local_dt > remote_dt else "remote"
        if local_dt and not remote_dt:
            return "local"
        return "remote"

    def _get_local_entity(self, etype: str, local_id: str) -> Any:
        if etype == "task":
            return self.db.get_task(local_id)
        if etype == "list":
            return self.db.get_list(local_id)
        if etype == "place":
            return self.db.get_place(local_id)
        if etype == "tag":
            for tag in self.db.list_tags():
                if tag.id == local_id:
                    return tag
            return None
        return None

    def _entities_equal(
        self,
        etype: str,
        local_entity: Any,
        payload: dict[str, Any],
        provider_id: str = "",
    ) -> bool:
        if etype == "task":
            local_dict = local_entity.to_dict()
            remote_dict = dict(payload)
            if "list_id" in remote_dict and provider_id:
                remote_dict["list_id"] = self._resolve_list_id(provider_id, remote_dict.get("list_id"))
            elif "list_id" not in remote_dict:
                local_dict["list_id"] = None
                remote_dict["list_id"] = None
            return _task_signature(local_dict) == _task_signature(remote_dict)
        if etype == "list":
            return _list_signature(local_entity.to_dict()) == _list_signature(payload)
        if etype == "place":
            return _place_signature(local_entity.to_dict()) == _place_signature(payload)
        if etype == "tag":
            return str(local_entity.name).strip().lower() == str(payload.get("name") or "").strip().lower()
        return False

    def _resolve_list_id(self, provider_id: str, remote_list_id: Optional[str]) -> Optional[str]:
        if not remote_list_id:
            return None
        mapping = self.db.get_sync_mapping(provider_id, "list", remote_id=str(remote_list_id))
        if mapping and self.db.get_list(mapping.local_id):
            return mapping.local_id
        if self.db.get_list(str(remote_list_id)):
            return str(remote_list_id)
        return None

    def _resolve_place_id(self, provider_id: str, remote_place_id: Optional[str]) -> Optional[str]:
        if not remote_place_id:
            return None
        mapping = self.db.get_sync_mapping(provider_id, "place", remote_id=str(remote_place_id))
        if mapping and self.db.get_place(mapping.local_id):
            return mapping.local_id
        if self.db.get_place(str(remote_place_id)):
            return str(remote_place_id)
        return None

    def _set_entity_timestamp(self, table: str, entity_id: str, updated_at: str) -> None:
        if table not in ("tasks", "lists", "places"):
            return
        with self.db._lock:
            self.db._conn.execute(
                f"UPDATE {table} SET updated_at = ? WHERE id = ?",
                (updated_at, entity_id),
            )
            self.db._conn.commit()

    def _create_local_entity(
        self, provider_id: str, etype: str, local_id: str, item: RemoteItem
    ) -> str:
        p = item.payload
        ts = str(p.get("updated_at") or item.updated_at or utc_now_iso())
        if etype == "list":
            existing_by_name = self.db.find_list_by_name(str(p.get("name") or ""))
            if existing_by_name and bool(p.get("is_default", False)):
                return existing_by_name.id
            created = self.db.create_list(
                name=str(p.get("name") or "Synced List"),
                color=str(p.get("color") or "#3584e4"),
                icon=str(p.get("icon") or "view-list-symbolic"),
                list_id=local_id,
                position=int(p.get("position", 0)),
                is_default=False,
            )
            self._set_entity_timestamp("lists", created.id, ts)
            return created.id
        if etype == "place":
            created = self.db.create_place(
                name=str(p.get("name") or "Synced Place"),
                wifi_ssids=list(p.get("wifi_ssids") or []),
                wifi_bssids=list(p.get("wifi_bssids") or []),
                latitude=p.get("latitude"),
                longitude=p.get("longitude"),
                radius_m=int(p.get("radius_m", 150)),
                place_id=local_id,
            )
            self._set_entity_timestamp("places", created.id, ts)
            return created.id
        if etype == "tag":
            tag = self.db.get_or_create_tag(
                name=str(p.get("name") or "tag"),
                color=str(p.get("color") or "#5e5c64"),
            )
            return tag.id

        # task
        task = self.db.create_task(
            task_id=local_id,
            list_id=self._resolve_list_id(provider_id, p.get("list_id")),
            title=str(p.get("title") or ""),
            description=str(p.get("description") or ""),
            status=str(p.get("status") or "active"),
            trashed_reason=p.get("trashed_reason"),
            priority=int(p.get("priority", 0)),
            pinned=bool(p.get("pinned", False)),
            due_at=p.get("due_at"),
            end_at=p.get("end_at"),
            all_day=bool(p.get("all_day", False)),
            remind_offset_min=int(p.get("remind_offset_min", 0)),
            nag_enabled=bool(p.get("nag_enabled", False)),
            nag_interval_min=int(p.get("nag_interval_min", 10)),
            rrule=p.get("rrule"),
            recurrence_mode=str(p.get("recurrence_mode") or "calendar"),
            calendar_occurrences=max(1, min(30, int(p.get("calendar_occurrences", 1) or 1))),
            is_habit=bool(p.get("is_habit", False)),
            streak_current=int(p.get("streak_current", 0)),
            streak_best=int(p.get("streak_best", 0)),
            place_id=self._resolve_place_id(provider_id, p.get("place_id")),
            place_trigger=str(p.get("place_trigger") or "enter"),
            checklist=_normalize_checklist(p.get("checklist")),
            tags=_normalize_tag_names(p.get("tags")),
            attachments=_normalize_attachments(p.get("attachments")),
            completed_at=p.get("completed_at"),
            trashed_at=p.get("trashed_at"),
            created_at=p.get("created_at"),
            updated_at=ts,
        )
        extra_fields: dict[str, Any] = {}
        if "snoozed_until" in p and p.get("snoozed_until") is not None:
            extra_fields["snoozed_until"] = p.get("snoozed_until")
        if "place_armed" in p:
            extra_fields["place_armed"] = bool(p.get("place_armed", True))
        if "position" in p and p.get("position") is not None:
            extra_fields["position"] = int(p.get("position", 0))
        if extra_fields:
            self.db.update_task(task.id, **extra_fields)
            self._set_entity_timestamp("tasks", task.id, ts)
        return task.id

    def _update_local_entity(
        self, provider_id: str, etype: str, local_id: str, item: RemoteItem
    ) -> None:
        p = item.payload
        ts = str(p.get("updated_at") or item.updated_at or utc_now_iso())
        if etype == "list":
            self.db.update_list(
                local_id,
                name=p.get("name"),
                color=p.get("color"),
                icon=p.get("icon"),
                position=p.get("position"),
            )
            self._set_entity_timestamp("lists", local_id, ts)
            return
        if etype == "place":
            self.db.update_place(
                local_id,
                name=p.get("name"),
                wifi_ssids=p.get("wifi_ssids"),
                wifi_bssids=p.get("wifi_bssids"),
                latitude=p.get("latitude"),
                longitude=p.get("longitude"),
                radius_m=p.get("radius_m"),
            )
            self._set_entity_timestamp("places", local_id, ts)
            return
        if etype == "tag":
            return

        # task
        fields: dict[str, Any] = {}
        if "list_id" in p:
            resolved_lid = self._resolve_list_id(provider_id, p.get("list_id"))
            if resolved_lid is not None:
                fields["list_id"] = resolved_lid
        if "title" in p:
            fields["title"] = p.get("title", "")
        if "description" in p:
            fields["description"] = p.get("description", "")
        if "status" in p and p.get("status"):
            fields["status"] = str(p.get("status"))
        if "trashed_reason" in p:
            fields["trashed_reason"] = p.get("trashed_reason")
        if "priority" in p and p.get("priority") is not None:
            fields["priority"] = int(p.get("priority", 0))
        if "pinned" in p:
            fields["pinned"] = bool(p.get("pinned", False))
        if "due_at" in p:
            fields["due_at"] = p.get("due_at")
        if "end_at" in p:
            fields["end_at"] = p.get("end_at")
        if "all_day" in p:
            fields["all_day"] = bool(p.get("all_day", False))
        if "remind_offset_min" in p and p.get("remind_offset_min") is not None:
            fields["remind_offset_min"] = int(p.get("remind_offset_min", 0))
        if "nag_enabled" in p:
            fields["nag_enabled"] = bool(p.get("nag_enabled", False))
        if "nag_interval_min" in p and p.get("nag_interval_min") is not None:
            fields["nag_interval_min"] = int(p.get("nag_interval_min", 10))
        if "rrule" in p:
            fields["rrule"] = p.get("rrule")
        if "recurrence_mode" in p and p.get("recurrence_mode"):
            fields["recurrence_mode"] = str(p.get("recurrence_mode"))
        if "calendar_occurrences" in p and p.get("calendar_occurrences") is not None:
            fields["calendar_occurrences"] = max(1, min(30, int(p.get("calendar_occurrences", 1))))
        if "is_habit" in p:
            fields["is_habit"] = bool(p.get("is_habit", False))
        if "streak_current" in p and p.get("streak_current") is not None:
            fields["streak_current"] = int(p.get("streak_current", 0))
        if "streak_best" in p and p.get("streak_best") is not None:
            fields["streak_best"] = int(p.get("streak_best", 0))
        if "place_id" in p:
            fields["place_id"] = self._resolve_place_id(provider_id, p.get("place_id"))
        if "place_trigger" in p and p.get("place_trigger"):
            fields["place_trigger"] = str(p.get("place_trigger"))
        if "place_armed" in p:
            fields["place_armed"] = bool(p.get("place_armed", True))
        if "snoozed_until" in p:
            fields["snoozed_until"] = p.get("snoozed_until")
        if "position" in p and p.get("position") is not None:
            fields["position"] = int(p.get("position", 0))
        if "completed_at" in p:
            fields["completed_at"] = p.get("completed_at")
        if "trashed_at" in p:
            fields["trashed_at"] = p.get("trashed_at")
        if "tags" in p:
            fields["tags"] = _normalize_tag_names(p.get("tags"))
        if fields:
            self.db.update_task(local_id, **fields)

        if "checklist" in p:
            self._sync_task_checklist(local_id, _normalize_checklist(p.get("checklist")))
        if "attachments" in p:
            self._sync_task_attachments(local_id, _normalize_attachments(p.get("attachments")))
        self._set_entity_timestamp("tasks", local_id, ts)

    def _sync_task_checklist(self, task_id: str, desired: list[dict[str, Any]]) -> None:
        task = self.db.get_task(task_id)
        if not task:
            return
        for existing in task.checklist:
            self.db.delete_checklist_item(existing.id)
        with self.db._lock:
            now = utc_now_iso()
            for idx, item in enumerate(desired):
                self.db._conn.execute(
                    """
                    INSERT OR REPLACE INTO checklist_items(id, task_id, text, checked, position, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["id"],
                        task_id,
                        item["text"],
                        int(bool(item["checked"])),
                        int(item.get("position", idx)),
                        now,
                    ),
                )
            self.db._conn.commit()

    def _sync_task_attachments(self, task_id: str, desired: list[dict[str, Any]]) -> None:
        task = self.db.get_task(task_id)
        if not task:
            return
        for existing in task.attachments:
            self.db.delete_attachment(existing.id)
        for att in desired:
            self.db.add_attachment(
                task_id=task_id,
                kind=att["kind"],
                target=att["target"],
                label=att["label"],
            )

    def _duplicate_local_entity(self, etype: str, local_entity: Any) -> Optional[str]:
        if etype == "task":
            dup = self.db.create_task(
                list_id=local_entity.list_id,
                title=f"{local_entity.title} (conflict copy)",
                description=local_entity.description,
                status=local_entity.status,
                trashed_reason=local_entity.trashed_reason,
                priority=local_entity.priority,
                pinned=local_entity.pinned,
                due_at=local_entity.due_at,
                end_at=local_entity.end_at,
                all_day=local_entity.all_day,
                remind_offset_min=local_entity.remind_offset_min,
                nag_enabled=local_entity.nag_enabled,
                nag_interval_min=local_entity.nag_interval_min,
                rrule=local_entity.rrule,
                recurrence_mode=local_entity.recurrence_mode,
                is_habit=local_entity.is_habit,
                streak_current=local_entity.streak_current,
                streak_best=local_entity.streak_best,
                place_id=local_entity.place_id,
                place_trigger=local_entity.place_trigger,
                checklist=[
                    {"text": c.text, "checked": c.checked} for c in local_entity.checklist
                ],
                tags=[t.name for t in local_entity.tags],
                attachments=[
                    {"kind": a.kind, "label": a.label, "target": a.target}
                    for a in local_entity.attachments
                ],
                completed_at=local_entity.completed_at,
                trashed_at=local_entity.trashed_at,
            )
            return dup.id
        if etype == "list":
            dup = self.db.create_list(
                name=f"{local_entity.name} (conflict copy)",
                color=local_entity.color,
                icon=local_entity.icon,
            )
            return dup.id
        if etype == "place":
            dup = self.db.create_place(
                name=f"{local_entity.name} (conflict copy)",
                wifi_ssids=local_entity.wifi_ssids,
                wifi_bssids=local_entity.wifi_bssids,
                latitude=local_entity.latitude,
                longitude=local_entity.longitude,
                radius_m=local_entity.radius_m,
            )
            return dup.id
        return None

    def _delete_local_entity(self, etype: str, local_id: str) -> None:
        if etype == "task":
            self.db.hard_delete_task(local_id)
        elif etype == "list":
            self.db.delete_list(local_id)
        elif etype == "place":
            self.db.delete_place(local_id)
        elif etype == "tag":
            self.db.delete_tag(local_id)
