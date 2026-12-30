"""Places monitoring (Wi-Fi SSID/BSSID and optional GeoClue2/IP geofencing)."""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from .app_meta import APP_ID, APP_NAME, VERSION
from .db import Database
from .models import Place, Task

EARTH_RADIUS_M = 6_371_000.0
DEFAULT_IP_GEO_URL = "https://ipapi.co/json/"

OnTriggerFn = Callable[[Place, str, list[Task]], None]
ClockFn = Callable[[], float | int | datetime]


@dataclass
class WifiState:
    ssid: Optional[str] = None
    bssid: Optional[str] = None


@dataclass
class GeoCoord:
    latitude: float
    longitude: float
    accuracy_m: float = 0.0


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in meters between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    sin_phi = math.sin(d_phi / 2.0)
    sin_lam = math.sin(d_lambda / 2.0)
    a = sin_phi * sin_phi + math.cos(phi1) * math.cos(phi2) * sin_lam * sin_lam
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_M * c


def _split_nmcli_terse(line: str) -> list[str]:
    """Split an `nmcli -t` output line on unescaped colons, preserving escaped characters."""
    fields: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    fields.append("".join(buf))
    return fields


def _normalize_bssid(bssid: Optional[str]) -> Optional[str]:
    if not bssid:
        return None
    cleaned = bssid.strip().upper()
    return cleaned or None


def _normalize_ssid(ssid: Optional[str]) -> Optional[str]:
    if ssid is None:
        return None
    cleaned = ssid.strip()
    return cleaned or None


