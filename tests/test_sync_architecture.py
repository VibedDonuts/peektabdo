"""End-to-end tests for PeekTabDo sync plugin architecture and conflict strategies."""

from __future__ import annotations

from pathlib import Path

from peektabdo.db import Database
from peektabdo.sync import (
    ConflictStrategy,
    CredentialStore,
    LocalJsonSyncProvider,
    PullResult,
    PushResult,
    RemoteItem,
    SyncEngine,
    SyncProvider,
)


def _open_pair(tmp_path: Path, name: str):
    db_a = Database(tmp_path / f"{name}_a.db")
    db_b = Database(tmp_path / f"{name}_b.db")
    sync_file = tmp_path / f"{name}_remote.json"
    return db_a, db_b, sync_file


def test_local_json_provider_roundtrip_and_echo_suppression(tmp_path: Path) -> None:
    db_a, db_b, sync_file = _open_pair(tmp_path, "roundtrip")
    try:
        prov_a = LocalJsonSyncProvider(sync_file)
        prov_b = LocalJsonSyncProvider(sync_file)
        eng_a = SyncEngine(db_a, state_path=tmp_path / "state_a.json")
        eng_b = SyncEngine(db_b, state_path=tmp_path / "state_b.json")
        eng_a.register_provider(prov_a)
        eng_b.register_provider(prov_b)

        work = db_a.create_list("Work", color="#ff7800")
        task = db_a.create_task(
            title="Sync me",
            description="Detailed sync notes",
            list_id=work.id,
            priority=3,
            due_at="2026-12-30T10:00:00+00:00",
            end_at="2026-12-30T11:00:00+00:00",
            rrule="FREQ=WEEKLY;INTERVAL=1",
            tags=["sync", "important"],
            checklist=[{"text": "Step 1", "checked": True}, {"text": "Step 2", "checked": False}],
        )

        # Push from A
        res_a1 = eng_a.sync_provider("local_json")
        assert res_a1.errors == []
        assert res_a1.pushed >= 2  # list + task
        mapping = db_a.get_sync_mapping("local_json", "task", local_id=task.id)
        assert mapping is not None
        assert mapping.remote_etag is not None

        # Pull into B and verify zero echo push back from B
        res_b1 = eng_b.sync_provider("local_json")
        assert res_b1.errors == []
        assert res_b1.pulled >= 2
        assert res_b1.pushed == 0  # echo suppression!

        b_task = db_b.get_task(task.id)
        assert b_task is not None
        assert b_task.title == "Sync me"
        assert b_task.description == "Detailed sync notes"
        assert b_task.priority == 3
        assert b_task.due_at == "2026-12-30T10:00:00+00:00"
        assert b_task.end_at == "2026-12-30T11:00:00+00:00"
        assert b_task.rrule == "FREQ=WEEKLY;INTERVAL=1"
        assert [t.name for t in b_task.tags] == ["important", "sync"]
        assert [(c.text, c.checked) for c in b_task.checklist] == [
            ("Step 1", True),
            ("Step 2", False),
        ]

        # Re-running sync on both sides is a clean no-op
        res_a2 = eng_a.sync_provider("local_json")
        res_b2 = eng_b.sync_provider("local_json")
        assert res_a2.pulled == 0 and res_a2.pushed == 0 and res_a2.conflicts == 0
        assert res_b2.pulled == 0 and res_b2.pushed == 0 and res_b2.conflicts == 0

        # Provider registry & health check
        assert eng_a.get_provider("local_json") is prov_a
        info = eng_a.list_providers()
        assert len(info) == 1
        assert info[0]["provider_id"] == "local_json"
        health = prov_a.health_check()
        assert health["ok"] is True
        assert health["exists"] is True
        assert eng_a.unregister_provider("local_json") is True
        assert eng_a.get_provider("local_json") is None
    finally:
        db_a.close()
        db_b.close()


