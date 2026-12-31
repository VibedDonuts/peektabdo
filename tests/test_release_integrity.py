"""Release integrity tests for metadata consistency, legacy ICS import, headless CI, and gettext POT.

Author: AtomicDonuts
"""

from __future__ import annotations

import configparser
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

from icalendar import Calendar

from peektabdo import app_meta
from peektabdo.db import Database
from peektabdo.io_formats import (
    ALL_DAY_PROP,
    CHECKLIST_PROP,
    END_PROP,
    IS_HABIT_PROP,
    LIST_PROP,
    PINNED_PROP,
    RECURRENCE_MODE_PROP,
    TRASHED_REASON_PROP,
    export_ics,
    import_ics,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _parse_systemd_unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # preserve case of unit keys
    parser.read(path, encoding="utf-8")
    return parser


def _discover_non_ui_modules() -> list[str]:
    pkg_root = REPO_ROOT / "peektabdo"
    modules: list[str] = []
    for py_file in sorted(pkg_root.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT)
        if rel.parts[:2] == ("peektabdo", "ui"):
            continue
        if py_file.name == "__init__.py":
            mod_name = ".".join(rel.parts[:-1])
        else:
            mod_name = ".".join((*rel.parts[:-1], py_file.stem))
        modules.append(mod_name)
    return modules


def test_metadata_consistency_across_packaging_and_services() -> None:
    pyproject_path = REPO_ROOT / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = pyproject["project"]

    expected_repo_url = "https://github.com/VibedDonuts/peektabdo"
    assert app_meta.AUTHOR == "AtomicDonuts"
    assert app_meta.GETTEXT_DOMAIN == app_meta.SLUG
    assert app_meta.CLI_NAME == app_meta.SLUG

    # pyproject.toml checks
    assert project["name"] == app_meta.SLUG
    assert project["version"] == app_meta.VERSION
    assert project["description"] == app_meta.DESCRIPTION
    assert any(a.get("name") == app_meta.AUTHOR for a in project.get("authors", []))

    urls = project.get("urls", {})
    assert urls.get("Homepage") == expected_repo_url
    assert urls.get("Repository") == expected_repo_url
    assert urls.get("Issues") == f"{expected_repo_url}/issues"
    assert urls.get("Changelog") == f"{expected_repo_url}/blob/main/CHANGELOG.md"

    scripts = project.get("scripts", {})
    assert scripts.get(app_meta.CLI_NAME) == f"{app_meta.SLUG}.cli:main"
    assert scripts.get(f"{app_meta.SLUG}-daemon") == f"{app_meta.SLUG}.daemon:main"
    assert scripts.get(f"{app_meta.SLUG}-ui") == f"{app_meta.SLUG}.ui.app:main"

    # install.sh checks
    install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert f"# Author: {app_meta.AUTHOR}" in install_sh
    assert app_meta.APP_NAME in install_sh
    assert 'LAYER_SHELL_SONAME="libgtk4-layer-shell.so.0"' in install_sh
    assert "ldconfig -p" in install_sh
    assert "io.github.atomicdonuts.PeekTabDo.desktop" in install_sh
    assert "Icon=io.github.atomicdonuts.PeekTabDo" in install_sh
    assert "io.github.atomicdonuts.PeekTabDo.png" in install_sh
    assert f"${{BIN_DIR}}/{app_meta.CLI_NAME}" in install_sh
    assert f"${{BIN_DIR}}/{app_meta.SLUG}-daemon" in install_sh
    assert f"${{BIN_DIR}}/{app_meta.SLUG}-ui" in install_sh
    assert f"python3 -m {app_meta.SLUG}.cli" in install_sh
    assert f"python3 -m {app_meta.SLUG}.daemon" in install_sh
    assert f"python3 -m {app_meta.SLUG}.ui.app" in install_sh
    assert f"{app_meta.SLUG}-daemon.service" in install_sh
    assert f"{app_meta.SLUG}-ui.service" in install_sh
    assert f"~/.local/share/{app_meta.SLUG}" in install_sh
    assert f"~/.config/{app_meta.SLUG}" in install_sh

    # systemd unit checks
    daemon_unit_path = REPO_ROOT / "systemd" / f"{app_meta.SLUG}-daemon.service"
    ui_unit_path = REPO_ROOT / "systemd" / f"{app_meta.SLUG}-ui.service"
    assert daemon_unit_path.is_file()
    assert ui_unit_path.is_file()

    daemon_unit = _parse_systemd_unit(daemon_unit_path)
    assert app_meta.APP_NAME in daemon_unit["Unit"]["Description"]
    assert daemon_unit["Service"]["ExecStart"] == f"%h/.local/bin/{app_meta.SLUG}-daemon"
    assert daemon_unit["Service"]["UMask"] == "0077"
    assert daemon_unit["Service"]["NoNewPrivileges"] == "yes"

    ui_unit = _parse_systemd_unit(ui_unit_path)
    assert app_meta.APP_NAME in ui_unit["Unit"]["Description"]
    assert f"{app_meta.SLUG}-daemon.service" in ui_unit["Unit"]["After"].split()
    assert f"{app_meta.SLUG}-daemon.service" in ui_unit["Unit"]["Wants"].split()
    assert ui_unit["Service"]["ExecStart"] == f"%h/.local/bin/{app_meta.SLUG}-ui"


def test_legacy_ics_x_edge_todo_import_and_new_export(tmp_path: Path) -> None:
    checklist_payload = [
        {"id": "cl-1", "text": "Verify migration", "checked": True, "position": 0},
        {"id": "cl-2", "text": "Check export prefix", "checked": False, "position": 1},
    ]
    checklist_json = json.dumps(checklist_payload, separators=(",", ":"))
    legacy_ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//AtomicDonuts//EdgeTodo//EN",
            "BEGIN:VTODO",
            "UID:legacy-task-1",
            "SUMMARY:Migrated legacy task",
            "DESCRIPTION:Imported from legacy X-EDGE-TODO properties.",
            "STATUS:COMPLETED",
            "PRIORITY:1",
            "DUE;VALUE=DATE:20270615",
            "RRULE:FREQ=WEEKLY;BYDAY=MO",
            "CATEGORIES:migration,release",
            "X-EDGE-TODO-ALL-DAY:1",
            "X-EDGE-TODO-END:2027-06-15T11:30:00+00:00",
            "X-EDGE-TODO-RECURRENCE-MODE:completion",
            "X-EDGE-TODO-TRASHED-REASON:completed",
            "X-EDGE-TODO-LIST:Legacy Work",
            "X-EDGE-TODO-IS-HABIT:1",
            "X-EDGE-TODO-PINNED:1",
            f"X-EDGE-TODO-CHECKLIST:{checklist_json}",
            "END:VTODO",
            "BEGIN:VTODO",
            "UID:precedence-task-1",
            "SUMMARY:New property wins",
            "X-PEEKTABDO-LIST:Modern List",
            "X-EDGE-TODO-LIST:Old List",
            "X-PEEKTABDO-PINNED:0",
            "X-EDGE-TODO-PINNED:1",
            "END:VTODO",
            "END:VCALENDAR",
            "",
        ]
    )

    db = Database(tmp_path / "legacy_ics.db")
    try:
        counts = import_ics(db, legacy_ics)
        assert counts["tasks"] == 2
        assert counts["created"] == 2

        task = db.get_task("legacy-task-1")
        assert task is not None
        assert task.title == "Migrated legacy task"
        assert task.description == "Imported from legacy X-EDGE-TODO properties."
        assert task.status == "trashed"
        assert task.trashed_reason == "completed"
        assert task.priority == 3
        assert task.all_day is True
        assert task.end_at == "2027-06-15T11:30:00+00:00"
        assert task.rrule == "RRULE:FREQ=WEEKLY;BYDAY=MO"
        assert task.recurrence_mode == "completion"
        assert task.is_habit is True
        assert task.pinned is True
        assert [t.name for t in task.tags] == ["migration", "release"]
        lst = db.get_list(task.list_id)
        assert lst is not None and lst.name == "Legacy Work"
        assert [(c.id, c.text, c.checked, c.position) for c in task.checklist] == [
            ("cl-1", "Verify migration", True, 0),
            ("cl-2", "Check export prefix", False, 1),
        ]

        precedence_task = db.get_task("precedence-task-1")
        assert precedence_task is not None
        assert precedence_task.pinned is False
        modern_list = db.get_list(precedence_task.list_id)
        assert modern_list is not None and modern_list.name == "Modern List"

        exported = export_ics(db, include_trashed=True)
        assert "X-EDGE-TODO-" not in exported
        assert f"-//{app_meta.AUTHOR}//{app_meta.APP_NAME}//EN" in exported

        cal = Calendar.from_ical(exported)
        by_uid = {str(v.get("UID")): v for v in cal.walk("VTODO")}
        exported_todo = by_uid["legacy-task-1"]

        assert str(exported_todo.get(ALL_DAY_PROP)) == "1"
        assert str(exported_todo.get(END_PROP)) == "2027-06-15T11:30:00+00:00"
        assert str(exported_todo.get(RECURRENCE_MODE_PROP)) == "completion"
        assert str(exported_todo.get(TRASHED_REASON_PROP)) == "completed"
        assert str(exported_todo.get(LIST_PROP)) == "Legacy Work"
        assert str(exported_todo.get(IS_HABIT_PROP)) == "1"
        assert str(exported_todo.get(PINNED_PROP)) == "1"
        exported_cl = json.loads(str(exported_todo.get(CHECKLIST_PROP)))
        assert exported_cl == checklist_payload
    finally:
        db.close()


