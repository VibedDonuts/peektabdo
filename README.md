<p align="center">
  <img src="assets/banner.gif" alt="PeekTabDo — Tasks tucked neatly at your screen edge." width="100%">
</p>

# PeekTabDo

[![CI](https://github.com/VibedDonuts/peektabdo/actions/workflows/ci.yml/badge.svg)](https://github.com/VibedDonuts/peektabdo/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)

A native GTK4 / Libadwaita side-tab To-Do and Reminder drawer for Linux Wayland desktops (tested on Linux Mint 27 / Cinnamon 6.8.7 Wayland with `gtk4-layer-shell`). It keeps a slim translucent handle peeking from your chosen screen edge that slides open your task drawer on click or swipe, or detaches into a movable, resizable window whenever you pin it.

> [!WARNING]
> **Vibecoded project:** This application was written entirely with AI. Please read [About & AI Transparency](#about--ai-transparency) below for details on testing, maintenance, and contributions.

## Features

### Peeking Edge Tab & Drawer
- **Edge Handle**: Slim layer-shell overlay tab (`exclusive_zone=0`, never shifts maximized windows) configurable on `right`, `left`, `top`, or `bottom`, with smooth hover thickening, click/swipe activation, live appearance preview, and customizable status indicators (glowing outline with optional soft halo, micro dot, or off) for overdue/Nag alerts and active Pomodoro timers.
- **Smooth Slide & Pin Mode**: GPU-accelerated slide-in and slide-out transitions. Click **Pin** to detach the drawer into a native movable, resizable window whenever you need to see what is underneath; unpin to snap right back to the edge at its configured size.
- **Customizable Smart Views**: `Today`, `Upcoming`, `Inbox`, `Places`, `Habits`, `Lists`, `Completed`, and `Trash` (with `All | Completed | Deleted` filters and 5-second Undo toasts). Hide or reorder tabs under **Settings → Tasks → View Tabs**, and scroll the bar with the mouse wheel.

### Tasks, Recurrence & Focus
- **Natural Language Quick Add & Full Editor**: Live token preview chips (`in 20 sec`, `tomorrow at 18:30`, `Friday 2pm-4pm`, `every weekday`, `every 14 days after completion`, `#tag`, `*list`, `@place`, `!high`, `!!nag`), unsaved draft memory, expandable description, and a **New detailed task** button that opens the full editor pre-filled with your typed text.
- **Checklists, Ordering & Attachments**: Editable title, multi-line description with automatic clickable URL chips, inline expandable checklists with progress bar, `All day` toggle, vertical drag-and-drop reordering, tags, priority, pinning, and file/URL attachments.
- **Persistent Nag Alerts & Custom Snooze**: Repeat urgent reminders until handled, customize 1–4 snooze presets (`5m`, `15m`, `1h`, `2d`, `tonight`, `tomorrow`), optionally resume Nag after snooze, and get brief action confirmations plus a snooze badge on the task row.
- **Recurrence, Habits & Pomodoro**: RFC 5545 `RRULE` support (validated on save and API), calendar vs. after-completion modes, streak tracking with missed-period resets and skip occurrence, an integrated Pomodoro focus/break bar, and reusable one-click templates.

### Mint Calendar & Places
- **Mint Calendar (Clockenstein) Integration**: Automatically mirrors dated reminders into a read-only local `PeekTabDo` calendar inside Linux Mint's Clockenstein Calendar (`reminders=0` for zero double alerts, 15-minute default duration clamped to midnight, plain bulleted checklists without sync churn, configurable completed-task retention, and per-task `Occurrences in Calendar` control). Note that `calendar_name` and `calendar_color` in `config.json` are initial creation-time defaults; any name, color, or visibility edits you make inside Mint Calendar are preserved across syncs.
- **Places & Wi-Fi Triggers**: Trigger reminders when entering or leaving places matched by Wi-Fi SSID/BSSID (via NetworkManager) or optional GeoClue2 coordinates. IP geolocation fallback is disabled by default.

### Automation, Import/Export & Sync
- **Local APIs & CLI**: Unix domain socket and loopback REST/SSE API (`127.0.0.1:18742`, Bearer token protected), CLI (`peektabdo`), and Session D-Bus (`io.github.atomicdonuts.PeekTabDo`, toggleable with `api.dbus_enabled`).
- **Private Import & Export**: Transactional JSON and iCalendar (`.ics`) import plus Markdown/JSON/iCalendar export written with `0600` permissions (10 MiB import cap in the UI).
- **Plugin-Ready Sync Engine** *(experimental)*: Includes a `SyncEngine` architecture and reference `LocalJsonSyncProvider`, though no external cloud providers are wired into the daemon by default yet.

## Architecture

- **`peektabdo-daemon`**: Background service owning SQLite persistence (WAL, `0600` permissions), Mint Calendar mirroring, reminder/Nag scheduler, Pomodoro engine, NetworkManager/GeoClue2 place monitoring, D-Bus service, and REST/SSE server.
- **`peektabdo-ui`**: Native GTK4 / Libadwaita UI communicating asynchronously with the daemon over its Unix domain socket and subscribing to live Server-Sent Events (`/v1/events`).
- **`peektabdo`**: Command-line client for scripting, global shortcuts, and terminal workflows.

## Requirements

- A Wayland compositor supporting `zwlr_layer_surface_v1` (tested on Linux Mint 27 / Cinnamon 6.8.7 Wayland; X11 does not support layer-shell overlay anchoring)
- Python 3.11+
- Optional: `gir1.2-secret-1` (system keyring for future sync providers), NetworkManager (Wi-Fi triggers), Clockenstein Calendar (Mint Calendar mirroring)

On Linux Mint / Ubuntu / Debian, install system dependencies with `nala`:

```bash
sudo nala install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libgtk4-layer-shell0 python3-dateutil python3-icalendar python3-aiohttp
```

## Installation & Removal

`install.sh` requires no `sudo`. It installs launcher wrappers in `~/.local/bin/`, systemd user units in `~/.config/systemd/user/`, and a hidden desktop entry (`io.github.atomicdonuts.PeekTabDo.desktop`) in `~/.local/share/applications/` (for GeoClue2 integration), while resolving `libgtk4-layer-shell.so.0` dynamically across multiarch paths. Uninstalling preserves your data under `~/.local/share/peektabdo` and `~/.config/peektabdo`.

```bash
git clone https://github.com/VibedDonuts/peektabdo.git
cd peektabdo

# Install wrappers and enable/start systemd user services immediately
./install.sh --enable

# Install without enabling services
./install.sh --no-enable

# Uninstall services, units, wrappers, and desktop entry (keeps user data)
./install.sh --uninstall
```

## Usage & Keyboard Shortcuts

After starting the services, click or swipe the slim peeking tab on your screen edge to open the drawer. Use **Pin** to detach it as a movable window, or press `Esc` / click outside to close.

To bind global shortcuts in Cinnamon, open **System Settings → Keyboard → Shortcuts → Custom Shortcuts** and add:

| Name | Command |
|------|---------|
| Toggle PeekTabDo | `~/.local/bin/peektabdo toggle` |
| PeekTabDo Quick Add | `~/.local/bin/peektabdo quick-add` |

Quick CLI examples:

```bash
peektabdo status
peektabdo ls --view today --json
peektabdo add "Buy milk tomorrow #Groceries" -d "Whole milk 1L" --checklist "Milk" --checklist "Bread" --json
peektabdo watch
```

## Local API & Storage

Loopback HTTP is enabled by default on `127.0.0.1:18742` and requires the auto-generated Bearer token stored at `~/.config/peektabdo/api.token` (mode `0600`, also copyable from **Settings → API & About**).

```bash
TOKEN="$(peektabdo token)"

# List today's tasks
curl -H "Authorization: Bearer ${TOKEN}" http://127.0.0.1:18742/v1/tasks?view=today

# Create a task with natural language
curl -X POST http://127.0.0.1:18742/v1/tasks \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"text": "Buy coffee beans tomorrow 9am #home !medium"}'

# Subscribe to real-time SSE events
curl -N -H "Authorization: Bearer ${TOKEN}" http://127.0.0.1:18742/v1/events
```

Local files (all created with restrictive `0600` permissions):
- **Configuration**: `~/.config/peektabdo/config.json`
- **API Token**: `~/.config/peektabdo/api.token`
- **Database**: `~/.local/share/peektabdo/peektabdo.db` (plus `-wal` and `-shm` side files)

## Troubleshooting

- **Check daemon health and services**:
  ```bash
  peektabdo status
  systemctl --user status peektabdo-daemon.service peektabdo-ui.service
  ```
- **Inspect recent logs**:
  ```bash
  journalctl --user -u peektabdo-daemon.service -u peektabdo-ui.service -n 80 --no-pager
  ```
- **Edge tab does not anchor on screen**: Confirm you are running a Wayland session (`echo "$XDG_SESSION_TYPE"`) and that `libgtk4-layer-shell0` is installed, then re-run `./install.sh --enable` so `~/.local/bin/peektabdo-ui` picks up the correct `LD_PRELOAD` path for your architecture.

## Development & Localization

```bash
python3 -m pip install -e ".[dev]"
python3 -m compileall -q peektabdo
python3 -m pytest -v
bash -n install.sh
```

All user-facing strings are wrapped in `gettext` (`_()` and `ngettext()`), with the template catalog at `po/peektabdo.pot`:

```bash
mkdir -p po/locale/it/LC_MESSAGES
msginit -i po/peektabdo.pot -o po/it.po -l it
msgfmt po/it.po -o po/locale/it/LC_MESSAGES/peektabdo.mo
```

Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for the `dev` → `main` branch workflow.

## About & AI Transparency

This application was developed entirely with AI ("vibecoded") and is maintained under [`VibedDonuts`](https://github.com/VibedDonuts) (author attribution: `AtomicDonuts`). It started because I wanted a clean, native Wayland edge-panel To-Do drawer with CLI/API automation and Mint Calendar mirroring without desklets or sticky notes cluttering the screen.

I have personally tested the features I use day to day, though some of the extra options may not have been tested 100%. If you run into any bugs or want to fork the project to improve or rewrite things properly, you are more than welcome, and feel free to open an issue to let me know. I likely won't keep this repository actively updated on a regular basis, unless I decide to add something else I want for myself or come across a bug that needs fixing.

## License

MIT License — Copyright (c) 2026 AtomicDonuts.