def test_conflict_last_write_wins(tmp_path: Path) -> None:
    db = Database(tmp_path / "lww.db")
    try:
        prov = LocalJsonSyncProvider(tmp_path / "lww_remote.json")
        eng = SyncEngine(db, conflict_strategy=ConflictStrategy.LAST_WRITE_WINS)
        eng.register_provider(prov)

        task = db.create_task(
            title="Original",
            description="v1",
            updated_at="2026-01-01T10:00:00+00:00",
        )
        # Case 1: remote is newer -> remote wins
        prov.put_remote_item(
            "task",
            task.id,
            {
                "id": task.id,
                "title": "Remote Newer",
                "description": "remote desc",
                "status": "trashed",
                "trashed_reason": "completed",
                "priority": 2,
                "tags": ["remote"],
                "checklist": [{"text": "Remote check", "checked": True}],
            },
            updated_at="2026-01-02T10:00:00+00:00",
        )
        res = eng.sync_provider("local_json")
        assert res.conflicts == 1
        assert res.pulled == 1
        assert res.pushed == 0
        after = db.get_task(task.id)
        assert after.title == "Remote Newer"
        assert after.description == "remote desc"
        assert after.status == "trashed"
        assert after.trashed_reason == "completed"
        assert after.updated_at == "2026-01-02T10:00:00+00:00"

        # Case 2: local is newer -> local wins and pushes to remote
        t2 = db.create_task(
            title="Local Newer",
            description="local desc",
            updated_at="2026-02-10T12:00:00+00:00",
        )
        prov.put_remote_item(
            "task",
            t2.id,
            {"id": t2.id, "title": "Remote Older", "description": "stale"},
            updated_at="2026-02-01T12:00:00+00:00",
        )
        res2 = eng.sync_provider("local_json")
        assert res2.conflicts == 1
        assert res2.pushed == 1
        assert db.get_task(t2.id).title == "Local Newer"
        remote_items = prov.pull(None).items
        t2_remote = next(i for i in remote_items if i.remote_id == t2.id)
        assert t2_remote.payload["title"] == "Local Newer"
    finally:
        db.close()


def test_conflict_local_wins_and_remote_wins(tmp_path: Path) -> None:
    db_local = Database(tmp_path / "local_wins.db")
    db_remote = Database(tmp_path / "remote_wins.db")
    try:
        # LOCAL_WINS keeps local even when remote timestamp is newer
        prov_l = LocalJsonSyncProvider(tmp_path / "lw_remote.json")
        eng_l = SyncEngine(db_local, conflict_strategy=ConflictStrategy.LOCAL_WINS)
        eng_l.register_provider(prov_l)
        t_l = db_local.create_task(
            title="Keep Local",
            description="mine",
            updated_at="2026-01-01T00:00:00+00:00",
        )
        prov_l.put_remote_item(
            "task",
            t_l.id,
            {"id": t_l.id, "title": "Remote Attempt", "description": "theirs"},
            updated_at="2026-12-31T00:00:00+00:00",
        )
        res_l = eng_l.sync_provider("local_json")
        assert res_l.conflicts == 1
        assert res_l.pushed == 1
        assert db_local.get_task(t_l.id).title == "Keep Local"
        assert next(i for i in prov_l.pull(None).items if i.remote_id == t_l.id).payload["title"] == "Keep Local"

        # REMOTE_WINS applies remote even when local timestamp is newer
        prov_r = LocalJsonSyncProvider(tmp_path / "rw_remote.json")
        eng_r = SyncEngine(db_remote, conflict_strategy=ConflictStrategy.REMOTE_WINS)
        eng_r.register_provider(prov_r)
        t_r = db_remote.create_task(
            title="Local Newer",
            description="mine",
            updated_at="2026-12-31T00:00:00+00:00",
        )
        prov_r.put_remote_item(
            "task",
            t_r.id,
            {"id": t_r.id, "title": "Force Remote", "description": "theirs"},
            updated_at="2026-01-01T00:00:00+00:00",
        )
        res_r = eng_r.sync_provider("local_json")
        assert res_r.conflicts == 1
        assert res_r.pulled == 1
        assert res_r.pushed == 0
        assert db_remote.get_task(t_r.id).title == "Force Remote"
        assert db_remote.get_task(t_r.id).description == "theirs"
    finally:
        db_local.close()
        db_remote.close()