def test_non_ui_modules_import_without_gi() -> None:
    modules = _discover_non_ui_modules()
    for required in (
        "peektabdo.daemon",
        "peektabdo.cli",
        "peektabdo.mint_calendar",
        "peektabdo.io_formats",
    ):
        assert required in modules

    script = (
        "import importlib, json, sys\n"
        "sys.modules['gi'] = None\n"
        "sys.modules['gi.repository'] = None\n"
        "modules = json.loads(sys.argv[1])\n"
        "for mod in modules:\n"
        "    importlib.import_module(mod)\n"
        "assert sys.modules['gi'] is None\n"
        "print(f'OK:{len(modules)}')\n"
    )
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(REPO_ROOT)

    proc = subprocess.run(
        [sys.executable, "-c", script, json.dumps(modules)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"Headless import failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert proc.stdout.strip() == f"OK:{len(modules)}"


def test_pot_template_exists_and_has_valid_header() -> None:
    pot_path = REPO_ROOT / "po" / f"{app_meta.GETTEXT_DOMAIN}.pot"
    assert pot_path.is_file()
    content = pot_path.read_text(encoding="utf-8")
    assert content.strip()

    # Inspect only the header block (before the first non-header msgid entry)
    header = content.split("\n\n", 1)[0]
    assert app_meta.APP_NAME in header
    assert app_meta.AUTHOR in header
    assert f"Copyright (C) YEAR {app_meta.AUTHOR}" in header
    assert f'"Project-Id-Version: {app_meta.APP_NAME} {app_meta.VERSION}\\n"' in header
    assert '"MIME-Version: 1.0\\n"' in header
    assert '"Content-Type: text/plain; charset=UTF-8\\n"' in header
    assert '"Content-Transfer-Encoding: 8bit\\n"' in header
    assert 'msgid ""' in header
    assert 'msgstr ""' in header


def test_branding_assets_and_icons_present() -> None:
    for rel_path in (
        "assets/banner.gif",
        "assets/banner.png",
        "assets/social-preview.png",
        "peektabdo/ui/icon.png",
    ):
        asset = REPO_ROOT / rel_path
        assert asset.is_file(), f"Missing asset: {rel_path}"
        assert asset.stat().st_size > 0, f"Empty asset: {rel_path}"

    for sz in (48, 96, 128, 256, 512):
        icon = REPO_ROOT / "assets" / "icons" / "hicolor" / f"{sz}x{sz}" / "apps" / f"{app_meta.APP_ID}.png"
        assert icon.is_file(), f"Missing icon size {sz}x{sz}: {icon}"
        assert icon.stat().st_size > 0, f"Empty icon size {sz}x{sz}: {icon}"