class WifiMonitor:
    """Detect current Wi-Fi SSID/BSSID and enumerate known/visible Wi-Fi networks."""

    def __init__(
        self,
        enabled: bool = True,
        prefer_nm: bool = True,
        timeout_sec: float = 3.0,
    ) -> None:
        self.enabled = enabled
        self.prefer_nm = prefer_nm
        self.timeout_sec = timeout_sec

    def get_current_wifi(self) -> WifiState:
        """Return active Wi-Fi state, falling back gracefully when unavailable."""
        state = self._get_current_wifi_checked()
        return state if state is not None else WifiState()

    def _get_current_wifi_checked(self) -> Optional[WifiState]:
        """Return active Wi-Fi state, or None on transient command failure."""
        if not self.enabled:
            return WifiState()
        if self.prefer_nm:
            nm_state = self._get_wifi_nm()
            if nm_state is not None:
                return nm_state
        return self._get_wifi_nmcli_checked()

    def list_known_ssids(self) -> list[dict[str, Any]]:
        """Return saved and visible Wi-Fi networks for the Places configuration UI."""
        if not self.enabled:
            return []
        if self.prefer_nm:
            nm_list = self._list_known_nm()
            if nm_list is not None:
                return nm_list
        return self._list_known_nmcli()

    def _nm_dbus_get_prop(self, bus: Any, obj_path: str, iface: str, prop: str, timeout_ms: int) -> Any:
        from gi.repository import Gio, GLib  # type: ignore[import-untyped]

        res = bus.call_sync(
            "org.freedesktop.NetworkManager",
            obj_path,
            "org.freedesktop.DBus.Properties",
            "Get",
            GLib.Variant("(ss)", (iface, prop)),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE,
            timeout_ms,
            None,
        )
        return res.unpack()[0]

    def _get_wifi_nm(self) -> Optional[WifiState]:
        """Query active Wi-Fi state via stateless system D-Bus calls (no NM.Client leak)."""
        try:
            from gi.repository import Gio  # type: ignore[import-untyped]
        except Exception:
            return None

        timeout_ms = max(500, int(self.timeout_sec * 1000))
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            if bus is None:
                return None
            dev_res = bus.call_sync(
                "org.freedesktop.NetworkManager",
                "/org/freedesktop/NetworkManager",
                "org.freedesktop.NetworkManager",
                "GetDevices",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )
            device_paths = dev_res.unpack()[0] if dev_res else []
            for dev_path in device_paths:
                dev_type = int(
                    self._nm_dbus_get_prop(
                        bus, dev_path, "org.freedesktop.NetworkManager.Device", "DeviceType", timeout_ms
                    )
                )
                if dev_type != 2:  # NM_DEVICE_TYPE_WIFI
                    continue
                ap_path = str(
                    self._nm_dbus_get_prop(
                        bus,
                        dev_path,
                        "org.freedesktop.NetworkManager.Device.Wireless",
                        "ActiveAccessPoint",
                        timeout_ms,
                    )
                )
                if not ap_path or ap_path == "/":
                    continue
                raw_ssid = self._nm_dbus_get_prop(
                    bus, ap_path, "org.freedesktop.NetworkManager.AccessPoint", "Ssid", timeout_ms
                )
                ssid_str = (
                    _normalize_ssid(bytes(raw_ssid).decode("utf-8", errors="replace"))
                    if raw_ssid
                    else None
                )
                raw_bssid = self._nm_dbus_get_prop(
                    bus, ap_path, "org.freedesktop.NetworkManager.AccessPoint", "HwAddress", timeout_ms
                )
                bssid = _normalize_bssid(str(raw_bssid)) if raw_bssid else None
                return WifiState(ssid=ssid_str, bssid=bssid)
            return WifiState()
        except Exception:
            return None

    def _get_wifi_nmcli(self) -> WifiState:
        state = self._get_wifi_nmcli_checked()
        return state if state is not None else WifiState()

    def _get_wifi_nmcli_checked(self) -> Optional[WifiState]:
        env = {**os.environ, "LC_ALL": "C", "LANG": "C"}
        try:
            proc = subprocess.run(
                ["nmcli", "-t", "-f", "ACTIVE,SSID,BSSID", "dev", "wifi", "--rescan", "no"],
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
                env=env,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        if proc.returncode != 0:
            return None
        if not proc.stdout:
            return WifiState()

        for raw_line in proc.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = _split_nmcli_terse(line)
            if len(parts) < 3:
                continue
            active, ssid_raw, bssid_raw = parts[0], parts[1], ":".join(parts[2:])
            if active.lower() == "yes":
                return WifiState(
                    ssid=_normalize_ssid(ssid_raw),
                    bssid=_normalize_bssid(bssid_raw),
                )
        return WifiState()

    def _list_known_nm(self) -> Optional[list[dict[str, Any]]]:
        """List visible and saved Wi-Fi networks via stateless system D-Bus calls."""
        try:
            from gi.repository import Gio  # type: ignore[import-untyped]
        except Exception:
            return None

        timeout_ms = max(500, int(self.timeout_sec * 1000))
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            if bus is None:
                return None

            entries: dict[str, dict[str, Any]] = {}
            dev_res = bus.call_sync(
                "org.freedesktop.NetworkManager",
                "/org/freedesktop/NetworkManager",
                "org.freedesktop.NetworkManager",
                "GetDevices",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )
            device_paths = dev_res.unpack()[0] if dev_res else []
            for dev_path in device_paths:
                dev_type = int(
                    self._nm_dbus_get_prop(
                        bus, dev_path, "org.freedesktop.NetworkManager.Device", "DeviceType", timeout_ms
                    )
                )
                if dev_type != 2:  # NM_DEVICE_TYPE_WIFI
                    continue
                active_ap = str(
                    self._nm_dbus_get_prop(
                        bus,
                        dev_path,
                        "org.freedesktop.NetworkManager.Device.Wireless",
                        "ActiveAccessPoint",
                        timeout_ms,
                    )
                )
                active_bssid: Optional[str] = None
                if active_ap and active_ap != "/":
                    try:
                        raw_ab = self._nm_dbus_get_prop(
                            bus,
                            active_ap,
                            "org.freedesktop.NetworkManager.AccessPoint",
                            "HwAddress",
                            timeout_ms,
                        )
                        active_bssid = _normalize_bssid(str(raw_ab)) if raw_ab else None
                    except Exception:
                        active_bssid = None

                ap_res = bus.call_sync(
                    "org.freedesktop.NetworkManager",
                    dev_path,
                    "org.freedesktop.NetworkManager.Device.Wireless",
                    "GetAccessPoints",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    timeout_ms,
                    None,
                )
                for ap_path in ap_res.unpack()[0] if ap_res else []:
                    try:
                        raw_ssid = self._nm_dbus_get_prop(
                            bus,
                            ap_path,
                            "org.freedesktop.NetworkManager.AccessPoint",
                            "Ssid",
                            timeout_ms,
                        )
                        if not raw_ssid:
                            continue
                        ssid = _normalize_ssid(bytes(raw_ssid).decode("utf-8", errors="replace"))
                        if not ssid:
                            continue
                        raw_bssid = self._nm_dbus_get_prop(
                            bus,
                            ap_path,
                            "org.freedesktop.NetworkManager.AccessPoint",
                            "HwAddress",
                            timeout_ms,
                        )
                        bssid = _normalize_bssid(str(raw_bssid)) if raw_bssid else None
                    except Exception:
                        continue
                    is_active = active_bssid is not None and bssid == active_bssid
                    existing = entries.get(ssid)
                    if existing is None:
                        entries[ssid] = {"ssid": ssid, "bssid": bssid, "active": is_active}
                    elif is_active:
                        existing["active"] = True
                        existing["bssid"] = bssid
                    elif existing.get("bssid") is None and bssid is not None:
                        existing["bssid"] = bssid

            conn_res = bus.call_sync(
                "org.freedesktop.NetworkManager",
                "/org/freedesktop/NetworkManager/Settings",
                "org.freedesktop.NetworkManager.Settings",
                "ListConnections",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )
            for conn_path in conn_res.unpack()[0] if conn_res else []:
                try:
                    settings_res = bus.call_sync(
                        "org.freedesktop.NetworkManager",
                        conn_path,
                        "org.freedesktop.NetworkManager.Settings.Connection",
                        "GetSettings",
                        None,
                        None,
                        Gio.DBusCallFlags.NONE,
                        timeout_ms,
                        None,
                    )
                    settings = settings_res.unpack()[0] if settings_res else {}
                except Exception:
                    continue
                s_wifi = settings.get("802-11-wireless")
                if not isinstance(s_wifi, dict):
                    continue
                ssid = None
                raw_ssid = s_wifi.get("ssid")
                if raw_ssid:
                    ssid = _normalize_ssid(bytes(raw_ssid).decode("utf-8", errors="replace"))
                if not ssid:
                    conn_meta = settings.get("connection")
                    if isinstance(conn_meta, dict) and conn_meta.get("id"):
                        ssid = _normalize_ssid(str(conn_meta["id"]))
                if ssid and ssid not in entries:
                    entries[ssid] = {"ssid": ssid, "bssid": None, "active": False}

            return sorted(
                entries.values(),
                key=lambda item: (not bool(item["active"]), str(item["ssid"]).lower()),
            )
        except Exception:
            return None

    def _list_known_nmcli(self) -> list[dict[str, Any]]:
        entries: dict[str, dict[str, Any]] = {}
        env = {**os.environ, "LC_ALL": "C", "LANG": "C"}

        # Visible/active Wi-Fi APs
        try:
            proc = subprocess.run(
                ["nmcli", "-t", "-f", "ACTIVE,SSID,BSSID", "dev", "wifi", "--rescan", "no"],
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
                env=env,
                shell=False,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                for raw_line in proc.stdout.splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    parts = _split_nmcli_terse(line)
                    if len(parts) < 3:
                        continue
                    is_active = parts[0].lower() == "yes"
                    ssid = _normalize_ssid(parts[1])
                    bssid = _normalize_bssid(":".join(parts[2:]))
                    if not ssid:
                        continue
                    existing = entries.get(ssid)
                    if existing is None:
                        entries[ssid] = {"ssid": ssid, "bssid": bssid, "active": is_active}
                    else:
                        if is_active:
                            existing["active"] = True
                            existing["bssid"] = bssid
                        elif existing.get("bssid") is None and bssid is not None:
                            existing["bssid"] = bssid
        except (OSError, subprocess.SubprocessError):
            pass

        # Saved Wi-Fi profiles
        try:
            proc = subprocess.run(
                ["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"],
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
                env=env,
                shell=False,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                for raw_line in proc.stdout.splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    parts = _split_nmcli_terse(line)
                    if len(parts) < 2:
                        continue
                    name, conn_type = parts[0], parts[1]
                    if conn_type in ("802-11-wireless", "wifi"):
                        ssid = _normalize_ssid(name)
                        if ssid and ssid not in entries:
                            entries[ssid] = {"ssid": ssid, "bssid": None, "active": False}
        except (OSError, subprocess.SubprocessError):
            pass

        return sorted(
            entries.values(),
            key=lambda item: (not bool(item["active"]), str(item["ssid"]).lower()),
        )


class GeoMonitor:
    """Optional GeoClue2 D-Bus geolocation with explicit opt-in IP fallback."""

    def __init__(
        self,
        geoclue_enabled: bool = True,
        ip_fallback_enabled: bool = False,
        timeout_sec: float = 2.0,
        ip_url: str = DEFAULT_IP_GEO_URL,
    ) -> None:
        self.geoclue_enabled = geoclue_enabled
        self.ip_fallback_enabled = ip_fallback_enabled
        self.timeout_sec = timeout_sec
        self.ip_url = ip_url

    def get_current_location(self) -> Optional[GeoCoord]:
        """Return current coordinates if available, otherwise None."""
        if self.geoclue_enabled:
            coord = self._get_geoclue_location()
            if coord is not None:
                return coord
        if self.ip_fallback_enabled:
            return self._get_ip_location()
        return None

    def _get_geoclue_location(self) -> Optional[GeoCoord]:
        try:
            from gi.repository import Gio, GLib  # type: ignore[import-untyped]
        except Exception:
            return None

        timeout_ms = max(250, int(self.timeout_sec * 1000))
        client_path: Optional[str] = None
        bus = None

        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            res = bus.call_sync(
                "org.freedesktop.GeoClue2",
                "/org/freedesktop/GeoClue2/Manager",
                "org.freedesktop.GeoClue2.Manager",
                "GetClient",
                None,
                GLib.VariantType("(o)"),
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )
            client_path = str(res.unpack()[0])
            if not client_path or client_path == "/":
                return None

            def _set_prop(prop: str, variant: Any) -> None:
                bus.call_sync(
                    "org.freedesktop.GeoClue2",
                    client_path,
                    "org.freedesktop.DBus.Properties",
                    "Set",
                    GLib.Variant("(ssv)", ("org.freedesktop.GeoClue2.Client", prop, variant)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    timeout_ms,
                    None,
                )

            _set_prop("DesktopId", GLib.Variant("s", APP_ID))
            _set_prop("RequestedAccuracyLevel", GLib.Variant("u", 6))
            _set_prop("DistanceThreshold", GLib.Variant("u", 0))

            bus.call_sync(
                "org.freedesktop.GeoClue2",
                client_path,
                "org.freedesktop.GeoClue2.Client",
                "Start",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )

            deadline = time.monotonic() + min(max(0.25, self.timeout_sec), 3.0)
            loc_path = "/"
            while time.monotonic() < deadline:
                prop_res = bus.call_sync(
                    "org.freedesktop.GeoClue2",
                    client_path,
                    "org.freedesktop.DBus.Properties",
                    "Get",
                    GLib.Variant("(ss)", ("org.freedesktop.GeoClue2.Client", "Location")),
                    GLib.VariantType("(v)"),
                    Gio.DBusCallFlags.NONE,
                    timeout_ms,
                    None,
                )
                val = prop_res.unpack()[0]
                if val and val != "/":
                    loc_path = str(val)
                    break
                time.sleep(0.05)

            if not loc_path or loc_path == "/":
                return None

            props_res = bus.call_sync(
                "org.freedesktop.GeoClue2",
                loc_path,
                "org.freedesktop.DBus.Properties",
                "GetAll",
                GLib.Variant("(s)", ("org.freedesktop.GeoClue2.Location",)),
                GLib.VariantType("(a{sv})"),
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
            )
            props = props_res.unpack()[0]
            lat = props.get("Latitude")
            lon = props.get("Longitude")
            if lat is None or lon is None:
                return None
            acc = float(props.get("Accuracy") or 0.0)
            return GeoCoord(latitude=float(lat), longitude=float(lon), accuracy_m=acc)
        except Exception:
            return None
        finally:
            if bus is not None and client_path:
                try:
                    bus.call_sync(
                        "org.freedesktop.GeoClue2",
                        client_path,
                        "org.freedesktop.GeoClue2.Client",
                        "Stop",
                        None,
                        None,
                        Gio.DBusCallFlags.NONE,
                        500,
                        None,
                    )
                except Exception:
                    pass

    def _get_ip_location(self) -> Optional[GeoCoord]:
        parsed = urllib.parse.urlparse(self.ip_url)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            return None
        req = urllib.request.Request(
            self.ip_url,
            headers={"User-Agent": f"{APP_NAME}/{VERSION}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read(65536).decode("utf-8", errors="replace")
            data = json.loads(raw)
        except (OSError, urllib.error.URLError, ValueError, json.JSONDecodeError):
            return None

        if not isinstance(data, dict):
            return None
        lat = data.get("latitude", data.get("lat"))
        lon = data.get("longitude", data.get("lon"))
        if lat is None or lon is None:
            return None
        try:
            lat_f = float(lat)
            lon_f = float(lon)
            accuracy = float(data.get("accuracy", 5000.0) or 5000.0)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(lat_f) and math.isfinite(lon_f) and math.isfinite(accuracy)):
            return None
        if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
            return None
        return GeoCoord(latitude=lat_f, longitude=lon_f, accuracy_m=max(0.0, accuracy))


def place_matches(place: Place, wifi: Optional[WifiState], geo: Optional[GeoCoord]) -> bool:
    """Return True if current Wi-Fi or coordinates match the given Place."""
    if wifi is not None:
        cur_ssid = _normalize_ssid(wifi.ssid)
        if cur_ssid is not None:
            allowed_ssids = {s.strip() for s in place.wifi_ssids if s and s.strip()}
            if cur_ssid in allowed_ssids:
                return True

        cur_bssid = _normalize_bssid(wifi.bssid)
        if cur_bssid is not None:
            allowed_bssids = {b.strip().upper() for b in place.wifi_bssids if b and b.strip()}
            if cur_bssid in allowed_bssids:
                return True

    if geo is not None and place.latitude is not None and place.longitude is not None:
        dist = haversine_meters(geo.latitude, geo.longitude, place.latitude, place.longitude)
        if dist <= float(place.radius_m):
            return True

    return False


def _clock_to_seconds(value: float | int | datetime) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    return float(value)


class PlaceEngine:
    """Evaluate place presence with debouncing and task arm/re-arm semantics."""

    def __init__(
        self,
        db: Database,
        wifi_monitor: Optional[WifiMonitor] = None,
        geo_monitor: Optional[GeoMonitor] = None,
        debounce_sec: float = 5.0,
        on_trigger: Optional[OnTriggerFn] = None,
        clock: Optional[ClockFn] = None,
    ) -> None:
        self.db = db
        self.wifi_monitor = wifi_monitor
        self.geo_monitor = geo_monitor
        self.debounce_sec = max(0.0, float(debounce_sec))
        self.on_trigger = on_trigger
        self._clock: ClockFn = clock or time.monotonic
        self._states: dict[str, bool] = {}
        self._pending: dict[str, tuple[bool, float]] = {}

    def is_inside(self, place_id: str) -> bool:
        """Return last committed presence state for a place."""
        return self._states.get(place_id, False)

    def reset(self) -> None:
        """Clear in-memory presence and debounce state."""
        self._states.clear()
        self._pending.clear()

    def evaluate(
        self,
        places: Optional[list[Place]] = None,
        wifi: Optional[WifiState] = None,
        geo: Optional[GeoCoord] = None,
    ) -> list[tuple[Place, str, list[Task]]]:
        """Evaluate all places against current Wi-Fi/geo state and emit triggered tasks."""
        active_places = self.db.list_places() if places is None else places
        active_ids = {p.id for p in active_places}
        for stale_id in list(self._states):
            if stale_id not in active_ids:
                del self._states[stale_id]
        for stale_id in list(self._pending):
            if stale_id not in active_ids:
                del self._pending[stale_id]
        if not active_places:
            return []

        if wifi is None and self.wifi_monitor is not None:
            if isinstance(self.wifi_monitor, WifiMonitor):
                checked_wifi = self.wifi_monitor._get_current_wifi_checked()
                if checked_wifi is None:
                    # Transient nmcli failure: skip transitions to avoid false leave events.
                    return []
                wifi = checked_wifi
            else:
                wifi = self.wifi_monitor.get_current_wifi()

        needs_geo = any(p.latitude is not None and p.longitude is not None for p in active_places)
        if geo is None and needs_geo and self.geo_monitor is not None:
            geo = self.geo_monitor.get_current_location()

        now = _clock_to_seconds(self._clock())
        events: list[tuple[Place, str, list[Task]]] = []

        for place in active_places:
            matched = place_matches(place, wifi, geo)
            committed = self._states.get(place.id, False)

            if matched == committed:
                self._pending.pop(place.id, None)
                continue

            if self.debounce_sec > 0.0:
                pending = self._pending.get(place.id)
                if pending is None or pending[0] != matched:
                    self._pending[place.id] = (matched, now)
                    continue
                if now - pending[1] < self.debounce_sec:
                    continue
                self._pending.pop(place.id, None)

            self._states[place.id] = matched
            transition = "enter" if matched else "leave"
            triggered = self._process_transition(place, transition)
            if triggered:
                events.append((place, transition, triggered))
                if self.on_trigger is not None:
                    self.on_trigger(place, transition, triggered)

        return events

    def _process_transition(self, place: Place, transition: str) -> list[Task]:
        tasks = self.db.list_tasks(place_id=place.id)
        triggered: list[Task] = []

        for task in tasks:
            if task.status != "active":
                continue

            trig = task.place_trigger or "enter"
            if trig == "both":
                triggered.append(task)
            elif trig == transition:
                if task.place_armed:
                    updated = self.db.update_task(task.id, place_armed=False)
                    triggered.append(updated or task)
            else:
                # Opposite transition re-arms the task for its next trigger.
                if not task.place_armed:
                    self.db.update_task(task.id, place_armed=True)

        return triggered