def test_conflict_duplicate_preserves_both_versions(tmp_path: Path) -> None:
    db = Database(tmp_path / "dup.db")
    try:
        prov = LocalJsonSyncProvider(tmp_path / "dup_remote.json")
        eng = SyncEngine(db, conflict_strategy=ConflictStrategy.DUPLICATE)
        eng.register_provider(prov)

        task = db.create_task(
            title="Shared Task",
            description="local edits",
            tags=["localtag"],
            checklist=["Local step"],
            updated_at="2026-03-01T10:00:00+00:00",
        )
        prov.put_remote_item(
            "task",
            task.id,
            {
                "id": task.id,
                "title": "Shared Task (Remote)",
                "description": "remote edits",
                "tags": ["remotetag"],
                "checklist": [{"text": "Remote step", "checked": False}],
            },
            updated_at="2026-03-02T10:00:00+00:00",
        )
        res = eng.sync_provider("local_json")
        assert res.conflicts == 1
        assert res.pulled == 1
        assert res.pushed == 1  # pushes conflict copy to remote!

        tasks = db.list_tasks(include_trashed=True)
        assert len(tasks) == 2
        titles = {t.title for t in tasks}
        assert "Shared Task (Remote)" in titles
        assert "Shared Task (conflict copy)" in titles
        dup = next(t for t in tasks if "conflict copy" in t.title)
        assert dup.description == "local edits"
        assert [t.name for t in dup.tags] == ["localtag"]
        assert [c.text for c in dup.checklist] == ["Local step"]
    finally:
        db.close()


def test_remote_delete_and_local_change_after_sync(tmp_path: Path) -> None:
    db_a, db_b, sync_file = _open_pair(tmp_path, "delete")
    try:
        prov_a = LocalJsonSyncProvider(sync_file)
        prov_b = LocalJsonSyncProvider(sync_file)
        eng_a = SyncEngine(db_a)
        eng_b = SyncEngine(db_b)
        eng_a.register_provider(prov_a)
        eng_b.register_provider(prov_b)

        task = db_a.create_task(title="Temporary task")
        eng_a.sync_provider("local_json")
        eng_b.sync_provider("local_json")
        assert db_b.get_task(task.id) is not None

        # Hard delete on A propagates to B
        db_a.hard_delete_task(task.id)
        eng_a.sync_provider("local_json")
        res_b = eng_b.sync_provider("local_json")
        assert res_b.pulled == 1
        assert db_b.get_task(task.id) is None

        # Local edit after initial sync pushes cleanly without spurious conflict
        t2 = db_a.create_task(title="Evolving task")
        eng_a.sync_provider("local_json")
        db_a.update_task(t2.id, title="Evolved task", description="new details")
        res_a = eng_a.sync_provider("local_json")
        assert res_a.conflicts == 0
        assert res_a.pushed == 1
        eng_b.sync_provider("local_json")
        assert db_b.get_task(t2.id).title == "Evolved task"
        assert db_b.get_task(t2.id).description == "new details"
    finally:
        db_a.close()
        db_b.close()


