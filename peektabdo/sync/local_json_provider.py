"""Reference LocalJsonSyncProvider storing synced records in an atomic JSON file."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Optional

from ..config import atomic_write_text
from ..models import ChangeLogEntry, utc_now_iso
from .base import PullResult, PushResult, RemoteItem, SyncProvider


def _compute_etag(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class LocalJsonSyncProvider(SyncProvider):
    """File-backed sync provider useful for local backups, testing, and reference."""

    def __init__(self, file_path: Path, provider_id: str = "local_json") -> None:
        self.file_path = Path(file_path)
        self._provider_id = provider_id

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def display_name(self) -> str:
        return f"Local JSON ({self.file_path.name})"

    @property
    def capabilities(self) -> dict[str, bool]:
        return {
            "tasks": True,
            "lists": True,
            "tags": True,
            "places": True,
            "deletes": True,
            "incremental_pull": True,
            "auth_required": False,
        }

    def _read_store(self) -> dict[str, Any]:
        if not self.file_path.exists():
            return {"version": 1, "seq": 0, "records": {}}
        try:
            data = json.loads(self.file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Failed to read sync store {self.file_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"Invalid sync store format in {self.file_path}")
        data.setdefault("version", 1)
        data.setdefault("seq", 0)
        data.setdefault("records", {})
        return data

    def _write_store(self, data: dict[str, Any]) -> None:
        content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        atomic_write_text(self.file_path, content, mode=0o600)

    def authenticate(self) -> bool:
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.file_path.parent, 0o700)
            if self.file_path.exists():
                self._read_store()
            return True
        except Exception:
            return False

    def pull(self, cursor: Optional[str] = None) -> PullResult:
        store = self._read_store()
        since_seq = 0
        if cursor is not None and str(cursor).strip() != "":
            try:
                since_seq = int(cursor)
            except ValueError as exc:
                raise ValueError(f"Invalid cursor '{cursor}' for {self.provider_id}") from exc

        records = store.get("records", {})
        matched: list[dict[str, Any]] = []
        for rec in records.values():
            if int(rec.get("seq", 0)) > since_seq:
                matched.append(rec)

        matched.sort(key=lambda r: int(r.get("seq", 0)))
        items = [
            RemoteItem(
                entity_type=str(rec["entity_type"]),
                remote_id=str(rec["remote_id"]),
                operation=str(rec.get("operation") or "upsert"),
                payload=dict(rec.get("payload") or {}),
                updated_at=str(rec.get("updated_at") or utc_now_iso()),
                etag=rec.get("etag"),
            )
            for rec in matched
        ]
        max_seq = max((int(rec.get("seq", 0)) for rec in matched), default=since_seq)
        next_cursor = str(max(max_seq, int(store.get("seq", 0)), since_seq))
        return PullResult(items=items, next_cursor=next_cursor)

    def push(self, changes: list[ChangeLogEntry]) -> PushResult:
        store = self._read_store()
        records: dict[str, Any] = store.setdefault("records", {})
        seq = int(store.get("seq", 0))
        pushed = 0
        mappings: list[tuple[str, str, str, Optional[str]]] = []
        errors: list[str] = []

        for entry in changes:
            try:
                remote_id = str(entry.entity_id)
                key = f"{entry.entity_type}:{remote_id}"
                seq += 1
                if entry.operation == "delete":
                    payload = {"id": remote_id}
                    etag: Optional[str] = None
                    op = "delete"
                    updated_at = str(entry.created_at or utc_now_iso())
                else:
                    payload = dict(entry.payload or {})
                    payload.setdefault("id", remote_id)
                    etag = _compute_etag(payload)
                    op = "upsert"
                    updated_at = str(payload.get("updated_at") or entry.created_at or utc_now_iso())

                records[key] = {
                    "entity_type": entry.entity_type,
                    "remote_id": remote_id,
                    "operation": op,
                    "payload": payload,
                    "updated_at": updated_at,
                    "etag": etag,
                    "seq": seq,
                }
                mappings.append((entry.entity_type, entry.entity_id, remote_id, etag))
                pushed += 1
            except Exception as exc:
                errors.append(f"{entry.entity_type}:{entry.entity_id}: {exc}")

        if pushed > 0:
            store["seq"] = seq
            self._write_store(store)

        return PushResult(pushed=pushed, mappings=mappings, errors=errors)

    def put_remote_item(
        self,
        entity_type: str,
        remote_id: str,
        payload: dict[str, Any],
        operation: str = "upsert",
        updated_at: Optional[str] = None,
    ) -> RemoteItem:
        """Directly write a remote item into the backing JSON file (useful for tests/tooling)."""
        store = self._read_store()
        records: dict[str, Any] = store.setdefault("records", {})
        seq = int(store.get("seq", 0)) + 1
        key = f"{entity_type}:{remote_id}"
        if operation == "delete":
            clean_payload = {"id": remote_id}
            etag: Optional[str] = None
            ts = updated_at or utc_now_iso()
        else:
            clean_payload = dict(payload)
            clean_payload.setdefault("id", remote_id)
            ts = updated_at or str(clean_payload.get("updated_at") or utc_now_iso())
            clean_payload["updated_at"] = ts
            etag = _compute_etag(clean_payload)

        records[key] = {
            "entity_type": entity_type,
            "remote_id": remote_id,
            "operation": operation,
            "payload": clean_payload,
            "updated_at": ts,
            "etag": etag,
            "seq": seq,
        }
        store["seq"] = seq
        self._write_store(store)
        return RemoteItem(
            entity_type=entity_type,
            remote_id=remote_id,
            operation=operation,
            payload=clean_payload,
            updated_at=ts,
            etag=etag,
        )

    def health_check(self) -> dict[str, Any]:
        exists = self.file_path.exists()
        if not exists:
            return {
                "ok": True,
                "provider_id": self.provider_id,
                "file_path": str(self.file_path),
                "exists": False,
                "seq": 0,
                "record_count": 0,
            }
        try:
            store = self._read_store()
            return {
                "ok": True,
                "provider_id": self.provider_id,
                "file_path": str(self.file_path),
                "exists": True,
                "seq": int(store.get("seq", 0)),
                "record_count": len(store.get("records", {})),
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider_id": self.provider_id,
                "file_path": str(self.file_path),
                "exists": True,
                "error": str(exc),
            }
