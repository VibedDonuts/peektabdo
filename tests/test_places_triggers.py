"""Unit tests for Places matching, Wi-Fi/Geo monitors, and PlaceEngine triggers."""

from __future__ import annotations

import io
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from peektabdo.db import Database
from peektabdo.models import Place
from peektabdo.places import (
    GeoCoord,
    GeoMonitor,
    PlaceEngine,
    WifiMonitor,
    WifiState,
    _split_nmcli_terse,
    haversine_meters,
    place_matches,
)


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "test.db")
    yield database
    database.close()


def test_haversine_meters() -> None:
    assert haversine_meters(52.52, 13.405, 52.52, 13.405) == pytest.approx(0.0, abs=1e-6)
    # 1 degree of latitude is ~111.195 km
    dist_deg = haversine_meters(0.0, 0.0, 1.0, 0.0)
    assert 111_000.0 < dist_deg < 111_400.0
    # ~111m for 0.001 deg latitude
    short_dist = haversine_meters(48.0, 11.0, 48.001, 11.0)
    assert 105.0 < short_dist < 115.0


def test_split_nmcli_terse_escaped_colons() -> None:
    line = r"yes:Home\:Net\\5G:AA\:BB\:CC\:DD\:EE\:FF"
    parts = _split_nmcli_terse(line)
    assert parts == ["yes", r"Home:Net\5G", "AA:BB:CC:DD:EE:FF"]


def test_wifi_monitor_nmcli_fallback() -> None:
    mon = WifiMonitor(enabled=True, prefer_nm=False)
    sample = (
        r"no:Cafe:11\:22\:33\:44\:55\:66" + "\n"
        + r"yes:My\:Home:aa\:bb\:cc\:dd\:ee\:ff" + "\n"
    )
    fake_proc = subprocess.CompletedProcess(
        args=["nmcli"], returncode=0, stdout=sample, stderr=""
    )
    with patch("peektabdo.places.subprocess.run", return_value=fake_proc) as mock_run:
        state = mon.get_current_wifi()

    assert state.ssid == "My:Home"
    assert state.bssid == "AA:BB:CC:DD:EE:FF"
    assert mock_run.call_args.kwargs["shell"] is False


def test_wifi_monitor_handles_missing_nmcli_and_disabled() -> None:
    mon = WifiMonitor(enabled=True, prefer_nm=False)
    with patch("peektabdo.places.subprocess.run", side_effect=FileNotFoundError):
        state = mon.get_current_wifi()
    assert state == WifiState(ssid=None, bssid=None)

    disabled = WifiMonitor(enabled=False)
    assert disabled.get_current_wifi() == WifiState(ssid=None, bssid=None)
    assert disabled.list_known_ssids() == []


def test_wifi_monitor_list_known_ssids_nmcli() -> None:
    mon = WifiMonitor(enabled=True, prefer_nm=False)
    wifi_out = (
        r"no:Office:11\:22\:33\:44\:55\:66" + "\n"
        + r"yes:Home:AA\:BB\:CC\:DD\:EE\:FF" + "\n"
    )
    conn_out = (
        "Home:802-11-wireless\n"
        "Wired LAN:802-3-ethernet\n"
        "Cabin:802-11-wireless\n"
    )

    def fake_run(cmd, **_kwargs):
        if "dev" in cmd:
            return subprocess.CompletedProcess(cmd, 0, wifi_out, "")
        return subprocess.CompletedProcess(cmd, 0, conn_out, "")

    with patch("peektabdo.places.subprocess.run", side_effect=fake_run):
        known = mon.list_known_ssids()

    assert known[0] == {"ssid": "Home", "bssid": "AA:BB:CC:DD:EE:FF", "active": True}
    by_ssid = {item["ssid"]: item for item in known}
    assert set(by_ssid.keys()) == {"Home", "Office", "Cabin"}
    assert by_ssid["Cabin"] == {"ssid": "Cabin", "bssid": None, "active": False}


