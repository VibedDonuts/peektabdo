"""Centralized application identity and metadata.

Edit this module to rename the application, CLI, D-Bus namespace, or App ID
in a single place.
"""

from __future__ import annotations

APP_NAME = "PeekTabDo"
SLUG = "peektabdo"
CLI_NAME = "peektabdo"
APP_ID = "io.github.atomicdonuts.PeekTabDo"
UI_APP_ID = "io.github.atomicdonuts.PeekTabDo.UI"
DBUS_NAME = "io.github.atomicdonuts.PeekTabDo"
DBUS_PATH = "/io/github/atomicdonuts/PeekTabDo"
DBUS_INTERFACE = "io.github.atomicdonuts.PeekTabDo"
AUTHOR = "AtomicDonuts"
VERSION = "0.1.0"
GETTEXT_DOMAIN = "peektabdo"
DESCRIPTION = (
    "Interactive Wayland side-tab To-Do and Reminder drawer with Mint Calendar sync, "
    "CLI, D-Bus, and local REST/SSE APIs."
)
DEFAULT_API_PORT = 18742
LAYER_SHELL_SO = "/usr/lib/x86_64-linux-gnu/libgtk4-layer-shell.so.0"
