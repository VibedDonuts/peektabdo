"""Fast stdlib-only CLI client for PeekTabDo."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Iterator, Optional

from .app_meta import APP_NAME, AUTHOR, CLI_NAME, VERSION
from .config import atomic_write_text, get_default_socket_path, get_default_token_path, load_config
from .i18n import _

_MAX_IMPORT_BYTES = 10 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _seg(value: Any) -> str:
    """Percent-encode a single URL path segment safely."""
    return urllib.parse.quote(str(value), safe="")

_PRIORITY_NAMES = {
    "none": 0,
    "0": 0,
    "low": 1,
    "1": 1,
    "medium": 2,
    "med": 2,
    "2": 2,
    "high": 3,
    "urgent": 3,
    "3": 3,
}

_PRIORITY_BADGES = {
    0: "",
    1: "!",
    2: "!!",
    3: "!!!",
}


class CliError(Exception):
    """Raised when the CLI cannot complete a request against the daemon."""


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTP/1.1 connection backed by a local Unix domain socket."""

    def __init__(self, socket_path: str, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


def _read_token(
    explicit_token: Optional[str],
    *,
    token_file: Optional[str] = None,
    allow_default_file: bool = True,
) -> Optional[str]:
    if explicit_token:
        return explicit_token.strip()
    if token_file:
        try:
            content = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
            if content:
                return content
        except OSError as exc:
            raise CliError(_("Cannot read token file {path}: {err}").format(path=token_file, err=exc)) from exc
    env_tok = os.environ.get("PEEKTABDO_API_TOKEN")
    if env_tok:
        return env_tok.strip()
    if allow_default_file:
        token_path = get_default_token_path()
        if token_path.exists():
            try:
                content = token_path.read_text(encoding="utf-8").strip()
                if content:
                    return content
            except OSError:
                pass
    return None


def _resolve_socket_path(explicit_socket: Optional[str]) -> str:
    if explicit_socket:
        return str(Path(explicit_socket).expanduser())
    env_sock = os.environ.get("PEEKTABDO_SOCKET")
    if env_sock:
        return str(Path(env_sock).expanduser())
    cfg_sock = load_config().get("api", {}).get("unix_socket")
    if cfg_sock:
        return str(Path(cfg_sock).expanduser())
    return str(get_default_socket_path())


class ApiClient:
    """Thin stdlib HTTP client talking over Unix socket or Bearer-authenticated TCP."""

    def __init__(
        self,
        socket_path: Optional[str] = None,
        http_url: Optional[str] = None,
        token: Optional[str] = None,
        token_file: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        self.http_url = http_url.strip() if http_url else None
        self.timeout = timeout
        self.socket_path = None if self.http_url else _resolve_socket_path(socket_path)
        self._base_path = ""
        allow_default_token = True
        if self.http_url:
            parsed = urllib.parse.urlparse(self.http_url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise CliError(_("Invalid --http URL: {url}").format(url=self.http_url))
            is_loopback = parsed.hostname.lower() in _LOOPBACK_HOSTS
            if parsed.scheme == "http" and not is_loopback:
                raise CliError(
                    _("Refusing plain HTTP for non-loopback host '{host}'; use HTTPS.").format(
                        host=parsed.hostname
                    )
                )
            try:
                port = parsed.port
            except ValueError as exc:
                raise CliError(_("Invalid port in --http URL: {url}").format(url=self.http_url)) from exc
            self._scheme = parsed.scheme
            self._host = parsed.hostname
            self._port = port or (443 if parsed.scheme == "https" else 80)
            self._base_path = parsed.path.rstrip("/")
            allow_default_token = is_loopback
        self.token = _read_token(token, token_file=token_file, allow_default_file=allow_default_token)

    def _open_connection(self, timeout: Optional[float] = None) -> http.client.HTTPConnection:
        eff_timeout = self.timeout if timeout is None else timeout
        if self.http_url:
            if self._scheme == "https":
                return http.client.HTTPSConnection(self._host, self._port, timeout=eff_timeout)
            return http.client.HTTPConnection(self._host, self._port, timeout=eff_timeout)
        assert self.socket_path is not None
        return UnixHTTPConnection(self.socket_path, timeout=eff_timeout)

    def _build_headers(self, has_body: bool) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if has_body:
            headers["Content-Type"] = "application/json"
        if self.http_url and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def request_raw(
        self,
        method: str,
        path: str,
        body: Optional[dict[str, Any]] = None,
        query: Optional[dict[str, Any]] = None,
    ) -> tuple[int, str, str]:
        """Send an HTTP request and return (status_code, content_type, body_text)."""
        full_path = f"{self._base_path}{path}"
        if query:
            filtered = {k: v for k, v in query.items() if v is not None and v != ""}
            if filtered:
                full_path = f"{full_path}?{urllib.parse.urlencode(filtered)}"

        encoded_body = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._build_headers(has_body=encoded_body is not None)
        conn = self._open_connection()
        try:
            conn.request(method, full_path, body=encoded_body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            ctype = resp.getheader("Content-Type", "")
            status = resp.status
        except OSError as exc:
            target = self.http_url or self.socket_path
            raise CliError(
                _("Cannot connect to {app} daemon at {target}: {err}").format(
                    app=APP_NAME, target=target, err=exc
                )
            ) from exc
        finally:
            conn.close()

        if status >= 400:
            msg = raw.strip()
            try:
                err_obj = json.loads(raw)
                if isinstance(err_obj, dict) and err_obj.get("error"):
                    msg = str(err_obj["error"])
            except json.JSONDecodeError:
                pass
            raise CliError(_("HTTP {status}: {msg}").format(status=status, msg=msg))

        return status, ctype, raw

    def request_json(
        self,
        method: str,
        path: str,
        body: Optional[dict[str, Any]] = None,
        query: Optional[dict[str, Any]] = None,
    ) -> Any:
        """Send a JSON API request and return the decoded response object."""
        _status, _ctype, raw = self.request_raw(method, path, body=body, query=query)
        if not raw.strip():
            return {}
        return json.loads(raw)

    def stream_events(self) -> Iterator[tuple[str, dict[str, Any]]]:
        """Stream live SSE events from /v1/events."""
        headers = {"Accept": "text/event-stream"}
        if self.http_url and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        full_path = f"{self._base_path}/v1/events"
        conn = self._open_connection(timeout=None)
        try:
            conn.request("GET", full_path, headers=headers)
            resp = conn.getresponse()
            if resp.status >= 400:
                err_text = resp.read().decode("utf-8", errors="replace").strip()
                raise CliError(_("HTTP {status}: {msg}").format(status=resp.status, msg=err_text))

            event_type = "message"
            data_lines: list[str] = []
            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        raw_data = "\n".join(data_lines)
                        try:
                            payload = json.loads(raw_data)
                        except json.JSONDecodeError:
                            payload = {"raw": raw_data}
                        yield event_type, payload if isinstance(payload, dict) else {"value": payload}
                        event_type = "message"
                        data_lines.clear()
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip(" "))
        except OSError as exc:
            target = self.http_url or self.socket_path
            raise CliError(
                _("Lost connection to {app} daemon at {target}: {err}").format(
                    app=APP_NAME, target=target, err=exc
                )
            ) from exc
        finally:
            conn.close()


def _parse_priority(value: str) -> int:
    key = value.strip().lower()
    if key not in _PRIORITY_NAMES:
        raise argparse.ArgumentTypeError(
            _("Invalid priority '{val}'. Use 0-3 or none/low/medium/high.").format(val=value)
        )
    return _PRIORITY_NAMES[key]


def _format_task_line(task: dict[str, Any]) -> str:
    status = task.get("status", "active")
    if status == "completed" or (status == "trashed" and task.get("trashed_reason") == "completed"):
        box = "[x]"
    elif status == "trashed":
        box = "[-]"
    else:
        box = "[ ]"
    badge = _PRIORITY_BADGES.get(int(task.get("priority", 0)), "")
    pin = "*" if task.get("pinned") else ""
    parts = [f"{box} {task['id'][:8]}"]
    if pin:
        parts.append(pin)
    if badge:
        parts.append(badge)
    parts.append(str(task.get("title", "")))
    meta: list[str] = []
    if task.get("due_at"):
        due = str(task["due_at"])
        meta.append(f"due:{due[:10] if task.get('all_day') else due}")
    tags = task.get("tags") or []
    if tags:
        meta.append(" ".join(f"#{t['name']}" for t in tags))
    cl = task.get("checklist") or []
    if cl:
        done = sum(1 for item in cl if item.get("checked"))
        meta.append(f"[{done}/{len(cl)}]")
    if task.get("description"):
        snippet = str(task["description"]).splitlines()[0].strip()
        if snippet:
            meta.append(f'"{snippet[:40]}"')
    line = " ".join(parts)
    if meta:
        line += "  (" + " | ".join(meta) + ")"
    return line


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _print_task_detail(task: dict[str, Any]) -> None:
    print(f"{_('ID')}: {task['id']}")
    print(f"{_('Title')}: {task.get('title', '')}")
    if task.get("description"):
        print(f"{_('Description')}: {task['description']}")
    print(f"{_('Status')}: {task.get('status', 'active')}")
    if task.get("trashed_reason"):
        print(f"{_('Trash reason')}: {task['trashed_reason']}")
    print(f"{_('Priority')}: {task.get('priority', 0)}")
    if task.get("pinned"):
        print(f"{_('Pinned')}: {_('yes')}")
    if task.get("due_at"):
        print(f"{_('Due')}: {task['due_at']}")
    if task.get("end_at"):
        print(f"{_('End')}: {task['end_at']}")
    if task.get("rrule"):
        print(f"{_('Repeat')}: {task['rrule']} ({task.get('recurrence_mode', 'calendar')})")
    if task.get("snoozed_until"):
        print(f"{_('Snoozed until')}: {task['snoozed_until']}")
    if task.get("nag_enabled"):
        print(f"{_('Nag')}: {_('yes')} ({task.get('nag_interval_min', 10)}m)")
    tags = task.get("tags") or []
    if tags:
        print(f"{_('Tags')}: " + ", ".join(f"#{t['name']}" for t in tags))
    cl = task.get("checklist") or []
    if cl:
        print(f"{_('Checklist')}:")
        for item in cl:
            mark = "x" if item.get("checked") else " "
            print(f"  [{mark}] {item['id'][:8]} {item.get('text', '')}")
    atts = task.get("attachments") or []
    if atts:
        print(f"{_('Attachments')}:")
        for att in atts:
            print(f"  - [{att.get('kind', 'url')}] {att.get('label', '')}: {att.get('target', '')}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=CLI_NAME,
        description=_("{app} command-line client (by {author})").format(
            app=APP_NAME, author=AUTHOR
        ),
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    parser.add_argument("--json", action="store_true", help=_("Output raw JSON."))
    parser.add_argument("--socket", default=None, help=_("Override daemon Unix socket path."))
    parser.add_argument("--http", default=None, help=_("Connect via HTTP URL instead of Unix socket."))
    parser.add_argument("--token", default=None, help=_("Bearer token for HTTP API (prefer PEEKTABDO_API_TOKEN or --token-file)."))
    parser.add_argument("--token-file", default=None, help=_("Path to file containing Bearer token for HTTP API."))

    sub = parser.add_subparsers(dest="command", required=True)

    # add
    p_add = sub.add_parser("add", help=_("Add a new task using natural language or flags."))
    p_add.add_argument("text", help=_("Task text (supports NLP dates, #tag, *list, @place, !high, !!nag)."))
    p_add.add_argument("-d", "--description", default=None, help=_("Task description."))
    p_add.add_argument("--list", dest="list_name", default=None, help=_("Target list name or ID."))
    p_add.add_argument("--due", default=None, help=_("Override due ISO-8601 timestamp."))
    p_add.add_argument("--end", default=None, help=_("Override end ISO-8601 timestamp."))
    p_add.add_argument("--place", default=None, help=_("Target place name or ID."))
    p_add.add_argument("--nag", action="store_true", help=_("Enable persistent Nag reminders."))
    p_add.add_argument("--priority", type=_parse_priority, default=None, help=_("Priority (0-3 or low/medium/high)."))
    p_add.add_argument("--checklist", action="append", default=None, help=_("Checklist item (repeatable)."))

    # ls
    p_ls = sub.add_parser("ls", help=_("List tasks."))
    p_ls.add_argument(
        "--view",
        choices=("inbox", "today", "upcoming", "overdue", "places", "habits", "completed", "trash"),
        default=None,
    )
    p_ls.add_argument("--trash-filter", choices=("all", "completed", "deleted"), default="all")
    p_ls.add_argument("--list", dest="list_name", default=None)
    p_ls.add_argument("--tag", default=None)
    p_ls.add_argument("--q", default=None, help=_("Search query."))
    p_ls.add_argument("--priority", type=_parse_priority, default=None)

    # show
    p_show = sub.add_parser("show", help=_("Show task details."))
    p_show.add_argument("id")

    # edit
    p_edit = sub.add_parser("edit", help=_("Edit an existing task."))
    p_edit.add_argument("id")
    p_edit.add_argument("--title", default=None)
    p_edit.add_argument("-d", "--description", default=None)
    p_edit.add_argument("--priority", type=_parse_priority, default=None)
    pin_group = p_edit.add_mutually_exclusive_group()
    pin_group.add_argument("--pin", action="store_true", default=False)
    pin_group.add_argument("--unpin", action="store_true", default=False)
    p_edit.add_argument("--due", default=None)
    p_edit.add_argument("--end", default=None)
    nag_group = p_edit.add_mutually_exclusive_group()
    nag_group.add_argument("--nag", action="store_true", default=False)
    nag_group.add_argument("--no-nag", action="store_true", default=False)
    p_edit.add_argument("--place", default=None)

    # task state actions
    for name, help_text in (
        ("done", _("Mark a task complete.")),
        ("uncheck", _("Uncheck/restore a completed task.")),
        ("skip", _("Skip the current occurrence of a recurring task.")),
        ("restore", _("Restore a task from Trash.")),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("id")

    p_snooze = sub.add_parser("snooze", help=_("Snooze a task reminder."))
    p_snooze.add_argument("id")
    p_snooze.add_argument("spec", help=_("15m, 1h, tomorrow, or ISO-8601 timestamp."))

    p_rm = sub.add_parser("rm", help=_("Move a task to Trash (or delete permanently with --hard)."))
    p_rm.add_argument("id")
    p_rm.add_argument("--hard", action="store_true")

    # checklist
    p_cl = sub.add_parser("checklist", help=_("Manage task checklist items."))
    cl_sub = p_cl.add_subparsers(dest="checklist_cmd", required=True)
    p_cl_add = cl_sub.add_parser("add")
    p_cl_add.add_argument("task_id")
    p_cl_add.add_argument("text")
    p_cl_tog = cl_sub.add_parser("toggle")
    p_cl_tog.add_argument("item_id")
    p_cl_rm = cl_sub.add_parser("rm")
    p_cl_rm.add_argument("item_id")

    # lists
    p_lists = sub.add_parser("lists", help=_("Manage task lists."))
    lists_sub = p_lists.add_subparsers(dest="lists_cmd", required=True)
    lists_sub.add_parser("ls")
    p_lists_add = lists_sub.add_parser("add")
    p_lists_add.add_argument("name")
    p_lists_add.add_argument("--color", default=None)

    # places
    p_places = sub.add_parser("places", help=_("Manage geofenced/Wi-Fi places."))
    places_sub = p_places.add_subparsers(dest="places_cmd", required=True)
    places_sub.add_parser("ls")
    places_sub.add_parser("current")
    places_sub.add_parser("known-wifi")
    p_pl_add = places_sub.add_parser("add")
    p_pl_add.add_argument("name")
    p_pl_add.add_argument("--ssid", action="append", default=None)
    p_pl_add.add_argument("--bssid", action="append", default=None)
    p_pl_add.add_argument("--lat", type=float, default=None)
    p_pl_add.add_argument("--lon", type=float, default=None)
    p_pl_add.add_argument("--radius", type=int, default=150)
    p_pl_rm = places_sub.add_parser("rm")
    p_pl_rm.add_argument("id")

    # templates
    p_tpl = sub.add_parser("templates", help=_("Manage task templates."))
    tpl_sub = p_tpl.add_subparsers(dest="templates_cmd", required=True)
    tpl_sub.add_parser("ls")
    p_tpl_save = tpl_sub.add_parser("save")
    p_tpl_save.add_argument("task_id")
    p_tpl_save.add_argument("name", nargs="?", default=None)
    p_tpl_use = tpl_sub.add_parser("use")
    p_tpl_use.add_argument("template_id")
    p_tpl_rm = tpl_sub.add_parser("rm")
    p_tpl_rm.add_argument("template_id")

    # pomodoro
    p_pomo = sub.add_parser("pomodoro", help=_("Control the Pomodoro focus timer."))
    pomo_sub = p_pomo.add_subparsers(dest="pomodoro_cmd", required=True)
    p_pomo_start = pomo_sub.add_parser("start")
    p_pomo_start.add_argument("task_id", nargs="?", default=None)
    for pomo_action in ("pause", "resume", "stop", "skip", "status"):
        pomo_sub.add_parser(pomo_action)

    # trash
    p_trash = sub.add_parser("trash", help=_("Inspect or empty Trash."))
    trash_sub = p_trash.add_subparsers(dest="trash_cmd", required=True)
    p_trash_ls = trash_sub.add_parser("ls")
    p_trash_ls.add_argument("--filter", dest="trash_filter", choices=("all", "completed", "deleted"), default="all")
    p_trash_empty = trash_sub.add_parser("empty")
    p_trash_empty.add_argument("--reason", choices=("completed", "deleted"), default=None)

    # export / import
    p_exp = sub.add_parser("export", help=_("Export tasks to json, md, or ics."))
    p_exp.add_argument("format", choices=("json", "md", "ics"))
    p_exp.add_argument("path")
    p_imp = sub.add_parser("import", help=_("Import tasks from json or ics."))
    p_imp.add_argument("format", choices=("json", "ics"))
    p_imp.add_argument("path")

    # UI & utility commands
    sub.add_parser("toggle", help=_("Toggle the PeekTabDo side panel."))
    p_open = sub.add_parser("open", help=_("Open the PeekTabDo panel to a view or task."))
    p_open.add_argument("--view", default=None)
    p_open.add_argument("--task", dest="task_id", default=None)
    sub.add_parser("quick-add", help=_("Open the Quick Add input."))
    sub.add_parser("token", help=_("Print the local HTTP API Bearer token."))
    sub.add_parser("status", help=_("Show daemon health status."))
    sub.add_parser("watch", help=_("Stream live daemon events (SSE)."))

    def _attach_json_flag(p: argparse.ArgumentParser) -> None:
        for action in p._actions:
            if isinstance(action, argparse._SubParsersAction):
                for sp in action.choices.values():
                    if "--json" not in sp._option_string_actions:
                        sp.add_argument(
                            "--json",
                            action="store_true",
                            dest="json",
                            default=argparse.SUPPRESS,
                            help=_("Output raw JSON."),
                        )
                    _attach_json_flag(sp)

    _attach_json_flag(parser)
    return parser


def _dispatch(args: argparse.Namespace, client: ApiClient) -> Any:
    cmd = args.command
    as_json = bool(args.json)

    if cmd == "token":
        tok = _read_token(args.token, token_file=args.token_file)
        if not tok:
            raise CliError(_("No API token found."))
        if as_json:
            _print_json({"token": tok})
        else:
            print(tok)
        return

    if cmd == "status":
        data = client.request_json("GET", "/v1/health")
        if as_json:
            _print_json(data)
        else:
            print(f"{data.get('app', APP_NAME)} {data.get('version', '')} — {data.get('status', 'ok')}")
            print(f"{_('Active tasks')}: {data.get('tasks_active', 0)}")
            pomo = data.get("pomodoro")
            if isinstance(pomo, dict):
                print(f"{_('Pomodoro')}: {pomo.get('phase', 'idle')} ({pomo.get('remaining_sec', 0)}s)")
        return

    if cmd == "add":
        payload: dict[str, Any] = {"text": args.text}
        if args.description is not None:
            payload["description"] = args.description
        if args.list_name is not None:
            payload["list"] = args.list_name
        if args.due is not None:
            payload["due_at"] = args.due
        if args.end is not None:
            payload["end_at"] = args.end
        if args.place is not None:
            payload["place"] = args.place
        if args.nag:
            payload["nag_enabled"] = True
        if args.priority is not None:
            payload["priority"] = args.priority
        if args.checklist:
            payload["checklist"] = args.checklist
        data = client.request_json("POST", "/v1/tasks", body=payload)
        if as_json:
            _print_json(data)
        else:
            print(_format_task_line(data))
        return

    if cmd == "ls":
        query = {
            "view": args.view,
            "trash_filter": args.trash_filter if args.view == "trash" else None,
            "list": args.list_name,
            "tag": args.tag,
            "q": args.q,
            "priority": args.priority,
        }
        data = client.request_json("GET", "/v1/tasks", query=query)
        tasks = data.get("tasks", [])
        if as_json:
            _print_json(data)
        elif not tasks:
            print(_("No tasks found."))
        else:
            for t in tasks:
                print(_format_task_line(t))
        return

    if cmd == "show":
        data = client.request_json("GET", f"/v1/tasks/{_seg(args.id)}")
        if as_json:
            _print_json(data)
        else:
            _print_task_detail(data)
        return

    if cmd == "edit":
        patch: dict[str, Any] = {}
        if args.title is not None:
            patch["title"] = args.title
        if args.description is not None:
            patch["description"] = args.description
        if args.priority is not None:
            patch["priority"] = args.priority
        if args.pin:
            patch["pinned"] = True
        elif args.unpin:
            patch["pinned"] = False
        if args.due is not None:
            patch["due_at"] = None if args.due == "" else args.due
        if args.end is not None:
            patch["end_at"] = None if args.end == "" else args.end
        if args.nag:
            patch["nag_enabled"] = True
        elif args.no_nag:
            patch["nag_enabled"] = False
        if args.place is not None:
            patch["place"] = None if args.place == "" else args.place
        data = client.request_json("PATCH", f"/v1/tasks/{_seg(args.id)}", body=patch)
        if as_json:
            _print_json(data)
        else:
            print(_format_task_line(data))
        return

    if cmd == "done":
        data = client.request_json("POST", f"/v1/tasks/{_seg(args.id)}/complete")
        _print_json(data) if as_json else print(_format_task_line(data))
        return

    if cmd == "uncheck":
        data = client.request_json("POST", f"/v1/tasks/{_seg(args.id)}/uncheck")
        _print_json(data) if as_json else print(_format_task_line(data))
        return

    if cmd == "skip":
        data = client.request_json("POST", f"/v1/tasks/{_seg(args.id)}/skip")
        _print_json(data) if as_json else print(_format_task_line(data))
        return

    if cmd == "restore":
        data = client.request_json("POST", f"/v1/tasks/{_seg(args.id)}/restore")
        _print_json(data) if as_json else print(_format_task_line(data))
        return

    if cmd == "snooze":
        data = client.request_json("POST", f"/v1/tasks/{_seg(args.id)}/snooze", body={"until": args.spec})
        if as_json:
            _print_json(data)
        else:
            print(_("Snoozed until {ts}.").format(ts=data.get("snoozed_until", "")))
        return

    if cmd == "rm":
        query = {"hard": "1"} if args.hard else None
        data = client.request_json("DELETE", f"/v1/tasks/{_seg(args.id)}", query=query)
        if as_json:
            _print_json(data)
        else:
            print(_("Task permanently deleted.") if args.hard else _("Task moved to Trash."))
        return

    if cmd == "checklist":
        sub_cmd = args.checklist_cmd
        if sub_cmd == "add":
            data = client.request_json(
                "POST", f"/v1/tasks/{_seg(args.task_id)}/checklist", body={"text": args.text}
            )
            if as_json:
                _print_json(data)
            else:
                print(f"[ ] {data['id'][:8]} {data['text']}")
        elif sub_cmd == "toggle":
            data = client.request_json(
                "PATCH", f"/v1/checklist/{_seg(args.item_id)}", body={"toggle": True}
            )
            if as_json:
                _print_json(data)
            else:
                mark = "x" if data.get("checked") else " "
                print(f"[{mark}] {data['id'][:8]} {data['text']}")
        elif sub_cmd == "rm":
            data = client.request_json("DELETE", f"/v1/checklist/{_seg(args.item_id)}")
            _print_json(data) if as_json else print(_("Checklist item removed."))
        return

    if cmd == "lists":
        if args.lists_cmd == "ls":
            data = client.request_json("GET", "/v1/lists")
            if as_json:
                _print_json(data)
            else:
                for lst in data.get("lists", []):
                    default_mark = f" ({_('default')})" if lst.get("is_default") else ""
                    print(f"{lst['id'][:8]}  {lst['name']}{default_mark}")
        elif args.lists_cmd == "add":
            body: dict[str, Any] = {"name": args.name}
            if args.color:
                body["color"] = args.color
            data = client.request_json("POST", "/v1/lists", body=body)
            _print_json(data) if as_json else print(f"{data['id'][:8]}  {data['name']}")
        return

    if cmd == "places":
        sub_cmd = args.places_cmd
        if sub_cmd == "ls":
            data = client.request_json("GET", "/v1/places")
            if as_json:
                _print_json(data)
            else:
                places = data.get("places", [])
                if not places:
                    print(_("No places configured."))
                for place in places:
                    ssids = ", ".join(place.get("wifi_ssids") or [])
                    print(f"{place['id'][:8]}  {place['name']}  {ssids}")
        elif sub_cmd == "current":
            data = client.request_json("GET", "/v1/places/current")
            if as_json:
                _print_json(data)
            else:
                wifi = data.get("wifi") or {}
                print(f"{_('Wi-Fi')}: {wifi.get('ssid') or '-'} ({wifi.get('bssid') or '-'})")
                names = [p["name"] for p in (data.get("matched_places") or [])]
                print(f"{_('Matched places')}: {', '.join(names) if names else '-'}")
        elif sub_cmd == "known-wifi":
            data = client.request_json("GET", "/v1/places/known-wifi")
            if as_json:
                _print_json(data)
            else:
                for net in data.get("networks", []):
                    star = "*" if net.get("active") else " "
                    print(f"{star} {net.get('ssid', '')}  {net.get('bssid') or ''}")
        elif sub_cmd == "add":
            body = {
                "name": args.name,
                "wifi_ssids": args.ssid or [],
                "wifi_bssids": args.bssid or [],
                "latitude": args.lat,
                "longitude": args.lon,
                "radius_m": args.radius,
            }
            data = client.request_json("POST", "/v1/places", body=body)
            _print_json(data) if as_json else print(f"{data['id'][:8]}  {data['name']}")
        elif sub_cmd == "rm":
            data = client.request_json("DELETE", f"/v1/places/{_seg(args.id)}")
            _print_json(data) if as_json else print(_("Place removed."))
        return

    if cmd == "templates":
        sub_cmd = args.templates_cmd
        if sub_cmd == "ls":
            data = client.request_json("GET", "/v1/templates")
            if as_json:
                _print_json(data)
            else:
                templates = data.get("templates", [])
                if not templates:
                    print(_("No templates saved."))
                for tpl in templates:
                    print(f"{tpl['id'][:8]}  {tpl['name']}")
        elif sub_cmd == "save":
            body = {"name": args.name} if args.name else {}
            data = client.request_json("POST", f"/v1/tasks/{_seg(args.task_id)}/save-template", body=body)
            _print_json(data) if as_json else print(f"{data['id'][:8]}  {data['name']}")
        elif sub_cmd == "use":
            data = client.request_json("POST", f"/v1/templates/{_seg(args.template_id)}/use")
            _print_json(data) if as_json else print(_format_task_line(data))
        elif sub_cmd == "rm":
            data = client.request_json("DELETE", f"/v1/templates/{_seg(args.template_id)}")
            _print_json(data) if as_json else print(_("Template removed."))
        return

    if cmd == "pomodoro":
        sub_cmd = args.pomodoro_cmd
        if sub_cmd == "status":
            data = client.request_json("GET", "/v1/pomodoro/status")
        elif sub_cmd == "start":
            body = {"task_id": args.task_id} if args.task_id else {}
            data = client.request_json("POST", "/v1/pomodoro/start", body=body)
        else:
            data = client.request_json("POST", f"/v1/pomodoro/{_seg(sub_cmd)}")
        if as_json:
            _print_json(data)
        else:
            state_label = (
                _("paused")
                if data.get("paused")
                else (_("running") if data.get("running") else _("idle"))
            )
            print(
                f"{data.get('phase', 'idle')}  "
                f"{data.get('remaining_sec', 0)}s  "
                f"({state_label})"
            )
        return

    if cmd == "trash":
        if args.trash_cmd == "ls":
            data = client.request_json(
                "GET", "/v1/tasks", query={"view": "trash", "trash_filter": args.trash_filter}
            )
            if as_json:
                _print_json(data)
            else:
                tasks = data.get("tasks", [])
                if not tasks:
                    print(_("Trash is empty."))
                for t in tasks:
                    print(_format_task_line(t))
        elif args.trash_cmd == "empty":
            body = {"reason": args.reason} if args.reason else {}
            data = client.request_json("POST", "/v1/trash/empty", body=body)
            if as_json:
                _print_json(data)
            else:
                print(_("Deleted {n} trashed tasks.").format(n=data.get("deleted", 0)))
        return

    if cmd == "export":
        _status, _ctype, content = client.request_raw(
            "GET", "/v1/export", query={"format": args.format}
        )
        if args.path == "-":
            sys.stdout.write(content)
        else:
            out_path = Path(args.path).expanduser()
            atomic_write_text(out_path, content, mode=0o600)
            if as_json:
                _print_json({"ok": True, "format": args.format, "path": str(out_path)})
            else:
                print(_("Exported {fmt} to {path}.").format(fmt=args.format, path=out_path))
        return

    if cmd == "import":
        if args.path == "-":
            raw_bytes = sys.stdin.buffer.read(_MAX_IMPORT_BYTES + 1)
            if len(raw_bytes) > _MAX_IMPORT_BYTES:
                raise CliError(_("Import input exceeds maximum size of 10 MiB."))
            content = raw_bytes.decode("utf-8")
        else:
            imp_path = Path(args.path).expanduser()
            if imp_path.stat().st_size > _MAX_IMPORT_BYTES:
                raise CliError(_("Import file exceeds maximum size of 10 MiB."))
            content = imp_path.read_text(encoding="utf-8")
        data = client.request_json(
            "POST", "/v1/import", body={"format": args.format, "content": content}
        )
        if as_json:
            _print_json(data)
        else:
            print(_("Import complete: {counts}").format(counts=data.get("counts", {})))
        return

    if cmd == "toggle":
        data = client.request_json("POST", "/v1/ui/toggle")
        _print_json(data) if as_json else print(_("Panel toggled."))
        return

    if cmd == "open":
        body = {}
        if args.view:
            body["view"] = args.view
        if args.task_id:
            body["task_id"] = args.task_id
        data = client.request_json("POST", "/v1/ui/open", body=body)
        _print_json(data) if as_json else print(_("Panel opened."))
        return

    if cmd == "quick-add":
        data = client.request_json("POST", "/v1/ui/quick-add")
        _print_json(data) if as_json else print(_("Quick Add opened."))
        return

    if cmd == "watch":
        for event_type, payload in client.stream_events():
            if as_json:
                print(json.dumps({"event": event_type, "data": payload}, ensure_ascii=False), flush=True)
            else:
                print(f"{event_type}: {json.dumps(payload, ensure_ascii=False)}", flush=True)
        return


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point for the peektabdo CLI executable."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    client = None
    try:
        if args.token:
            print(
                _("Warning: --token exposes secrets in process listings; prefer PEEKTABDO_API_TOKEN or --token-file."),
                file=sys.stderr,
            )
        if args.command != "token":
            client = ApiClient(
                socket_path=args.socket,
                http_url=args.http,
                token=args.token,
                token_file=args.token_file,
            )
        else:
            client = None
        _dispatch(args, client)  # type: ignore[arg-type]
        return 0
    except CliError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
