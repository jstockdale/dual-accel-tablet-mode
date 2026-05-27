#!/usr/bin/env bash
# install.sh — install dual-accel-tablet-mode as a systemd user service.
# Idempotent: safe to re-run to update an existing install.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAME="dual-accel-tablet-mode"

SCRIPT_SRC="${SCRIPT_DIR}/${NAME}.py"
SERVICE_SRC="${SCRIPT_DIR}/${NAME}.service"
UDEV_SRC="${SCRIPT_DIR}/99-uinput-tablet-mode.rules"

SCRIPT_DST="/usr/local/bin/${NAME}"
SERVICE_DIR="${HOME}/.config/systemd/user"
SERVICE_DST="${SERVICE_DIR}/${NAME}.service"
UDEV_DST="/etc/udev/rules.d/99-uinput-tablet-mode.rules"

usage() {
    cat <<EOF
Usage: $0 [-h|--help]

Installs ${NAME} as a systemd user service. Steps:
  1. Verify source files and Python deps (evdev, dbus)
  2. sudo install ${SCRIPT_DST}
  3. sudo install ${UDEV_DST} + reload udev
  4. Add ${USER} to input group if needed
  5. Install ${SERVICE_DST}
  6. systemctl --user daemon-reload
  7. Enable + start (or restart) the service, if input group is active

Re-running this script overwrites the installed files and restarts the
service. Sudo is invoked only for /usr/local/bin and /etc.
EOF
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
    usage
    exit 0
fi

if [[ $EUID -eq 0 ]]; then
    echo "ERROR: do not run as root. Run as your normal user; sudo will be" >&2
    echo "       invoked for the steps that need it." >&2
    exit 1
fi

# 1. Source files present?
for f in "$SCRIPT_SRC" "$SERVICE_SRC" "$UDEV_SRC"; do
    if [[ ! -f "$f" ]]; then
        echo "ERROR: missing source file: $f" >&2
        exit 1
    fi
done

# 1b. Python deps
echo "==> checking python deps (evdev, dbus)"
if ! python3 -c "import evdev, dbus" 2>/dev/null; then
    echo "ERROR: missing python deps." >&2
    echo "       Try one of:" >&2
    echo "         sudo apt install python3-evdev python3-dbus" >&2
    echo "         sudo dnf install python3-evdev python3-dbus" >&2
    echo "         sudo pacman -S python-evdev python-dbus" >&2
    exit 1
fi

# 2. Script
echo "==> installing ${SCRIPT_DST}"
sudo install -m 755 "$SCRIPT_SRC" "$SCRIPT_DST"

# 3. udev rule + reload
echo "==> installing ${UDEV_DST}"
sudo install -m 644 "$UDEV_SRC" "$UDEV_DST"
echo "==> reloading udev"
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/uinput || true

# 4. Group membership
in_input_group=0
if id -nG "$USER" | tr ' ' '\n' | grep -qx input; then
    in_input_group=1
fi

if [[ $in_input_group -eq 0 ]]; then
    echo "==> adding ${USER} to input group"
    sudo usermod -aG input "$USER"
else
    echo "==> ${USER} already in input group"
fi

# 5. User service unit
echo "==> installing ${SERVICE_DST}"
mkdir -p "$SERVICE_DIR"
install -m 644 "$SERVICE_SRC" "$SERVICE_DST"

# 6. systemd reload
echo "==> reloading systemd user instance"
systemctl --user daemon-reload

# 7. Enable / start / restart
if [[ $in_input_group -eq 1 ]]; then
    if systemctl --user is-active --quiet "${NAME}.service"; then
        echo "==> restarting service to pick up changes"
        systemctl --user restart "${NAME}.service"
    else
        echo "==> enabling and starting service"
        systemctl --user enable --now "${NAME}.service"
    fi
    cat <<EOF

Done. Verify with:
  systemctl --user status ${NAME}.service
  journalctl --user -fu ${NAME}.service
EOF
else
    cat <<EOF

Install complete, but ${USER} was just added to the input group. You must
log out and back in for the membership to take effect, then run:

  systemctl --user enable --now ${NAME}.service

Verify with:
  systemctl --user status ${NAME}.service
EOF
fi
