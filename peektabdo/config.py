"""Persistent JSON configuration for PeekTabDo."""

from __future__ import annotations

import copy
import errno
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path
from typing import Any

from .app_meta import DEFAULT_API_PORT, SLUG

VALID_EDGES = ("right", "left", "top", "bottom")
VALID_DRAWER_POSITIONS = ("center", "start", "end", "fill", "custom")
VALID_COLOR_SCHEMES = ("system", "light", "dark")
VALID_INDICATOR_STYLES = ("outline", "dot", "none")
VALID_VIEW_CODES = (
    "today",
    "upcoming",
    "inbox",
    "places",
    "habits",
    "lists",
    "completed",
    "trash",
)
DEFAULT_SNOOZE_PRESETS = ("15m", "1h", "tomorrow")
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SNOOZE_MIN_RE = re.compile(r"^(\d+)\s*(?:m|min|mins|minute|minutes)$")
_SNOOZE_HR_RE = re.compile(r"^(\d+)\s*(?:h|hr|hrs|hour|hours)$")
_SNOOZE_DAY_RE = re.compile(r"^(\d+)\s*(?:d|day|days)$")


def normalize_snooze_spec(raw: Any) -> str | None:
    """Normalize a snooze preset like '+15m', 'snooze_1h', '2d', 'tonight', 'tomorrow'."""
    if not isinstance(raw, str):
        return None
    s = raw.strip().lower()
    if s.startswith("snooze_"):
        s = s[len("snooze_") :].strip()
    if s.startswith("+"):
        s = s[1:].strip()
    if not s:
        return None
    if s == "tomorrow":
        return "tomorrow"
    if s == "tonight":
        return "tonight"
    m = _SNOOZE_MIN_RE.match(s)
    if m:
        n = int(m.group(1))
        if 1 <= n <= 1440:
            return f"{n}m"
        return None
    m = _SNOOZE_HR_RE.match(s)
    if m:
        n = int(m.group(1))
        if 1 <= n <= 168:
            return f"{n}h"
        return None
    m = _SNOOZE_DAY_RE.match(s)
    if m:
        n = int(m.group(1))
        if 1 <= n <= 30:
            return f"{n}d"
        return None
    return None


def _valid_hex(val: Any, fallback: str) -> str:
    if isinstance(val, str) and _HEX_COLOR_RE.match(val.strip()):
        return val.strip().lower()
    return fallback


def _ensure_private_dir(path: Path) -> None:
    """Create a directory with mode 0700 and tighten permissions best-effort."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def is_allowed_socket_path(path: Path) -> bool:
    """Return True if path resolves inside a private user directory."""
    resolved = path.expanduser().resolve(strict=False)
    allowed_roots: list[Path] = [get_data_dir().expanduser().resolve(strict=False)]
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime and xdg_runtime.strip():
        allowed_roots.append(Path(xdg_runtime.strip()).expanduser().resolve(strict=False))
    for root in allowed_roots:
        try:
            if resolved.is_relative_to(root) and resolved != root:
                return True
        except ValueError:
            continue
    return False


def get_config_dir() -> Path:
    base = os.environ.get("PEEKTABDO_CONFIG_DIR")
    if base:
        return Path(base)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / SLUG
    return Path.home() / ".config" / SLUG


def get_data_dir() -> Path:
    base = os.environ.get("PEEKTABDO_DATA_DIR")
    if base:
        return Path(base)
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / SLUG
    return Path.home() / ".local" / "share" / SLUG


def get_default_config_path() -> Path:
    return get_config_dir() / "config.json"


def get_default_db_path() -> Path:
    return get_data_dir() / "peektabdo.db"


def get_default_backup_dir() -> Path:
    return get_data_dir() / "backups"


def get_default_socket_path() -> Path:
    return get_data_dir() / "daemon.sock"


def get_default_token_path() -> Path:
    return get_config_dir() / "api.token"


def default_config() -> dict[str, Any]:
    return {
        "edge": "right",
        "monitor": "primary",
        "handle_offset_pct": 50,
        "handle_length": 110,
        "handle_thickness": 6,
        "handle_opacity": 0.65,
        "drawer_width": 430,
        "drawer_height": 560,
        "drawer_position": "center",
        "drawer_offset_pct": 50,
        "close_on_focus_loss": True,
        "visible_views": list(VALID_VIEW_CODES),
        "appearance": {
            "color_scheme": "system",
            "use_system_accent": True,
            "accent_color": "#3584e4",
            "use_custom_handle_color": False,
            "handle_color": "#3584e4",
            "indicator_style": "outline",
            "indicator_glow": True,
            "urgent_indicator_color": "#e01b24",
            "pomodoro_indicator_color": "#f6a609",
            "drawer_opacity": 0.96,
            "drawer_radius": 16,
            "backdrop_dim": 0.02,
        },
        "trash_completed_mode": True,
        "trash_retention_days": 30,
        "nag_default_interval_min": 10,
        "backup_keep_count": 7,
        "notifications": {
            "snooze_presets": list(DEFAULT_SNOOZE_PRESETS),
            "nag_resume_after_snooze": True,
            "confirm_actions": True,
        },
        "pomodoro": {
            "work_min": 25,
            "short_break_min": 5,
            "long_break_min": 15,
            "cycles_before_long": 4,
        },
        "api": {
            "http_enabled": True,
            "dbus_enabled": True,
            "host": "127.0.0.1",
            "port": DEFAULT_API_PORT,
            "unix_socket": str(get_default_socket_path()),
        },
        "location": {
            "wifi_enabled": True,
            "geoclue_enabled": True,
            "ip_fallback_enabled": False,
            "poll_interval_sec": 60,
            "debounce_sec": 5,
        },
        "mint_calendar": {
            "enabled": True,
            "keep_completed": False,
            "default_duration_min": 15,
            # Creation-time defaults only; edits made inside Mint Calendar are preserved.
            "calendar_name": "PeekTabDo",
            "calendar_color": "#3584e4",
        },
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def _clamp_int(val: Any, minimum: int, maximum: int, fallback: int) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        return fallback
    return max(minimum, min(maximum, num))


def _clamp_float(val: Any, minimum: float, maximum: float, fallback: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return fallback
    if num != num:  # NaN
        return fallback
    return max(minimum, min(maximum, num))


def _filter_allowlist(defaults: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Copy only known allowlisted keys (and nested dict keys) from override."""
    out = copy.deepcopy(defaults)
    for key, val in override.items():
        if key not in defaults:
            continue
        if isinstance(defaults[key], dict):
            if isinstance(val, dict):
                out[key] = _filter_allowlist(defaults[key], val)
        else:
            out[key] = val
    return out


def validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Normalize and validate configuration values against allowed ranges."""
    defaults = default_config()
    out = _filter_allowlist(defaults, cfg if isinstance(cfg, dict) else {})

    if out["edge"] not in VALID_EDGES:
        out["edge"] = "right"
    if not isinstance(out["monitor"], str) or not out["monitor"].strip():
        out["monitor"] = "primary"

    out["handle_offset_pct"] = _clamp_int(out["handle_offset_pct"], 5, 95, 50)
    out["handle_length"] = _clamp_int(out["handle_length"], 40, 400, 110)
    out["handle_thickness"] = _clamp_int(out["handle_thickness"], 3, 24, 6)
    out["handle_opacity"] = _clamp_float(out["handle_opacity"], 0.15, 1.0, 0.65)
    out["drawer_width"] = _clamp_int(out["drawer_width"], 320, 900, 430)
    out["drawer_height"] = _clamp_int(out["drawer_height"], 320, 1200, 560)
    if out["drawer_position"] not in VALID_DRAWER_POSITIONS:
        out["drawer_position"] = "center"
    out["drawer_offset_pct"] = _clamp_int(out["drawer_offset_pct"], 0, 100, 50)
    out["close_on_focus_loss"] = bool(out["close_on_focus_loss"])

    raw_views = out.get("visible_views")
    cleaned_views: list[str] = []
    if isinstance(raw_views, list):
        for item in raw_views:
            if isinstance(item, str) and item in VALID_VIEW_CODES and item not in cleaned_views:
                cleaned_views.append(item)
    out["visible_views"] = cleaned_views if cleaned_views else list(VALID_VIEW_CODES)

    app = out["appearance"]
    if app.get("color_scheme") not in VALID_COLOR_SCHEMES:
        app["color_scheme"] = "system"
    app["use_system_accent"] = bool(app.get("use_system_accent", True))
    app["accent_color"] = _valid_hex(app.get("accent_color"), "#3584e4")
    app["use_custom_handle_color"] = bool(app.get("use_custom_handle_color", False))
    app["handle_color"] = _valid_hex(app.get("handle_color"), "#3584e4")
    if app.get("indicator_style") not in VALID_INDICATOR_STYLES:
        app["indicator_style"] = "outline"
    app["indicator_glow"] = bool(app.get("indicator_glow", True))
    app["urgent_indicator_color"] = _valid_hex(app.get("urgent_indicator_color"), "#e01b24")
    app["pomodoro_indicator_color"] = _valid_hex(app.get("pomodoro_indicator_color"), "#f6a609")
    app["drawer_opacity"] = _clamp_float(app.get("drawer_opacity"), 0.50, 1.00, 0.96)
    app["drawer_radius"] = _clamp_int(app.get("drawer_radius"), 0, 28, 16)
    app["backdrop_dim"] = _clamp_float(app.get("backdrop_dim"), 0.01, 0.50, 0.02)
    out["trash_completed_mode"] = bool(out["trash_completed_mode"])
    out["trash_retention_days"] = _clamp_int(out["trash_retention_days"], 0, 3650, 30)
    out["nag_default_interval_min"] = _clamp_int(out["nag_default_interval_min"], 1, 1440, 10)
    out["backup_keep_count"] = _clamp_int(out["backup_keep_count"], 1, 90, 7)

    notif = out["notifications"]
    raw_presets = notif.get("snooze_presets")
    cleaned_presets: list[str] = []
    if isinstance(raw_presets, list):
        for item in raw_presets:
            norm = normalize_snooze_spec(item)
            if norm and norm not in cleaned_presets:
                cleaned_presets.append(norm)
            if len(cleaned_presets) >= 4:
                break
    notif["snooze_presets"] = cleaned_presets if cleaned_presets else list(DEFAULT_SNOOZE_PRESETS)
    notif["nag_resume_after_snooze"] = bool(notif.get("nag_resume_after_snooze", True))
    notif["confirm_actions"] = bool(notif.get("confirm_actions", True))

    pomo = out["pomodoro"]
    pomo["work_min"] = _clamp_int(pomo.get("work_min"), 1, 180, 25)
    pomo["short_break_min"] = _clamp_int(pomo.get("short_break_min"), 1, 60, 5)
    pomo["long_break_min"] = _clamp_int(pomo.get("long_break_min"), 1, 120, 15)
    pomo["cycles_before_long"] = _clamp_int(pomo.get("cycles_before_long"), 1, 12, 4)

    api = out["api"]
    api["http_enabled"] = bool(api.get("http_enabled", True))
    api["dbus_enabled"] = bool(api.get("dbus_enabled", True))
    host = str(api.get("host", "127.0.0.1")).strip()
    api["host"] = host if host in ("127.0.0.1", "localhost", "::1") else "127.0.0.1"
    api["port"] = _clamp_int(api.get("port"), 1024, 65535, DEFAULT_API_PORT)
    if not isinstance(api.get("unix_socket"), str) or not api["unix_socket"].strip():
        api["unix_socket"] = str(get_default_socket_path())
    else:
        sock_path = Path(api["unix_socket"]).expanduser()
        if is_allowed_socket_path(sock_path):
            api["unix_socket"] = str(sock_path)
        else:
            api["unix_socket"] = str(get_default_socket_path())

    loc = out["location"]
    loc["wifi_enabled"] = bool(loc.get("wifi_enabled", True))
    loc["geoclue_enabled"] = bool(loc.get("geoclue_enabled", True))
    loc["ip_fallback_enabled"] = bool(loc.get("ip_fallback_enabled", False))
    loc["poll_interval_sec"] = _clamp_int(loc.get("poll_interval_sec"), 5, 3600, 60)
    loc["debounce_sec"] = _clamp_int(loc.get("debounce_sec"), 0, 120, 5)

    mcal = out["mint_calendar"]
    mcal["enabled"] = bool(mcal.get("enabled", True))
    mcal["keep_completed"] = bool(mcal.get("keep_completed", False))
    mcal["default_duration_min"] = _clamp_int(mcal.get("default_duration_min"), 5, 240, 15)
    raw_name = mcal.get("calendar_name")
    mcal["calendar_name"] = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "PeekTabDo"
    mcal["calendar_color"] = _valid_hex(mcal.get("calendar_color"), "#3584e4")

    return out


def atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    """Atomically write UTF-8 text to path with restrictive file permissions."""
    created = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700 if mode <= 0o600 else 0o755)
    parent_resolved = path.parent.resolve(strict=False)
    private_roots = (
        get_config_dir().resolve(strict=False),
        get_data_dir().resolve(strict=False),
    )
    if created and mode <= 0o600:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    elif any(parent_resolved == r or parent_resolved.is_relative_to(r) for r in private_roots):
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_config(path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or get_default_config_path()
    if not cfg_path.exists():
        cfg = default_config()
        save_config(cfg, cfg_path)
        return cfg
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    return validate_config(raw)


def save_config(cfg: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    cfg_path = path or get_default_config_path()
    if path is None:
        _ensure_private_dir(get_config_dir())
    else:
        _ensure_private_dir(cfg_path.parent)
    validated = validate_config(cfg)
    atomic_write_text(cfg_path, json.dumps(validated, indent=2) + "\n", mode=0o600)
    return validated


def update_config(patch: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    current = load_config(path)
    merged = _deep_merge(current, patch)
    return save_config(merged, path)


def ensure_api_token(path: Path | None = None) -> str:
    """Load or generate a 256-bit Bearer token saved with mode 0600."""
    token_path = path or get_default_token_path()
    _ensure_private_dir(token_path.parent)
    fd: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(token_path, flags)
    except FileNotFoundError:
        fd = None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError("Refusing to follow symlink for API token.") from exc
        raise

    if fd is not None:
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise RuntimeError("API token path is not a regular file.")
            raw = os.read(fd, 512)
            existing = raw.decode("utf-8", errors="strict").strip()
            if len(existing) >= 32 and all(ch in _HEX_CHARS for ch in existing):
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    pass
                return existing
        except (OSError, UnicodeDecodeError):
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    token = secrets.token_hex(32)
    atomic_write_text(token_path, token + "\n", mode=0o600)
    return token