def test_auth_failure_and_credential_store_degrades_gracefully(tmp_path: Path) -> None:
    class FailingAuthProvider(SyncProvider):
        @property
        def provider_id(self) -> str:
            return "fail_auth"

        @property
        def display_name(self) -> str:
            return "Failing Auth"

        @property
        def capabilities(self) -> dict[str, bool]:
            return {"tasks": True}

        def authenticate(self) -> bool:
            return False

        def pull(self, cursor=None) -> PullResult:
            return PullResult()

        def push(self, changes) -> PushResult:
            return PushResult()

        def health_check(self):
            return {"ok": False}

    db = Database(tmp_path / "auth.db")
    try:
        eng = SyncEngine(db)
        eng.register_provider(FailingAuthProvider())
        res = eng.sync_provider("fail_auth")
        assert res.pulled == 0
        assert res.pushed == 0
        assert len(res.errors) == 1
        assert "Authentication failed" in res.errors[0]
    finally:
        db.close()

    # Force unavailable CredentialStore path
    store = CredentialStore()
    store._secret_mod = None
    store._schema = None
    store._load_error = "no keyring daemon"
    assert store.available is False
    assert store.lookup("local_json", "token") is None
    assert store.clear("local_json", "token") is False
    try:
        store.store("local_json", "token", "secret")
        raise AssertionError("Expected RuntimeError when keyring is unavailable")
    except RuntimeError:
        pass


def test_partial_push_failure_does_not_skip_failed_entry(tmp_path: Path) -> None:
    class PartialFailProvider(SyncProvider):
        def __init__(self) -> None:
            self.fail_title = "Fail me"
            self.attempts: list[list[str]] = []

        @property
        def provider_id(self) -> str:
            return "partial_fail"

        @property
        def display_name(self) -> str:
            return "Partial Fail"

        @property
        def capabilities(self) -> dict[str, bool]:
            return {"tasks": True}

        def authenticate(self) -> bool:
            return True

        def pull(self, cursor=None) -> PullResult:
            return PullResult()

        def push(self, changes) -> PushResult:
            titles = [c.payload.get("title") for c in changes if c.entity_type == "task"]
            self.attempts.append(titles)
            mappings = []
            errors = []
            pushed = 0
            for c in changes:
                if c.payload.get("title") == self.fail_title:
                    errors.append("transient error")
                else:
                    mappings.append((c.entity_type, c.entity_id, c.entity_id, "etag-1"))
                    pushed += 1
            return PushResult(pushed=pushed, mappings=mappings, errors=errors)

        def health_check(self):
            return {"ok": True}

    db = Database(tmp_path / "partial.db")
    try:
        prov = PartialFailProvider()
        eng = SyncEngine(db)
        eng.register_provider(prov)
        t_ok = db.create_task(title="Succeed me")
        t_fail = db.create_task(title="Fail me")

        res1 = eng.sync_provider("partial_fail")
        assert res1.pushed == 1
        assert len(res1.errors) == 1
        assert db.get_sync_mapping("partial_fail", "task", local_id=t_ok.id) is not None
        assert db.get_sync_mapping("partial_fail", "task", local_id=t_fail.id) is None

        # Fix remote error -> next sync retries ONLY the failed entry
        prov.fail_title = "__none__"
        res2 = eng.sync_provider("partial_fail")
        assert res2.errors == []
        assert res2.pushed == 1
        assert prov.attempts[-1] == ["Fail me"]
    finally:
        db.close()


def test_partial_remote_update_preserves_local_description(tmp_path: Path) -> None:
    db = Database(tmp_path / "partial_update.db")
    try:
        prov = LocalJsonSyncProvider(tmp_path / "pu_remote.json")
        eng = SyncEngine(db, conflict_strategy=ConflictStrategy.REMOTE_WINS)
        eng.register_provider(prov)
        task = db.create_task(title="Keep desc", description="Important local note")
        prov.put_remote_item(
            "task",
            task.id,
            {"id": task.id, "title": "Renamed remotely"},
            updated_at="2099-01-01T00:00:00+00:00",
        )
        eng.sync_provider("local_json")
        updated = db.get_task(task.id)
        assert updated.title == "Renamed remotely"
        assert updated.description == "Important local note"
    finally:
        db.close()


def test_credential_store_validates_types() -> None:
    store = CredentialStore()
    store._secret_mod = None
    store._schema = None
    store._load_error = "unavailable"
    for bad_pid, bad_key in [(None, "k"), ("", "k"), ("p", None), ("p", "  ")]:
        try:
            store.lookup(bad_pid, bad_key)  # type: ignore[arg-type]
            raise AssertionError("Expected ValueError")
        except ValueError:
            pass
