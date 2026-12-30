# Changelog

All notable changes to **PeekTabDo** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-30

### Added
- Native GTK4 / Libadwaita peeking side-tab drawer for Linux Wayland (`gtk4-layer-shell`, `exclusive_zone=0`).
- Smooth GPU-accelerated slide-in and slide-out animations, live settings preview, customizable colors/opacity/radius, and glowing outline/halo/micro-dot/off status indicators.
- Movable and resizable **Pin** mode that temporarily detaches the drawer into a native window and snaps back to the configured edge when unpinned or closed.
- Natural language Quick Add parser with live preview chips, expandable description, unsaved draft memory, and clear confirmation popover.
- Full-detail **New Task** editor accessible next to Quick Add (pre-filling parsed NLP text, with in-memory checklists and attachments prior to creation).
- Nested inline checklists, clickable URL chips, `All day` toggle, vertical drag-and-drop reordering, Completed-to-Trash mode with 5-second Undo, and habit streaks with skip occurrence.
- Customizable Smart View tabs bar (visibility and order in **Settings → Tasks → View Tabs**, mouse-wheel horizontal scrolling).
- One-way automatic **Mint Calendar (Clockenstein)** sync into a dedicated read-only, notification-free `PeekTabDo` local calendar with smart diffing, 15-minute default duration clamped to midnight, plain bulleted checklists, and per-task recurring occurrence preview (`calendar_occurrences`).
- Customizable notification snooze presets, optional Nag resume after snooze, brief action confirmations, and snooze badges.
- Wi-Fi (NetworkManager) and optional GeoClue2 place-triggered reminders.
- Integrated Pomodoro focus timer bar, reusable task templates, and in-drawer **Features & Guide** (`?`).
- Background daemon with SQLite WAL storage (`0600`), Unix socket + loopback Bearer-authenticated REST/SSE API (`127.0.0.1:18742`), CLI (`peektabdo`), Session D-Bus (`io.github.atomicdonuts.PeekTabDo`), private JSON/iCalendar/Markdown import & export, and plugin-ready sync engine.
- Initial `gettext` i18n template (`po/peektabdo.pot`).
- GitHub Actions CI workflow, issue/PR templates, and contributor guide.
