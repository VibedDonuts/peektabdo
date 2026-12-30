"""Places & Wi-Fi geofence management dialog.

Author: AtomicDonuts
"""

from __future__ import annotations

from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # type: ignore

from ..i18n import _
from .client import ApiClient


class PlacesView(Gtk.Box):
    """Inline drawer view to manage named places linked to Wi-Fi SSIDs/BSSIDs or GPS coordinates."""

    def __init__(
        self,
        client: ApiClient,
        *,
        on_back: Callable[[], None],
        on_changed: Callable[[], None],
        on_toast: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._client = client
        self._on_back = on_back
        self._on_changed = on_changed
        self._on_toast = on_toast
        self._places: list[dict[str, Any]] = []
        self._known_ssids: list[str] = []
        self._current_wifi: dict[str, Any] = {}
        self._editing_id: Optional[str] = None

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

        title = Gtk.Label(label=_("Places & Wi-Fi"), xalign=0.0)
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
        body.set_margin_bottom(16)

        # Existing places group
        self._list_group = Adw.PreferencesGroup(title=_("Saved Places"))
        body.append(self._list_group)

        # Form group
        form = Adw.PreferencesGroup(title=_("Add or Edit Place"))

        self._name_row = Adw.EntryRow(title=_("Place name"))
        form.add(self._name_row)

        self._ssids_row = Adw.EntryRow(title=_("Wi-Fi SSIDs (comma-separated)"))
        form.add(self._ssids_row)

        wifi_actions = Adw.ActionRow(
            title=_("Quick fill Wi-Fi"),
            subtitle=_("Add the currently connected network or pick a saved SSID"),
        )
        cur_btn = Gtk.Button(label=_("Use Current Wi-Fi"))
        cur_btn.set_valign(Gtk.Align.CENTER)
        cur_btn.connect("clicked", self._on_use_current_wifi)
        wifi_actions.add_suffix(cur_btn)
        form.add(wifi_actions)

        self._known_row = Adw.ComboRow(title=_("Known SSIDs"))
        add_known_btn = Gtk.Button.new_from_icon_name("list-add-symbolic")
        add_known_btn.set_valign(Gtk.Align.CENTER)
        add_known_btn.set_tooltip_text(_("Add selected SSID"))
        add_known_btn.connect("clicked", self._on_add_known_ssid)
        self._known_row.add_suffix(add_known_btn)
        form.add(self._known_row)

        self._lat_row = Adw.EntryRow(title=_("Latitude (optional)"))
        form.add(self._lat_row)

        self._lon_row = Adw.EntryRow(title=_("Longitude (optional)"))
        form.add(self._lon_row)

        self._radius_row = Adw.SpinRow.new_with_range(10, 5000, 10)
        self._radius_row.set_title(_("Radius (meters)"))
        self._radius_row.set_value(150)
        form.add(self._radius_row)

        body.append(form)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        clear_btn = Gtk.Button(label=_("New Place"))
        clear_btn.connect("clicked", lambda _b: self._reset_form())
        btn_row.append(clear_btn)

        self._save_btn = Gtk.Button(label=_("Save Place"))
        self._save_btn.add_css_class("suggested-action")
        self._save_btn.set_hexpand(True)
        self._save_btn.connect("clicked", self._on_save)
        btn_row.append(self._save_btn)
        body.append(btn_row)

        scroll.set_child(body)
        self.append(scroll)

    def _toast(self, msg: str) -> None:
        if self._on_toast is not None:
            self._on_toast(msg)

    def _refresh(self) -> None:
        self._client.list_places(self._on_places_loaded)
        self._client.get_current_place(self._on_current_loaded)
        self._client.get_known_wifi(self._on_known_wifi_loaded)

    def _on_places_loaded(self, data: Any, err: Optional[Exception]) -> None:
        if err is not None:
            self._toast(_("Failed to load places"))
            return
        self._places = data if isinstance(data, list) else (data or {}).get("places", [])
        self._rebuild_list()

    def _on_current_loaded(self, data: Any, _err: Optional[Exception]) -> None:
        if isinstance(data, dict):
            self._current_wifi = data.get("wifi") if isinstance(data.get("wifi"), dict) else data

    def _on_known_wifi_loaded(self, data: Any, _err: Optional[Exception]) -> None:
        if isinstance(data, list):
            raw_list = data
        elif isinstance(data, dict):
            raw_list = data.get("networks") or data.get("ssids") or []
        else:
            raw_list = []
        ssids: list[str] = []
        for entry in raw_list:
            if isinstance(entry, dict):
                s = str(entry.get("ssid") or "").strip()
            else:
                s = str(entry or "").strip()
            if s and s not in ssids:
                ssids.append(s)
        self._known_ssids = ssids
        self._known_row.set_model(Gtk.StringList.new(ssids or [_("No saved Wi-Fi networks")]))

    def _rebuild_list(self) -> None:
        # Remove old rows by tracking children via stored list
        old_rows = getattr(self, "_place_rows", [])
        for r in old_rows:
            self._list_group.remove(r)
        self._place_rows = []

        if not self._places:
            empty = Adw.ActionRow(title=_("No places configured yet"))
            self._list_group.add(empty)
            self._place_rows.append(empty)
            return

        for place in self._places:
            ssids = ", ".join(place.get("wifi_ssids") or [])
            lat = place.get("latitude")
            lon = place.get("longitude")
            parts = []
            if ssids:
                parts.append(_("Wi-Fi: {ssids}").format(ssids=ssids))
            if lat is not None and lon is not None:
                parts.append(f"{lat:.4f}, {lon:.4f} ({place.get('radius_m', 150)}m)")
            row = Adw.ActionRow(
                title=str(place.get("name") or ""),
                subtitle=" · ".join(parts) or _("No triggers set"),
            )
            edit_btn = Gtk.Button.new_from_icon_name("document-edit-symbolic")
            edit_btn.add_css_class("flat")
            edit_btn.set_valign(Gtk.Align.CENTER)
            edit_btn.set_tooltip_text(_("Edit place"))
            edit_btn.connect("clicked", lambda _b, p=place: self._load_into_form(p))
            row.add_suffix(edit_btn)

            del_btn = Gtk.Button.new_from_icon_name("user-trash-symbolic")
            del_btn.add_css_class("flat")
            del_btn.add_css_class("destructive-action")
            del_btn.set_valign(Gtk.Align.CENTER)
            del_btn.set_tooltip_text(_("Delete place"))
            del_btn.connect("clicked", lambda _b, p=place: self._on_delete(p))
            row.add_suffix(del_btn)

            self._list_group.add(row)
            self._place_rows.append(row)

    def _load_into_form(self, place: dict[str, Any]) -> None:
        self._editing_id = str(place.get("id") or "")
        self._name_row.set_text(str(place.get("name") or ""))
        self._ssids_row.set_text(", ".join(place.get("wifi_ssids") or []))
        self._lat_row.set_text("" if place.get("latitude") is None else str(place.get("latitude")))
        self._lon_row.set_text("" if place.get("longitude") is None else str(place.get("longitude")))
        self._radius_row.set_value(float(place.get("radius_m") or 150))
        self._save_btn.set_label(_("Update Place"))

    def _reset_form(self) -> None:
        self._editing_id = None
        self._name_row.set_text("")
        self._ssids_row.set_text("")
        self._lat_row.set_text("")
        self._lon_row.set_text("")
        self._radius_row.set_value(150)
        self._save_btn.set_label(_("Save Place"))

    def _append_ssid(self, ssid: str) -> None:
        ssid = ssid.strip()
        if not ssid:
            return
        existing = [s.strip() for s in self._ssids_row.get_text().split(",") if s.strip()]
        if ssid not in existing:
            existing.append(ssid)
        self._ssids_row.set_text(", ".join(existing))

    def _on_use_current_wifi(self, *_args: Any) -> None:
        ssid = str(self._current_wifi.get("ssid") or "").strip()
        if not ssid:
            self._toast(_("Not connected to a Wi-Fi network"))
            return
        self._append_ssid(ssid)
        self._toast(_("Added Wi-Fi: {ssid}").format(ssid=ssid))

    def _on_add_known_ssid(self, *_args: Any) -> None:
        if not self._known_ssids:
            return
        idx = int(self._known_row.get_selected())
        if 0 <= idx < len(self._known_ssids):
            self._append_ssid(self._known_ssids[idx])

    def _on_save(self, *_args: Any) -> None:
        name = self._name_row.get_text().strip()
        if not name:
            self._toast(_("Place name is required"))
            return
        ssids = [s.strip() for s in self._ssids_row.get_text().split(",") if s.strip()]
        lat_txt = self._lat_row.get_text().strip()
        lon_txt = self._lon_row.get_text().strip()
        try:
            lat = float(lat_txt) if lat_txt else None
            lon = float(lon_txt) if lon_txt else None
        except ValueError:
            self._toast(_("Invalid latitude or longitude"))
            return

        payload: dict[str, Any] = {
            "name": name,
            "wifi_ssids": ssids,
            "latitude": lat,
            "longitude": lon,
            "radius_m": int(self._radius_row.get_value()),
        }

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(_("Failed to save place"))
                return
            self._toast(_("Place saved"))
            self._reset_form()
            self._refresh()
            if not self._client.connected:
                self._on_changed()

        if self._editing_id:
            self._client.update_place(self._editing_id, payload, _done)
        else:
            self._client.create_place(payload, _done)

    def _on_delete(self, place: dict[str, Any]) -> None:
        place_id = str(place.get("id") or "")
        if not place_id:
            return

        def _done(_res: Any, err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(_("Failed to delete place"))
                return
            self._toast(_("Place deleted"))
            if self._editing_id == place_id:
                self._reset_form()
            self._refresh()
            if not self._client.connected:
                self._on_changed()

        self._client.delete_place(place_id, _done)


PlacesDialog = PlacesView
