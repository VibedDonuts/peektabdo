#!/usr/bin/env bash
# Installer for PeekTabDo (no sudo required).
# Author: AtomicDonuts

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
LAYER_SHELL_SO="/usr/lib/x86_64-linux-gnu/libgtk4-layer-shell.so.0"

if [[ "${REPO_DIR}" == *:* || "${REPO_DIR}" == *$'\n'* || "${REPO_DIR}" == *$'\r'* ]]; then
    echo "Error: Repository path must not contain ':' or newline characters: ${REPO_DIR}" >&2
    exit 1
fi
REPO_DIR_Q="$(printf '%q' "${REPO_DIR}")"

MODE="install"
ENABLE_SERVICES="ask"

for arg in "$@"; do
    case "$arg" in
        --uninstall)
            MODE="uninstall"
            ;;
        --enable)
            ENABLE_SERVICES="yes"
            ;;
        --no-enable)
            ENABLE_SERVICES="no"
            ;;
        -h|--help)
            cat <<EOF
Usage: ./install.sh [OPTIONS]

Options:
  --enable       Enable and start systemd user services immediately.
  --no-enable    Install wrappers and units without enabling services.
  --uninstall    Remove launcher wrappers and systemd user units.
  -h, --help     Show this help message.
EOF
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 1
            ;;
    esac
done

if [[ "$MODE" == "uninstall" ]]; then
    echo "Removing PeekTabDo systemd user services and launchers..."
    systemctl --user disable --now peektabdo-ui.service peektabdo-daemon.service 2>/dev/null || true
    rm -f "${SYSTEMD_DIR}/peektabdo-daemon.service" "${SYSTEMD_DIR}/peektabdo-ui.service"
    rm -f "${BIN_DIR}/peektabdo" "${BIN_DIR}/peektabdo-daemon" "${BIN_DIR}/peektabdo-ui"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "PeekTabDo uninstalled. User data under ~/.local/share/peektabdo and ~/.config/peektabdo was preserved."
    exit 0
fi

mkdir -p "${BIN_DIR}" "${SYSTEMD_DIR}"

write_wrapper() {
    local target="$1"
    local content="$2"
    if [[ -L "${target}" ]]; then
        echo "Error: Refusing to overwrite symlink ${target}" >&2
        exit 1
    fi
    local tmp
    tmp="$(mktemp "${BIN_DIR}/.peektabdo-tmp.XXXXXX")"
    chmod 0755 "${tmp}"
    printf '%s' "${content}" > "${tmp}"
    mv -f "${tmp}" "${target}"
}

# Validate libgtk4-layer-shell.so.0 resolves inside /usr/lib/ and is not group/world-writable.
PRELOAD_LINE=""
if [[ -f "${LAYER_SHELL_SO}" ]]; then
    RESOLVED_SO="$(readlink -f "${LAYER_SHELL_SO}")"
    if [[ "${RESOLVED_SO}" == /usr/lib/* ]]; then
        SO_MODE="$(stat -c '%a' "${RESOLVED_SO}")"
        if [[ $(( 8#${SO_MODE} & 0022 )) -eq 0 ]]; then
            RESOLVED_SO_Q="$(printf '%q' "${RESOLVED_SO}")"
            PRELOAD_LINE="export LD_PRELOAD=${RESOLVED_SO_Q}\${LD_PRELOAD:+:\${LD_PRELOAD}}"
        else
            echo "Warning: Skipping LD_PRELOAD for group/world-writable ${RESOLVED_SO}" >&2
        fi
    else
        echo "Warning: Skipping LD_PRELOAD for library outside /usr/lib/: ${RESOLVED_SO}" >&2
    fi
fi

# CLI wrapper
write_wrapper "${BIN_DIR}/peektabdo" "#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH=${REPO_DIR_Q}\${PYTHONPATH:+:\${PYTHONPATH}}
exec python3 -m peektabdo.cli \"\$@\"
"

# Daemon wrapper
write_wrapper "${BIN_DIR}/peektabdo-daemon" "#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH=${REPO_DIR_Q}\${PYTHONPATH:+:\${PYTHONPATH}}
exec python3 -m peektabdo.daemon \"\$@\"
"

# UI wrapper (preloads libgtk4-layer-shell so Wayland layer-shell works properly)
write_wrapper "${BIN_DIR}/peektabdo-ui" "#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH=${REPO_DIR_Q}\${PYTHONPATH:+:\${PYTHONPATH}}
${PRELOAD_LINE}
exec python3 -m peektabdo.ui.app \"\$@\"
"

install -m 0644 "${REPO_DIR}/systemd/peektabdo-daemon.service" "${SYSTEMD_DIR}/peektabdo-daemon.service"
install -m 0644 "${REPO_DIR}/systemd/peektabdo-ui.service" "${SYSTEMD_DIR}/peektabdo-ui.service"

systemctl --user daemon-reload 2>/dev/null || true

if [[ "$ENABLE_SERVICES" == "yes" ]]; then
    systemctl --user enable --now peektabdo-daemon.service peektabdo-ui.service
    echo "PeekTabDo services enabled and started."
else
    cat <<EOF
PeekTabDo installed to ${BIN_DIR} and ${SYSTEMD_DIR}.

To enable and start both background services:
  systemctl --user enable --now peektabdo-daemon.service peektabdo-ui.service

Or run manually:
  peektabdo-daemon
  peektabdo-ui
EOF
fi

cat <<EOF

Recommended Cinnamon Keyboard Shortcuts:
  System Settings -> Keyboard -> Shortcuts -> Custom Shortcuts
    - Toggle PeekTabDo Drawer:   ${BIN_DIR}/peektabdo toggle
    - Quick Add Task:           ${BIN_DIR}/peektabdo quick-add
EOF
