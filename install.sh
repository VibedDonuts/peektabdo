#!/usr/bin/env bash
# Installer for PeekTabDo (no sudo required).
# Author: AtomicDonuts

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SYSTEMD_DIR="${HOME}/.config/systemd/user"
DESKTOP_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/applications"
DESKTOP_FILE="${DESKTOP_DIR}/io.github.atomicdonuts.PeekTabDo.desktop"
ICONS_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/icons/hicolor"
ICON_SIZES=(48 96 128 256 512)
LAYER_SHELL_SONAME="libgtk4-layer-shell.so.0"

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
    rm -f "${DESKTOP_FILE}"
    for sz in "${ICON_SIZES[@]}"; do
        rm -f "${ICONS_DIR}/${sz}x${sz}/apps/io.github.atomicdonuts.PeekTabDo.png"
    done
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -f -t "${ICONS_DIR}" 2>/dev/null || true
    fi
    systemctl --user daemon-reload 2>/dev/null || true
    echo "PeekTabDo uninstalled. User data under ~/.local/share/peektabdo and ~/.config/peektabdo was preserved."
    exit 0
fi

mkdir -p "${BIN_DIR}" "${SYSTEMD_DIR}" "${DESKTOP_DIR}"

if ! python3 -c "import gi, aiohttp, icalendar, dateutil" 2>/dev/null; then
    echo "Warning: Some Python dependencies are missing (gi, aiohttp, icalendar, dateutil)." >&2
    echo "Install them on Linux Mint / Ubuntu / Debian with:" >&2
    echo "  sudo nala install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libgtk4-layer-shell0 python3-dateutil python3-icalendar python3-aiohttp" >&2
fi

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

# Discover libgtk4-layer-shell.so.0 across multiarch paths and validate permissions.
find_layer_shell() {
    local candidate=""
    local resolved=""
    if command -v ldconfig >/dev/null 2>&1; then
        while IFS= read -r candidate; do
            if [[ -n "${candidate}" && -f "${candidate}" ]]; then
                resolved="$(readlink -f "${candidate}")"
                if [[ "${resolved}" == /usr/lib/* || "${resolved}" == /usr/lib64/* ]]; then
                    printf '%s' "${resolved}"
                    return 0
                fi
            fi
        done < <(ldconfig -p 2>/dev/null | awk -v soname="${LAYER_SHELL_SONAME}" '$1 == soname { print $NF }')
    fi
    if command -v dpkg-architecture >/dev/null 2>&1; then
        local multiarch
        multiarch="$(dpkg-architecture -qDEB_HOST_MULTIARCH 2>/dev/null || true)"
        if [[ -n "${multiarch}" && -f "/usr/lib/${multiarch}/${LAYER_SHELL_SONAME}" ]]; then
            printf '%s' "/usr/lib/${multiarch}/${LAYER_SHELL_SONAME}"
            return 0
        fi
    fi
    local dir
    for dir in /usr/lib/x86_64-linux-gnu /usr/lib/aarch64-linux-gnu /usr/lib/arm-linux-gnueabihf /usr/lib64 /usr/lib; do
        if [[ -f "${dir}/${LAYER_SHELL_SONAME}" ]]; then
            printf '%s' "${dir}/${LAYER_SHELL_SONAME}"
            return 0
        fi
    done
    return 1
}

PRELOAD_LINE=""
LAYER_SHELL_SO="$(find_layer_shell || true)"
if [[ -n "${LAYER_SHELL_SO}" && -f "${LAYER_SHELL_SO}" ]]; then
    RESOLVED_SO="$(readlink -f "${LAYER_SHELL_SO}")"
    if [[ "${RESOLVED_SO}" == /usr/lib/* || "${RESOLVED_SO}" == /usr/lib64/* ]]; then
        SO_MODE="$(stat -c '%a' "${RESOLVED_SO}")"
        if [[ $(( 8#${SO_MODE} & 0022 )) -eq 0 ]]; then
            RESOLVED_SO_Q="$(printf '%q' "${RESOLVED_SO}")"
            PRELOAD_LINE="export LD_PRELOAD=${RESOLVED_SO_Q}\${LD_PRELOAD:+:\${LD_PRELOAD}}"
        else
            echo "Warning: Skipping LD_PRELOAD for group/world-writable ${RESOLVED_SO}" >&2
        fi
    else
        echo "Warning: Skipping LD_PRELOAD for library outside /usr/lib*: ${RESOLVED_SO}" >&2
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

for sz in "${ICON_SIZES[@]}"; do
    src_icon="${REPO_DIR}/assets/icons/hicolor/${sz}x${sz}/apps/io.github.atomicdonuts.PeekTabDo.png"
    dst_dir="${ICONS_DIR}/${sz}x${sz}/apps"
    if [[ -f "${src_icon}" ]]; then
        mkdir -p "${dst_dir}"
        install -m 0644 "${src_icon}" "${dst_dir}/io.github.atomicdonuts.PeekTabDo.png"
    fi
done
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "${ICONS_DIR}" 2>/dev/null || true
fi

cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Type=Application
Name=PeekTabDo
Comment=Interactive Wayland side-tab To-Do and Reminder drawer
Exec=${BIN_DIR}/peektabdo toggle
Icon=io.github.atomicdonuts.PeekTabDo
Terminal=false
NoDisplay=true
Categories=Utility;
EOF
chmod 0644 "${DESKTOP_FILE}"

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