def test_geo_monitor_disabled_and_ip_fallback() -> None:
    mon_off = GeoMonitor(geoclue_enabled=False, ip_fallback_enabled=False)
    assert mon_off.get_current_location() is None

    mon_ip = GeoMonitor(geoclue_enabled=False, ip_fallback_enabled=True, timeout_sec=1.5)
    payload = json.dumps({"latitude": 52.52, "longitude": 13.405, "accuracy": 1200}).encode()

    class FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    with patch("peektabdo.places.urllib.request.urlopen", return_value=FakeResp(payload)):
        coord = mon_ip.get_current_location()
    assert coord == GeoCoord(latitude=52.52, longitude=13.405, accuracy_m=1200.0)

    with patch("peektabdo.places.urllib.request.urlopen", side_effect=OSError("offline")):
        assert mon_ip.get_current_location() is None


def test_place_matches_wifi_and_geo() -> None:
    place = Place(
        name="Home",
        wifi_ssids=[" HomeNet "],
        wifi_bssids=["aa:bb:cc:dd:ee:ff"],
        latitude=48.1351,
        longitude=11.5820,
        radius_m=150,
    )

    # SSID is case-sensitive and trimmed
    assert place_matches(place, WifiState(ssid="HomeNet"), None) is True
    assert place_matches(place, WifiState(ssid="  HomeNet  "), None) is True
    assert place_matches(place, WifiState(ssid="homenet"), None) is False

    # BSSID is case-insensitive
    assert place_matches(place, WifiState(bssid="AA:BB:CC:DD:EE:FF"), None) is True
    assert place_matches(place, WifiState(bssid="aa:bb:cc:dd:ee:ff"), None) is True
    assert place_matches(place, WifiState(bssid="00:11:22:33:44:55"), None) is False

    # Geo radius check
    assert place_matches(place, None, GeoCoord(48.1351, 11.5820)) is True
    assert place_matches(place, None, GeoCoord(48.1360, 11.5820)) is True  # ~100m
    assert place_matches(place, None, GeoCoord(48.1380, 11.5820)) is False  # ~322m

    assert place_matches(place, None, None) is False


def test_place_engine_debounce_and_revert(db: Database) -> None:
    home = db.create_place("Home", wifi_ssids=["HomeNet"])
    db.create_task("Water plants", place_id=home.id, place_trigger="enter")

    clock = FakeClock(100.0)
    callbacks: list[tuple[str, str, list[str]]] = []

    def on_trigger(place: Place, transition: str, tasks):
        callbacks.append((place.id, transition, [t.title for t in tasks]))

    engine = PlaceEngine(db, debounce_sec=5.0, on_trigger=on_trigger, clock=clock)

    # First sighting starts debounce timer; does not commit yet.
    assert engine.evaluate(wifi=WifiState(ssid="HomeNet")) == []
    assert engine.is_inside(home.id) is False

    # Still within debounce window.
    clock.advance(4.0)
    assert engine.evaluate(wifi=WifiState(ssid="HomeNet")) == []

    # Brief dropout reverts pending state.
    clock.advance(0.5)
    assert engine.evaluate(wifi=WifiState(ssid="OtherNet")) == []

    # Must hold for a full 5s again.
    clock.advance(1.0)
    assert engine.evaluate(wifi=WifiState(ssid="HomeNet")) == []
    clock.advance(4.9)
    assert engine.evaluate(wifi=WifiState(ssid="HomeNet")) == []
    clock.advance(0.2)
    events = engine.evaluate(wifi=WifiState(ssid="HomeNet"))

    assert len(events) == 1
    assert events[0][0].id == home.id
    assert events[0][1] == "enter"
    assert [t.title for t in events[0][2]] == ["Water plants"]
    assert engine.is_inside(home.id) is True
    assert callbacks == [(home.id, "enter", ["Water plants"])]


