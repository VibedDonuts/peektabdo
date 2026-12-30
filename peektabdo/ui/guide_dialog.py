"""In-drawer Features & Guide view summarizing everything PeekTabDo can do.

Author: AtomicDonuts
"""

from __future__ import annotations

from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # type: ignore

from ..i18n import _


class GuideView(Gtk.Box):
    """Concise, scannable in-drawer guide to PeekTabDo features and shortcuts."""

    def __init__(
        self,
        *,
        on_back: Callable[[], None],
        on_open_settings: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._on_back = on_back
        self._on_open_settings = on_open_settings
        self._build_ui()

    @staticmethod
    def _add_item(group: Adw.PreferencesGroup, title: str, subtitle: str) -> None:
        row = Adw.ActionRow(
            title=GLib.markup_escape_text(title),
            subtitle=GLib.markup_escape_text(subtitle),
        )
        group.add(row)

    def _build_ui(self) -> None:
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.add_css_class("edge-subview-header")

        back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        back_btn.add_css_class("flat")
        back_btn.set_tooltip_text(_("Back (Esc)"))
        back_btn.connect("clicked", lambda _b: self._on_back())
        header.append(back_btn)

        title = Gtk.Label(label=_("Features & Guide"), xalign=0.0)
        title.add_css_class("edge-drawer-title")
        title.set_hexpand(True)
        header.append(title)
        hdr_handle = Gtk.WindowHandle()
        hdr_handle.set_child(header)
        self.append(hdr_handle)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        body.set_margin_start(14)
        body.set_margin_end(14)
        body.set_margin_top(12)
        body.set_margin_bottom(18)

        # 1. Edge Panel & Controls
        g_panel = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Edge Panel & Controls")))
        self._add_item(
            g_panel,
            _("Open & Close"),
            _("Click or swipe the edge handle inward. Press Esc or click outside to close."),
        )
        self._add_item(
            g_panel,
            _("Pin Panel (Movable Window)"),
            _("Toggle the pin icon in the header to detach the drawer into a movable, resizable window. Unpin to snap back to the edge."),
        )
        self._add_item(
            g_panel,
            _("Handle Status Indicator"),
            _("Glowing outline & optional halo (or micro dot / off) signals overdue/Nag alerts or active Pomodoro timers."),
        )
        self._add_item(
            g_panel,
            _("Global Shortcuts"),
            _("Bind Super+T to 'peektabdo toggle' and Super+Shift+T to 'peektabdo quick-add' in Cinnamon keyboard settings."),
        )
        body.append(g_panel)

        # 2. Quick Add Smart Syntax (NLP)
        g_nlp = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Quick Add Smart Syntax (NLP)")))
        self._add_item(
            g_nlp,
            _("Dates & Times"),
            _("Examples: 'in 20 sec', 'in 15 min', 'tomorrow at 18:30', 'Friday 2pm-4pm', '2026-12-31'."),
        )
        self._add_item(
            g_nlp,
            _("Repeating Schedules"),
            _("Examples: 'every day at 09:00', 'weekdays', 'every 14 days after completion', 'every 15th'."),
        )
        self._add_item(
            g_nlp,
            _("Tags, Lists & Places"),
            _("Use #tag for tags, *ListName to choose a list, and @PlaceName to attach a Wi-Fi/location trigger."),
        )
        self._add_item(
            g_nlp,
            _("Priority & Nag Mode"),
            _("Use !low, !med, !high for priority and !!nag for persistent repeating alerts."),
        )
        self._add_item(
            g_nlp,
            _("New Detailed Task"),
            _("Click the full-editor button next to Quick Add to create a task with all fields (pre-filling any typed NLP text)."),
        )
        self._add_item(
            g_nlp,
            _("Custom View Tabs"),
            _("Hide or reorder Today, Upcoming, Inbox, and other tabs in Settings → Tasks → View Tabs. Use the mouse wheel to scroll the bar."),
        )
        self._add_item(
            g_nlp,
            _("Unsaved Draft Memory"),
            _("Text typed in Quick Add or the task editor stays saved if you close the drawer; use the clear icon to discard it."),
        )
        body.append(g_nlp)

        # 3. Tasks, Checklists & Reordering
        g_tasks = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Tasks, Checklists & Reordering")))
        self._add_item(
            g_tasks,
            _("Descriptions & Clickable Links"),
            _("Add multi-line notes; URLs automatically appear as clickable chips inside the task editor."),
        )
        self._add_item(
            g_tasks,
            _("Nested Checklists"),
            _("Add subtasks inside any reminder, track progress inline, and check items without opening the editor."),
        )
        self._add_item(
            g_tasks,
            _("All Day Toggle"),
            _("Flip 'All day' above Start/End times in the editor to hide clock pickers for date-only reminders."),
        )
        self._add_item(
            g_tasks,
            _("Vertical Drag & Drop"),
            _("Drag any task row vertically (outside buttons) to manually reorder your list across priorities."),
        )
        self._add_item(
            g_tasks,
            _("Completed-to-Trash & Undo"),
            _("Completed tasks move to Trash with a 'Completed' badge and 5s Undo (toggleable in Settings → Tasks)."),
        )
        body.append(g_tasks)

        # 4. Notifications, Snooze & Nag Mode
        g_notif = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Notifications, Snooze & Nag Mode")))
        self._add_item(
            g_notif,
            _("Interactive Action Buttons"),
            _("Notifications include Complete, customizable Snooze presets, and Open directly to the task editor."),
        )
        self._add_item(
            g_notif,
            _("Custom Snooze Presets"),
            _("Choose 1 to 4 buttons (e.g. 5m, 15m, 1h, 2d, tonight, tomorrow) in Settings → Tasks → Notifications & Snooze."),
        )
        self._add_item(
            g_notif,
            _("Confirmation & Snooze Badge"),
            _("Clicking an action closes the banner, shows a brief confirmation, and adds a 💤 HH:MM badge on the task."),
        )
        self._add_item(
            g_notif,
            _("Persistent Nag Mode"),
            _("Urgent reminders repeat until handled. Optionally keep Nag active after a snooze expires."),
        )
        body.append(g_notif)

        # 5. Habits, Pomodoro, Mint Calendar & Templates
        g_prod = Adw.PreferencesGroup(
            title=GLib.markup_escape_text(_("Habits, Pomodoro, Mint Calendar & Templates"))
        )
        self._add_item(
            g_prod,
            _("Habit Streaks & Skip"),
            _("Completing a recurring task resets its checklist and grows its 🔥 streak; Skip advances without resetting it."),
        )
        self._add_item(
            g_prod,
            _("Pomodoro Focus Bar"),
            _("Press play on any task to start focus/break cycles with Pause, Resume, Skip, and Stop controls."),
        )
        self._add_item(
            g_prod,
            _("Mint Calendar Sync"),
            _("Dated reminders mirror into a read-only 'PeekTabDo' calendar in Mint Calendar with no double alerts. Control completed tasks and recurrence preview ('Occurrences in Calendar') in Settings → Tasks → Mint Calendar."),
        )
        self._add_item(
            g_prod,
            _("Reusable Templates"),
            _("Save any task as a template from the editor; reuse it from Quick Add or Settings → Tasks → Saved Templates."),
        )
        self._add_item(
            g_prod,
            _("File & URL Attachments"),
            _("Attach web links or local files inside the task editor. Executable scripts open their folder for safety."),
        )
        body.append(g_prod)

        # 6. Places & Wi-Fi Triggers
        g_places = Adw.PreferencesGroup(title=GLib.markup_escape_text(_("Places & Wi-Fi Triggers")))
        self._add_item(
            g_places,
            _("Location-Based Reminders"),
            _("Save Wi-Fi SSIDs/BSSIDs or geofences in Settings → Focus & Wi-Fi → Saved Places & Wi-Fi Networks."),
        )
        self._add_item(
            g_places,
            _("Enter / Leave Triggers"),
            _("Bind reminders to fire On Enter, On Leave, or Both with debounce to avoid duplicate alerts."),
        )
        body.append(g_places)

        # 7. Import/Export, Sync & Automation
        g_auto = Adw.PreferencesGroup(
            title=GLib.markup_escape_text(_("Import/Export, Sync & Automation"))
        )
        self._add_item(
            g_auto,
            _("Private Import & Export"),
            _("Export/import JSON, Markdown, or .ics from Settings → API & About (saved with private 0600 permissions)."),
        )
        self._add_item(
            g_auto,
            _("Plugin Sync Ready"),
            _("Built with a provider sync engine and change log ready for CalDAV, Google Tasks, or custom backends."),
        )
        self._add_item(
            g_auto,
            _("CLI, REST/SSE & D-Bus"),
            _("Control tasks from scripts or future assistants via 'peektabdo --json', 'peektabdo watch', localhost REST, and D-Bus."),
        )
        body.append(g_auto)

        if self._on_open_settings is not None:
            open_btn = Gtk.Button(label=_("Open Settings"))
            open_btn.add_css_class("suggested-action")
            open_btn.set_margin_top(4)
            open_btn.connect("clicked", lambda _b: self._on_open_settings())
            body.append(open_btn)

        scroll.set_child(body)
        self.append(scroll)
