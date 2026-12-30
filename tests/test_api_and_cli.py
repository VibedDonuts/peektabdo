"""Integration tests for PeekTabDo HTTP/Unix/SSE API server, daemon, and CLI."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

import pytest

from peektabdo import cli
from peektabdo.daemon import PeekTabDoDaemon


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: Path, timeout: float = 10.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = str(socket_path)

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


def _raw_request(
    *,
    socket_path: Optional[Path] = None,
    port: Optional[int] = None,
    method: str,
    path: str,
    body: Optional[dict[str, Any]] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], str]:
    req_headers = dict(headers or {})
    encoded: Optional[bytes] = None
    if body is not None:
        encoded = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    if socket_path is not None:
        conn: http.client.HTTPConnection = _UnixHTTPConnection(socket_path, timeout=timeout)
    else:
        assert port is not None
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=encoded, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw
    finally:
        conn.close()


def _unix_json(socket_path: Path, method: str, path: str, body: Optional[dict[str, Any]] = None) -> tuple[int, Any]:
    status, _hdrs, raw = _raw_request(socket_path=socket_path, method=method, path=path, body=body)
    return status, json.loads(raw) if raw.strip() else {}


def _run_cli(
    args: list[str],
    *,
    socket_path: Optional[Path] = None,
    http_url: Optional[str] = None,
    token: Optional[str] = None,
    env_override: Optional[dict[str, str]] = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "peektabdo.cli", "--json"]
    if http_url is not None:
        cmd.extend(["--http", http_url])
    elif socket_path is not None:
        cmd.extend(["--socket", str(socket_path)])
    if token is not None:
        cmd.extend(["--token", token])
    cmd.extend(args)
    env = os.environ.copy()
    if env_override:
        env.update(env_override)
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=15)


@pytest.fixture
def live_daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PeekTabDoDaemon]:
    cfg_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    monkeypatch.setenv("PEEKTABDO_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("PEEKTABDO_DATA_DIR", str(data_dir))

    sock_path = data_dir / "daemon.sock"
    db_path = data_dir / "peektabdo.db"
    cfg_path = cfg_dir / "config.json"
    tok_path = cfg_dir / "api.token"

    daemon = PeekTabDoDaemon(
        db_path=db_path,
        config_path=cfg_path,
        token_path=tok_path,
        enable_dbus=False,
        enable_notifications=False,
        enable_places=False,
        http_enabled=True,
        http_host="127.0.0.1",
        http_port=0,
        unix_socket=sock_path,
        scheduler_interval_sec=3600.0,
        pomodoro_interval_sec=3600.0,
    )

    ready = threading.Event()
    errors: list[BaseException] = []
    loop_holder: list[asyncio.AbstractEventLoop] = []
    stop_future: list[asyncio.Future[None]] = []

    def _runner() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder.append(loop)
        fut: asyncio.Future[None] = loop.create_future()
        stop_future.append(fut)

        async def _main() -> None:
            try:
                await daemon.start()
            except BaseException as exc:
                errors.append(exc)
                ready.set()
                return
            ready.set()
            await fut
            await daemon.stop()

        try:
            loop.run_until_complete(_main())
        finally:
            loop.close()

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    assert ready.wait(timeout=10.0), "Daemon did not start in time"
    if errors:
        raise errors[0]

    try:
        yield daemon
    finally:
        if loop_holder and stop_future:
            loop_holder[0].call_soon_threadsafe(
                lambda: stop_future[0].done() or stop_future[0].set_result(None)
            )
        thread.join(timeout=10.0)


def test_socket_permissions_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    cfg_dir.mkdir()
    data_dir.mkdir()
    monkeypatch.setenv("PEEKTABDO_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("PEEKTABDO_DATA_DIR", str(data_dir))
    sock_path = data_dir / "test.sock"

    async def _run() -> None:
        daemon = PeekTabDoDaemon(
            db_path=data_dir / "db.sqlite",
            config_path=cfg_dir / "config.json",
            token_path=cfg_dir / "api.token",
            enable_dbus=False,
            enable_notifications=False,
            enable_places=False,
            http_port=0,
            unix_socket=sock_path,
            scheduler_interval_sec=3600.0,
        )
        await daemon.start()
        assert sock_path.exists()
        mode = stat.S_IMODE(os.stat(sock_path).st_mode)
        assert mode == 0o600
        assert daemon.actual_http_port is not None and daemon.actual_http_port > 0
        await daemon.stop()
        assert not sock_path.exists()

    asyncio.run(_run())


def test_http_bearer_auth_and_no_cors_wildcard(live_daemon: PeekTabDoDaemon) -> None:
    port = live_daemon.actual_http_port
    assert port is not None

    # No token -> 401 on all TCP endpoints including /v1/health and /v1/events
    for path in ("/v1/health", "/v1/tasks", "/v1/events"):
        status, headers, _raw = _raw_request(port=port, method="GET", path=path)
        assert status == 401, f"Expected 401 for {path} without token"
        assert "access-control-allow-origin" not in headers

    # Wrong token -> 401
    status, headers, _raw = _raw_request(
        port=port,
        method="GET",
        path="/v1/health",
        headers={"Authorization": "Bearer wrong-token-value"},
    )
    assert status == 401
    assert "access-control-allow-origin" not in headers

    # Malformed header must NOT fall back to valid ?token= query param
    status, _headers, _raw = _raw_request(
        port=port,
        method="GET",
        path=f"/v1/events?token={live_daemon.token}",
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )
    assert status == 401

    # Valid Bearer token -> 200 and no CORS wildcard
    status, headers, raw = _raw_request(
        port=port,
        method="GET",
        path="/v1/health",
        headers={"Authorization": f"Bearer {live_daemon.token}"},
    )
    assert status == 200
    assert "access-control-allow-origin" not in headers
    payload = json.loads(raw)
    assert payload["status"] == "ok"
    assert payload["author"] == "AtomicDonuts"

    # Query token rejected on non-SSE routes
    status, _headers, _raw = _raw_request(
        port=port,
        method="GET",
        path=f"/v1/tasks?token={live_daemon.token}",
    )
    assert status == 401


def test_unix_socket_full_crud_features(live_daemon: PeekTabDoDaemon) -> None:
    sock = live_daemon.unix_socket_path
    assert sock is not None

    # Create list and place
    st, work_list = _unix_json(sock, "POST", "/v1/lists", {"name": "Work", "color": "#ff6600"})
    assert st == 201
    assert work_list["name"] == "Work"

    st, office_place = _unix_json(
        sock,
        "POST",
        "/v1/places",
        {"name": "Office", "wifi_ssids": ["CorpWiFi"], "radius_m": 200},
    )
    assert st == 201
    assert office_place["name"] == "Office"

    # Places current & known-wifi
    st, current = _unix_json(sock, "GET", "/v1/places/current")
    assert st == 200
    assert "wifi" in current and "matched_places" in current

    st, known = _unix_json(sock, "GET", "/v1/places/known-wifi")
    assert st == 200
    assert isinstance(known["networks"], list)

    # NLP parse endpoint
    st, parsed = _unix_json(
        sock, "POST", "/v1/tasks/parse", {"text": "Ship release tomorrow at 14:00 #ops *Work @Office !high !!nag"}
    )
    assert st == 200
    assert parsed["list_name"] == "Work"
    assert parsed["place_name"] == "Office"
    assert "ops" in parsed["tags"]
    assert parsed["priority"] == 3
    assert parsed["nag_enabled"] is True

    # NLP task creation with explicit description override
    st, task = _unix_json(
        sock,
        "POST",
        "/v1/tasks",
        {
            "text": "Prepare demo *Work @Office #launch !high !!nag",
            "description": "Include live API walkthrough and security notes.",
            "checklist": ["Draft slides", "Verify socket chmod"],
        },
    )
    assert st == 201
    task_id = task["id"]
    assert task["title"] == "Prepare demo"
    assert task["description"] == "Include live API walkthrough and security notes."
    assert task["list_id"] == work_list["id"]
    assert task["place_id"] == office_place["id"]
    assert task["priority"] == 3
    assert task["nag_enabled"] is True
    assert [t["name"] for t in task["tags"]] == ["launch"]
    assert len(task["checklist"]) == 2

    # PATCH title + description + pin
    st, updated = _unix_json(
        sock,
        "PATCH",
        f"/v1/tasks/{task_id}",
        {"description": "Updated description details", "pinned": True},
    )
    assert st == 200
    assert updated["description"] == "Updated description details"
    assert updated["pinned"] is True

    # Checklist add / toggle / reorder / delete
    st, cl_item = _unix_json(sock, "POST", f"/v1/tasks/{task_id}/checklist", {"text": "Dry run"})
    assert st == 201
    st, cl_toggled = _unix_json(sock, "PATCH", f"/v1/checklist/{cl_item['id']}", {"toggle": True})
    assert st == 200
    assert cl_toggled["checked"] is True
    st, cl_reorder = _unix_json(
        sock,
        "POST",
        f"/v1/tasks/{task_id}/checklist/reorder",
        {"item_ids": [cl_item["id"], task["checklist"][0]["id"], task["checklist"][1]["id"]]},
    )
    assert st == 200 and cl_reorder["ok"] is True
    st, _res = _unix_json(sock, "DELETE", f"/v1/checklist/{cl_item['id']}")
    assert st == 200

    # Attachments add / delete
    st, att = _unix_json(
        sock,
        "POST",
        f"/v1/tasks/{task_id}/attachments",
        {"kind": "url", "target": "https://example.com/spec", "label": "Spec"},
    )
    assert st == 201
    st, _res = _unix_json(sock, "DELETE", f"/v1/attachments/{att['id']}")
    assert st == 200

    # Snooze
    st, snoozed = _unix_json(sock, "POST", f"/v1/tasks/{task_id}/snooze", {"until": "15m"})
    assert st == 200 and snoozed["snoozed_until"] is not None
    st, _err = _unix_json(sock, "POST", f"/v1/tasks/{task_id}/snooze", {"until": "not-a-time"})
    assert st == 400

    # Save template & instantiate template
    st, tpl = _unix_json(sock, "POST", f"/v1/tasks/{task_id}/save-template", {"name": "Demo Template"})
    assert st == 201
    st, from_tpl = _unix_json(sock, "POST", f"/v1/templates/{tpl['id']}/use")
    assert st == 201
    assert from_tpl["description"] == "Updated description details"
    assert len(from_tpl["checklist"]) == 2
    st, _res = _unix_json(sock, "DELETE", f"/v1/templates/{tpl['id']}")
    assert st == 200

    # Complete-to-trash & restore
    st, done_task = _unix_json(sock, "POST", f"/v1/tasks/{task_id}/complete")
    assert st == 200
    assert done_task["status"] == "trashed"
    assert done_task["trashed_reason"] == "completed"

    st, restored = _unix_json(sock, "POST", f"/v1/tasks/{task_id}/restore")
    assert st == 200
    assert restored["status"] == "active"

    # Recurring task skip + complete + habits
    st, rec = _unix_json(
        sock,
        "POST",
        "/v1/tasks",
        {
            "title": "Standup",
            "description": "Daily check-in",
            "due_at": "2026-05-01T09:00:00+00:00",
            "rrule": "RRULE:FREQ=DAILY",
            "is_habit": True,
        },
    )
    assert st == 201
    st, skipped = _unix_json(sock, "POST", f"/v1/tasks/{rec['id']}/skip")
    assert st == 200
    assert skipped["due_at"] != rec["due_at"]
    st, rec_done = _unix_json(sock, "POST", f"/v1/tasks/{rec['id']}/complete")
    assert st == 200
    assert rec_done["status"] == "active"
    assert rec_done["streak_current"] == 1
    st, habits = _unix_json(sock, "GET", f"/v1/tasks/{rec['id']}/habits")
    assert st == 200
    assert habits["streak_current"] == 1
    assert len(habits["logs"]) == 2

    # Pomodoro lifecycle
    st, pomo = _unix_json(sock, "POST", "/v1/pomodoro/start", {"task_id": task_id})
    assert st == 200 and pomo["phase"] == "work" and pomo["running"] is True
    st, pomo = _unix_json(sock, "POST", "/v1/pomodoro/pause")
    assert st == 200 and pomo["paused"] is True
    st, pomo = _unix_json(sock, "POST", "/v1/pomodoro/resume")
    assert st == 200 and pomo["running"] is True
    st, pomo = _unix_json(sock, "POST", "/v1/pomodoro/skip")
    assert st == 200 and pomo["phase"] == "short_break"
    st, pomo = _unix_json(sock, "POST", "/v1/pomodoro/stop")
    assert st == 200 and pomo["phase"] == "idle"

    # Export / Import JSON, Markdown, ICS
    st, _hdrs, json_exp = _raw_request(socket_path=sock, method="GET", path="/v1/export?format=json")
    assert st == 200 and "Updated description details" in json_exp
    st, _hdrs, md_exp = _raw_request(socket_path=sock, method="GET", path="/v1/export?format=md")
    assert st == 200 and "Prepare demo" in md_exp
    st, _hdrs, ics_exp = _raw_request(socket_path=sock, method="GET", path="/v1/export?format=ics")
    assert st == 200 and "BEGIN:VTODO" in ics_exp
    st, imp_res = _unix_json(sock, "POST", "/v1/import", {"format": "json", "content": json_exp})
    assert st == 200 and imp_res["ok"] is True
    st, _bad = _unix_json(sock, "POST", "/v1/import", {"format": "xml", "content": ""})
    assert st == 400

    # Sync providers & config patch
    st, providers = _unix_json(sock, "GET", "/v1/sync/providers")
    assert st == 200 and isinstance(providers["providers"], list)
    st, cfg = _unix_json(sock, "PATCH", "/v1/config", {"handle_offset_pct": 62})
    assert st == 200 and cfg["handle_offset_pct"] == 62

    # Soft delete + empty trash by reason + hard delete
    st, _sd = _unix_json(sock, "DELETE", f"/v1/tasks/{from_tpl['id']}")
    assert st == 200
    st, emptied = _unix_json(sock, "POST", "/v1/trash/empty", {"reason": "deleted"})
    assert st == 200 and emptied["deleted"] == 1
    st, hard_del = _unix_json(sock, "DELETE", f"/v1/tasks/{task_id}?hard=1")
    assert st == 200 and hard_del["hard"] is True
    st, _missing = _unix_json(sock, "GET", f"/v1/tasks/{task_id}")
    assert st == 404


def test_sse_stream_receives_task_and_ui_events(live_daemon: PeekTabDoDaemon) -> None:
    sock = live_daemon.unix_socket_path
    assert sock is not None
    port = live_daemon.actual_http_port
    assert port is not None

    received: list[tuple[str, dict[str, Any]]] = []
    connected = threading.Event()
    done = threading.Event()

    def _listen() -> None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10.0)
        try:
            conn.request("GET", f"/v1/events?token={live_daemon.token}")
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in resp.getheader("Content-Type", "")
            event_type = ""
            data_buf = ""
            while not done.is_set():
                line_bytes = resp.readline()
                if not line_bytes:
                    break
                line = line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                if line.startswith(": connected"):
                    connected.set()
                    continue
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_buf += line[5:].lstrip(" ")
                elif line == "" and data_buf:
                    received.append((event_type, json.loads(data_buf)))
                    event_type = ""
                    data_buf = ""
                    if len(received) >= 2:
                        break
        finally:
            conn.close()

    listener = threading.Thread(target=_listen, daemon=True)
    listener.start()
    assert connected.wait(timeout=5.0), "SSE client did not connect"

    st, created = _unix_json(
        sock, "POST", "/v1/tasks", {"title": "SSE task", "description": "Notify stream"}
    )
    assert st == 201
    st, ui_res = _unix_json(sock, "POST", "/v1/ui/toggle")
    assert st == 200 and ui_res["ok"] is True

    listener.join(timeout=5.0)
    done.set()

    event_types = [etype for etype, _data in received]
    assert "task.created" in event_types
    assert "ui.toggle" in event_types
    created_event = next(data for etype, data in received if etype == "task.created")
    assert created_event["data"]["id"] == created["id"]
    assert created_event["data"]["description"] == "Notify stream"


def test_cli_end_to_end_unix_and_http(live_daemon: PeekTabDoDaemon, tmp_path: Path) -> None:
    sock = live_daemon.unix_socket_path
    assert sock is not None
    port = live_daemon.actual_http_port
    assert port is not None
    http_url = f"http://127.0.0.1:{port}"

    # status over unix socket
    res = _run_cli(["status"], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["status"] == "ok"

    # lists & places
    res = _run_cli(["lists", "add", "Personal", "--color", "#33aa55"], socket_path=sock)
    assert res.returncode == 0, res.stderr
    res = _run_cli(["places", "add", "Home", "--ssid", "HomeNet"], socket_path=sock)
    assert res.returncode == 0, res.stderr
    home_id = json.loads(res.stdout)["id"]

    # add with description + repeatable checklist
    res = _run_cli(
        [
            "add",
            "Buy groceries *Personal @Home !medium",
            "-d",
            "Organic produce only",
            "--checklist",
            "Apples",
            "--checklist",
            "Oat milk",
        ],
        socket_path=sock,
    )
    assert res.returncode == 0, res.stderr
    task = json.loads(res.stdout)
    task_id = task["id"]
    assert task["title"] == "Buy groceries"
    assert task["description"] == "Organic produce only"
    assert len(task["checklist"]) == 2

    # ls & show
    res = _run_cli(["ls", "--list", "Personal", "--q", "Organic"], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert any(t["id"] == task_id for t in json.loads(res.stdout)["tasks"])

    res = _run_cli(["show", task_id], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["description"] == "Organic produce only"

    # edit
    res = _run_cli(
        ["edit", task_id, "--description", "Updated grocery notes", "--pin", "--priority", "high"],
        socket_path=sock,
    )
    assert res.returncode == 0, res.stderr
    edited = json.loads(res.stdout)
    assert edited["description"] == "Updated grocery notes"
    assert edited["pinned"] is True
    assert edited["priority"] == 3

    # checklist add/toggle/rm
    res = _run_cli(["checklist", "add", task_id, "Bread"], socket_path=sock)
    assert res.returncode == 0, res.stderr
    cl_id = json.loads(res.stdout)["id"]
    res = _run_cli(["checklist", "toggle", cl_id], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["checked"] is True
    res = _run_cli(["checklist", "rm", cl_id], socket_path=sock)
    assert res.returncode == 0, res.stderr

    # templates save/ls/use/rm
    res = _run_cli(["templates", "save", task_id, "Weekly Shop"], socket_path=sock)
    assert res.returncode == 0, res.stderr
    tpl_id = json.loads(res.stdout)["id"]
    res = _run_cli(["templates", "use", tpl_id], socket_path=sock)
    assert res.returncode == 0, res.stderr
    tpl_task_id = json.loads(res.stdout)["id"]
    res = _run_cli(["templates", "rm", tpl_id], socket_path=sock)
    assert res.returncode == 0, res.stderr

    # done -> trash ls -> restore
    res = _run_cli(["done", task_id], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["status"] == "trashed"
    res = _run_cli(["trash", "ls", "--filter", "completed"], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert any(t["id"] == task_id for t in json.loads(res.stdout)["tasks"])
    res = _run_cli(["restore", task_id], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["status"] == "active"

    # pomodoro
    res = _run_cli(["pomodoro", "start", task_id], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["phase"] == "work"
    res = _run_cli(["pomodoro", "stop"], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["phase"] == "idle"

    # export / import
    exp_file = tmp_path / "export.json"
    res = _run_cli(["export", "json", str(exp_file)], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert exp_file.exists()
    res = _run_cli(["import", "json", str(exp_file)], socket_path=sock)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["ok"] is True

    # HTTP + Bearer token CLI check
    res = _run_cli(["status"], http_url=http_url, token=live_daemon.token)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["status"] == "ok"

    bad = _run_cli(["status"], http_url=http_url, token="invalid-token")
    assert bad.returncode != 0
    assert "401" in bad.stderr

    # UI triggers, rm, trash empty, places rm
    assert _run_cli(["toggle"], socket_path=sock).returncode == 0
    assert _run_cli(["open", "--view", "today", "--task", task_id], socket_path=sock).returncode == 0
    assert _run_cli(["quick-add"], socket_path=sock).returncode == 0
    assert _run_cli(["rm", tpl_task_id, "--hard"], socket_path=sock).returncode == 0
    assert _run_cli(["places", "rm", home_id], socket_path=sock).returncode == 0

    # token command works without contacting daemon
    res = _run_cli(["token"])
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout)["token"] == live_daemon.token

    # Sanity check direct in-process CLI invocation
    assert cli.main(["--socket", str(sock), "status"]) == 0


def test_non_ascii_bearer_token_and_host_check(live_daemon: PeekTabDoDaemon) -> None:
    port = live_daemon.actual_http_port
    assert port is not None

    # Non-ASCII Bearer token must return 401 (not 500 TypeError in compare_digest)
    status, _hdrs, _raw = _raw_request(
        port=port,
        method="GET",
        path="/v1/events?token=t%C3%B6k%C3%A9n",
    )
    assert status == 401

    # Non-loopback Host header must be rejected with 403
    status, _hdrs, _raw = _raw_request(
        port=port,
        method="GET",
        path="/v1/health",
        headers={
            "Authorization": f"Bearer {live_daemon.token}",
            "Host": "evil.example.com",
        },
    )
    assert status == 403


def test_snooze_minutes_and_attachment_scheme_rejected(live_daemon: PeekTabDoDaemon) -> None:
    sock = live_daemon.unix_socket_path
    assert sock is not None

    st, task = _unix_json(sock, "POST", "/v1/tasks", {"title": "Snooze me"})
    assert st == 201
    st, snoozed = _unix_json(sock, "POST", f"/v1/tasks/{task['id']}/snooze", {"minutes": 25})
    assert st == 200 and snoozed["snoozed_until"] is not None
    st, _bad = _unix_json(sock, "POST", f"/v1/tasks/{task['id']}/snooze", {"minutes": -5})
    assert st == 400

    st, _bad_att = _unix_json(
        sock,
        "POST",
        f"/v1/tasks/{task['id']}/attachments",
        {"kind": "url", "target": "javascript:alert(1)"},
    )
    assert st == 400


def test_cli_url_validation_and_path_encoding() -> None:
    with pytest.raises(cli.CliError):
        cli.ApiClient(http_url="http://example.com:18742")
    with pytest.raises(cli.CliError):
        cli.ApiClient(http_url="http://127.0.0.1:notaport")
    assert cli._seg("a/b?c#d") == "a%2Fb%3Fc%23d"


def test_ui_app_id_distinct_from_daemon_dbus_name() -> None:
    import re
    from peektabdo import app_meta

    assert app_meta.UI_APP_ID != app_meta.DBUS_NAME
    pattern = r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$"
    assert re.match(pattern, app_meta.UI_APP_ID)
    assert re.match(pattern, app_meta.DBUS_NAME)


def test_config_appearance_and_drawer_position_validation() -> None:
    from peektabdo.config import validate_config

    valid = validate_config(
        {
            "drawer_position": "fill",
            "drawer_offset_pct": 120,
            "appearance": {
                "color_scheme": "dark",
                "use_system_accent": False,
                "accent_color": "#E01B6A",
                "use_custom_handle_color": True,
                "handle_color": "not-a-color; body { color: red; }",
                "drawer_opacity": 0.2,
                "drawer_radius": 99,
                "backdrop_dim": 0.0,
            },
        }
    )
    assert valid["drawer_position"] == "fill"
    assert valid["drawer_offset_pct"] == 100
    app = valid["appearance"]
    assert app["color_scheme"] == "dark"
    assert app["use_system_accent"] is False
    assert app["accent_color"] == "#e01b6a"
    assert app["use_custom_handle_color"] is True
    assert app["handle_color"] == "#3584e4"
    assert app["drawer_opacity"] == 0.50
    assert app["drawer_radius"] == 28
    assert app["backdrop_dim"] == 0.01

    bad_pos = validate_config({"drawer_position": "diagonal", "appearance": {"color_scheme": "neon"}})
    assert bad_pos["drawer_position"] == "center"
    assert bad_pos["appearance"]["color_scheme"] == "system"
    assert bad_pos["notifications"]["snooze_presets"] == ["15m", "1h", "tomorrow"]
    assert bad_pos["notifications"]["nag_resume_after_snooze"] is True
    assert bad_pos["notifications"]["confirm_actions"] is True
    assert bad_pos["appearance"]["indicator_style"] == "outline"
    assert bad_pos["appearance"]["indicator_glow"] is True
    assert bad_pos["appearance"]["urgent_indicator_color"] == "#e01b24"
    assert bad_pos["appearance"]["pomodoro_indicator_color"] == "#f6a609"

    ind_valid = validate_config(
        {
            "appearance": {
                "indicator_style": "dot",
                "indicator_glow": False,
                "urgent_indicator_color": "#FF00AA",
                "pomodoro_indicator_color": "invalid",
            }
        }
    )
    assert ind_valid["appearance"]["indicator_style"] == "dot"
    assert ind_valid["appearance"]["indicator_glow"] is False
    assert ind_valid["appearance"]["urgent_indicator_color"] == "#ff00aa"
    assert ind_valid["appearance"]["pomodoro_indicator_color"] == "#f6a609"

    ind_bad = validate_config({"appearance": {"indicator_style": "rainbow"}})
    assert ind_bad["appearance"]["indicator_style"] == "outline"


def test_ui_client_method_calls_exist() -> None:
    import ast
    from pathlib import Path

    ui_dir = Path(__file__).resolve().parent.parent / "peektabdo" / "ui"
    client_tree = ast.parse((ui_dir / "client.py").read_text(encoding="utf-8"))
    methods: set[str] = {"connected"}
    for node in ast.walk(client_tree):
        if isinstance(node, ast.ClassDef) and node.name == "ApiClient":
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods.add(item.name)

    mismatches: list[str] = []
    for py_file in sorted(ui_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "_client"
                and node.attr not in methods
            ):
                mismatches.append(f"{py_file.name}:{node.lineno}: _client.{node.attr}")
    assert not mismatches, f"Unknown ApiClient methods referenced in UI: {mismatches}"


def test_cli_json_flag_before_and_after_subcommands() -> None:
    parser = cli._build_parser()
    for argv in (
        ["--json", "ls", "--view", "today"],
        ["ls", "--view", "today", "--json"],
        ["pomodoro", "status", "--json"],
        ["places", "current", "--json"],
        ["add", "Buy milk", "--json"],
    ):
        args = parser.parse_args(argv)
        assert args.json is True, f"Failed for argv={argv}"
