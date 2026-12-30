"""Task templates management dialog.

Author: AtomicDonuts
"""

from __future__ import annotations

from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # type: ignore

from ..i18n import _, ngettext
from .client import ApiClient


class TemplatesView(Gtk.Box):
    """Inline drawer view to browse saved task templates, instantiate with one click, or delete."""

    def __init__(
        self,
        client: ApiClient,
        *,
        on_back: Callable[[], None],
        on_instantiated: Callable[[], None],
        on_toast: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._client = client
        self._on_back = on_back
        self._on_instantiated = on_instantiated
        self._on_toast = on_toast
        self._templates: list[dict[str, Any]] = []
        self._rows: list[Gtk.Widget] = []

        self._build_ui()
        self._refresh()

    def refresh(self) -> None:
        self._refresh()

    def _build_ui(self) -> None:
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.add_css_class("edge-subview-header")

        back_btn = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        back_btn.add_css_class("flat")
        back_btn.set_tooltip_text(_("Back (Esc)"))
        back_btn.connect("clicked", lambda _b: self._on_back())
        header.append(back_btn)

        title = Gtk.Label(label=_("Templates"), xalign=0.0)
        title.add_css_class("edge-drawer-title")
        title.set_hexpand(True)
        header.append(title)
        hdr_handle = Gtk.WindowHandle()
        hdr_handle.set_child(header)
        self.append(hdr_handle)

        scroll = Gtk.ScrolledWindow()
        scroll.set_vexpand(True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        body.set_margin_start(14)
        body.set_margin_end(14)
        body.set_margin_top(12)
        body.set_margin_bottom(16)

        self._group = Adw.PreferencesGroup(
            title=_("Saved Templates"),
            description=_("Save any task as a template from the task editor."),
        )
        body.append(self._group)

        scroll.set_child(body)
        self.append(scroll)

    def _toast(self, msg: str) -> None:
        if self._on_toast is not None:
            self._on_toast(msg)

    def _refresh(self) -> None:
        self._client.list_templates(self._on_loaded)

    def _on_loaded(self, data: Any, err: Optional[Exception]) -> None:
        if err is not None:
            self._toast(_("Failed to load templates"))
            return
        self._templates = data if isinstance(data, list) else (data or {}).get("templates", [])
        self._rebuild()

    def _rebuild(self) -> None:
        for r in self._rows:
            self._group.remove(r)
        self._rows.clear()

        if not self._templates:
            row = Adw.ActionRow(title=_("No templates saved yet"))
            self._group.add(row)
            self._rows.append(row)
            return

        for tmpl in self._templates:
            payload = tmpl.get("payload") if isinstance(tmpl.get("payload"), dict) else {}
            checklist = payload.get("checklist") or []
            count = len(checklist)
            subtitle = ngettext(
                "{n} checklist item",
                "{n} checklist items",
                count,
            ).format(n=count)

            row = Adw.ActionRow(
                title=str(tmpl.get("name") or _("Untitled")),
                subtitle=subtitle,
            )

            use_btn = Gtk.Button(label=_("Use"))
            use_btn.add_css_class("suggested-action")
            use_btn.set_valign(Gtk.Align.CENTER)
            use_btn.connect("clicked", lambda _b, t=tmpl: self._on_use(t))
            row.add_suffix(use_btn)

            del_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
            del_btn.add_css_class("flat")
            del_btn.add_css_class("destructive-action")
            del_btn.set_valign(Gtk.Align.CENTER)
            del_btn.set_tooltip_text(_("Delete template"))
            del_btn.connect("clicked", lambda _b, t=tmpl: self._on_delete(t))
            row.add_suffix(del_btn)

            self._group.add(row)
            self._rows.append(row)

    def _on_use(self, tmpl: dict[str, Any]) -> None:
        tid = str(tmpl.get("id") or "")
        if not tid:
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(_("Failed to create task from template"))
                return
            self._toast(_("Task created from template"))
            self._on_instantiated()

        self._client.use_template(tid, callback=_done)

    def _on_delete(self, tmpl: dict[str, Any]) -> None:
        tid = str(tmpl.get("id") or "")
        if not tid:
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(_("Failed to delete template"))
                return
            self._toast(_("Template deleted"))
            self._refresh()

        self._client.delete_template(tid, _done)


TemplatesDialog = TemplatesView
