# PeekTabDo

[![CI](https://github.com/VibedDonuts/peektabdo/actions/workflows/ci.yml/badge.svg)](https://github.com/VibedDonuts/peektabdo/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)

**Author:** AtomicDonuts  
**License:** MIT  
**Version:** 0.1.0

**PeekTabDo** is a native GTK4 / Libadwaita side-tab To-Do and Reminder drawer built for Linux Wayland desktops (tested on Linux Mint / Cinnamon Wayland with `gtk4-layer-shell`).

Instead of desktop widgets or floating sticky notes, PeekTabDo keeps a single slim translucent tab peeking from your chosen screen edge (`right` by default, configurable to `left`, `top`, or `bottom`). Click or swipe inward to slide open your task drawer — or click **Pin** to detach it into a movable, resizable window whenever you need to see what is underneath.

## Features

- **Peeking Side-Tab Handle**: Translucent layer-shell overlay tab (`exclusive_zone=0`, never shifts maximized windows) with smooth hover thickening, swipe/click activation, live settings preview, and customizable status indicators (glowing outline with optional soft halo, micro dot, or off) for urgent/overdue/Nag alerts and active Pomodoro timers.
- **Smooth Slide Drawer & Movable Pin Mode**: GPU-accelerated slide-in and slide-out transitions; click **Pin** to detach into a native movable and resizable window, and unpin to snap right back to the screen edge at its original size.
- **Natural Language Quick Add + Full-Detail Editor**: Instant token preview chips (`in 20 sec`, `tomorrow at 18:30`, `Friday 2pm-4pm`, `every weekday`, `every 14 days after completion`, `#tag`, `*list`, `@place`, `!high`, `!!nag`), unsaved draft memory, expandable description, plus a dedicated **New detailed task** button that opens the full editor pre-filled with your typed text.
- **Tasks, Checklists & Reordering**: Editable title, multi-line description with automatic clickable URL chips, inline expandable checklists with progress bar, `All day` toggle, vertical drag-and-drop reordering, tags, priority, pinning, and file/URL attachments.
- **Customizable Smart Views**: `Today`, `Upcoming`, `Inbox`, `Places`, `Habits`, `Lists`, `Completed`, and `Trash` (with `All | Completed | Deleted` filters and 5-second Undo toasts). Hide or reorder tabs in **Settings → Tasks → View Tabs**, and scroll the bar with the mouse wheel.
- **Mint Calendar (Clockenstein) Integration**: Automatically mirrors dated reminders into a read-only local `PeekTabDo` calendar inside Linux Mint's Clockenstein Calendar (`reminders=0` so there are no double notifications, 15-minute default duration clamped to midnight, plain bulleted checklists without sync churn, configurable completed-task retention, and per-task `Occurrences in Calendar` control).
- **Persistent Nag Alerts & Custom Snooze**: Repeat urgent reminders until handled, customize 1–4 snooze presets (`5m`, `15m`, `1h`, `2d`, `tonight`, `tomorrow`), optionally resume Nag after snooze, and get brief action confirmations plus a snooze badge on the task row.
- **Recurrence & Habits**: RFC 5545 `RRULE` support, calendar vs. after-completion modes, streak tracking, and skip occurrence.
- **Places & Wi-Fi Triggers**: Trigger reminders when entering or leaving places matched by Wi-Fi SSID/BSSID (via NetworkManager) or optional GeoClue2 coordinates. IP geolocation fallback is disabled by default.
- **Pomodoro Timer & Templates**: Integrated focus / short break / long break timer bar, plus one-click reusable task templates.
- **Automation & Extensibility**: Unix socket & loopback REST/SSE API (`127.0.0.1:18742`, Bearer token protected), CLI (`peektabdo`), Session D-Bus (`io.github.atomicdonuts.PeekTabDo`), private `0600` JSON/iCalendar/Markdown import & export, and plugin-ready sync architecture.

## Architecture

- **`peektabdo-daemon`**: Background service owning SQLite persistence (WAL, `0600` permissions), Mint Calendar mirroring, reminder/Nag scheduler, Pomodoro engine, NetworkManager/GeoClue2 place monitoring, D-Bus service, and REST/SSE server.
- **`peektabdo-ui`**: Native GTK4 / Libadwaita UI communicating asynchronously with the daemon over its Unix domain socket and subscribing to live Server-Sent Events (`/v1/events`).
- **`peektabdo`**: Command-line client for scripting, global shortcuts, and terminal workflows.

## Installation

### 1. Install system dependencies

On Linux Mint / Ubuntu / Debian (using `nala`):

```bash
sudo nala install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libgtk4-layer-shell0 python3-dateutil python3-icalendar python3-aiohttp
```

*(Optional for system keyring sync credentials: `gir1.2-secret-1`. For Wi-Fi triggers: NetworkManager `nmcli`.)*

### 2. Clone and install (no `sudo` required)

```bash
git clone https://github.com/VibedDonuts/peektabdo.git
cd peektabdo
./install.sh --enable
```

Installer options:
- `./install.sh --enable` — install wrappers and enable/start systemd user services immediately.
- `./install.sh --no-enable` — install wrappers and units without starting them.
- `./install.sh --uninstall` — disable services and remove wrappers/units (preserves user data under `~/.local/share/peektabdo` and `~/.config/peektabdo`).

## Cinnamon Keyboard Shortcuts

Open **System Settings → Keyboard → Shortcuts → Custom Shortcuts** and add:

| Name | Command |
|------|---------|
| Toggle PeekTabDo | `~/.local/bin/peektabdo toggle` |
| PeekTabDo Quick Add | `~/.local/bin/peektabdo quick-add` |

## Local REST & SSE API

Loopback HTTP is enabled by default on `127.0.0.1:18742` and requires the auto-generated Bearer token stored at `~/.config/peektabdo/api.token` (mode `0600`). You can copy it directly from **Settings → API & About**.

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

### CLI examples

```bash
peektabdo status
peektabdo ls --view today --json
peektabdo add "Buy milk tomorrow #Groceries" -d "Whole milk 1L" --checklist "Milk" --checklist "Bread" --json
peektabdo watch
```

## Configuration & Storage

- **Configuration**: `~/.config/peektabdo/config.json` (mode `0600`)
- **API Token**: `~/.config/peektabdo/api.token` (mode `0600`)
- **Database**: `~/.local/share/peektabdo/peektabdo.db` (mode `0600`)

## Development & Testing

```bash
python3 -m pip install -e ".[dev]"
python3 -m compileall -q peektabdo
python3 -m pytest -v
bash -n install.sh
```

Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for the `dev` → `main` branch workflow.

## Internationalization (i18n)

All user-facing strings are wrapped in `gettext` (`_()` and `ngettext()`). The template catalog is located at `po/peektabdo.pot`.

```bash
mkdir -p po/locale/it/LC_MESSAGES
msginit -i po/peektabdo.pot -o po/it.po -l it
msgfmt po/it.po -o po/locale/it/LC_MESSAGES/peektabdo.mo
```

## License

MIT License — Copyright (c) 2026 AtomicDonuts.