def test_place_engine_arm_rearm_and_both_triggers(db: Database) -> None:
    office = db.create_place("Office", wifi_ssids=["CorpWifi"])
    t_enter = db.create_task("Check mail", place_id=office.id, place_trigger="enter")
    t_leave = db.create_task("Lock desk", place_id=office.id, place_trigger="leave")
    t_both = db.create_task("Toggle VPN", place_id=office.id, place_trigger="both")
    t_done = db.create_task("Old task", place_id=office.id, place_trigger="enter")
    db.complete_task(t_done.id, trash_completed_mode=False)

    engine = PlaceEngine(db, debounce_sec=0.0)

    # Enter Office -> enter + both fire; enter is disarmed; leave remains armed.
    ev1 = engine.evaluate(wifi=WifiState(ssid="CorpWifi"))
    assert len(ev1) == 1
    assert ev1[0][1] == "enter"
    assert {t.id for t in ev1[0][2]} == {t_enter.id, t_both.id}
    assert db.get_task(t_enter.id).place_armed is False
    assert db.get_task(t_leave.id).place_armed is True

    # Staying inside does not fire again.
    assert engine.evaluate(wifi=WifiState(ssid="CorpWifi")) == []

    # Simulate restart while still at Office: t_enter is disarmed in DB so must not re-fire.
    engine_restarted = PlaceEngine(db, debounce_sec=0.0)
    ev_restart = engine_restarted.evaluate(wifi=WifiState(ssid="CorpWifi"))
    assert len(ev_restart) == 1
    assert {t.id for t in ev_restart[0][2]} == {t_both.id}

    # Leave Office -> leave + both fire; leave is disarmed; enter is re-armed!
    ev2 = engine_restarted.evaluate(wifi=WifiState(ssid="AwayNet"))
    assert len(ev2) == 1
    assert ev2[0][1] == "leave"
    assert {t.id for t in ev2[0][2]} == {t_leave.id, t_both.id}
    assert db.get_task(t_enter.id).place_armed is True
    assert db.get_task(t_leave.id).place_armed is False

    # Re-enter Office -> enter fires again and leave is re-armed!
    ev3 = engine_restarted.evaluate(wifi=WifiState(ssid="CorpWifi"))
    assert len(ev3) == 1
    assert ev3[0][1] == "enter"
    assert {t.id for t in ev3[0][2]} == {t_enter.id, t_both.id}
    assert db.get_task(t_enter.id).place_armed is False
    assert db.get_task(t_leave.id).place_armed is True


def test_place_engine_skips_geo_when_no_place_has_coords(db: Database) -> None:
    db.create_place("Home", wifi_ssids=["HomeNet"])
    wifi_mon = MagicMock()
    wifi_mon.get_current_wifi.return_value = WifiState(ssid="Other")
    geo_mon = MagicMock()

    engine = PlaceEngine(
        db,
        wifi_monitor=wifi_mon,
        geo_monitor=geo_mon,
        debounce_sec=0.0,
        clock=lambda: datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc),
    )
    engine.evaluate()
    wifi_mon.get_current_wifi.assert_called_once()
    geo_mon.get_current_location.assert_not_called()


def test_wifi_nmcli_transient_failure_skips_false_leave(db: Database) -> None:
    home = db.create_place("Home", wifi_ssids=["HomeNet"])
    db.create_task("Lock door", place_id=home.id, place_trigger="leave")
    mon = WifiMonitor(enabled=True, prefer_nm=False)
    engine = PlaceEngine(db, wifi_monitor=mon, debounce_sec=0.0)

    # First enter Home
    ok_proc = subprocess.CompletedProcess(
        ["nmcli"], 0, r"yes:HomeNet:AA\:BB\:CC\:DD\:EE\:FF" + "\n", ""
    )
    with patch("peektabdo.places.subprocess.run", return_value=ok_proc):
        ev = engine.evaluate()
    assert engine.is_inside(home.id) is True
    assert ev == []

    # Transient nmcli failure must NOT emit a false leave transition
    fail_proc = subprocess.CompletedProcess(["nmcli"], 1, "", "Error")
    with patch("peektabdo.places.subprocess.run", return_value=fail_proc):
        ev_fail = engine.evaluate()
    assert ev_fail == []
    assert engine.is_inside(home.id) is True


def test_geo_monitor_rejects_http_ip_url_and_prunes_deleted_places(db: Database) -> None:
    mon = GeoMonitor(geoclue_enabled=False, ip_fallback_enabled=True, ip_url="http://example.com/geo")
    assert mon.get_current_location() is None

    home = db.create_place("Home", wifi_ssids=["HomeNet"])
    engine = PlaceEngine(db, debounce_sec=0.0)
    engine.evaluate(wifi=WifiState(ssid="HomeNet"))
    assert engine.is_inside(home.id) is True
    db.delete_place(home.id)
    engine.evaluate(wifi=WifiState(ssid="HomeNet"))
    assert home.id not in engine._states
