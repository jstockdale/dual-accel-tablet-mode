#!/usr/bin/env bash
# uninstall.sh — remove dual-accel-tablet-mode.
set -euo pipefail

NAME="dual-accel-tablet-mode"
SCRIPT_DST="/usr/local/bin/${NAME}"
SERVICE_DST="${HOME}/.config/systemd/user/${NAME}.service"
SERVICE_DROPIN_DIR="${HOME}/.config/systemd/user/${NAME}.service.d"
UDEV_DST="/etc/udev/rules.d/99-uinput-tablet-mode.rules"

usage() {
    cat <<EOF
Usage: $0 [-h|--help] [--purge]

Removes ${NAME} installed by ./install.sh.

Default steps:
  - stop + disable user service
  - remove user service unit
  - remove /usr/local/bin script
  - remove udev rule and reload udev

With --purge, also:
  - remove drop-in overrides under ${SERVICE_DROPIN_DIR}
  - remove ${USER} from the input group
EOF
}

purge=0
case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    --purge)   purge=1 ;;
    "")        ;;
    *)         usage >&2; exit 1 ;;
esac

if [[ $EUID -eq 0 ]]; then
    echo "ERROR: do not run as root. Run as your normal user; sudo will be" >&2
    echo "       invoked for the steps that need it." >&2
    exit 1
fi

# Stop + disable service if known to systemd
if systemctl --user list-unit-files "${NAME}.service" --no-legend 2>/dev/null | grep -q .; then
    echo "==> stopping and disabling service"
    systemctl --user disable --now "${NAME}.service" 2>/dev/null || true
fi

# Remove unit file
if [[ -f "$SERVICE_DST" ]]; then
    echo "==> removing ${SERVICE_DST}"
    rm -f "$SERVICE_DST"
fi

# Drop-ins (only on --purge; user may have customizations they want to keep)
if [[ $purge -eq 1 && -d "$SERVICE_DROPIN_DIR" ]]; then
    echo "==> removing ${SERVICE_DROPIN_DIR}"
    rm -rf "$SERVICE_DROPIN_DIR"
fi

# systemd reload
systemctl --user daemon-reload 2>/dev/null || true

# Script
if [[ -f "$SCRIPT_DST" ]]; then
    echo "==> removing ${SCRIPT_DST}"
    sudo rm -f "$SCRIPT_DST"
fi

# udev rule
if [[ -f "$UDEV_DST" ]]; then
    echo "==> removing ${UDEV_DST}"
    sudo rm -f "$UDEV_DST"
    sudo udevadm control --reload-rules
fi

# Group membership (only on --purge)
if [[ $purge -eq 1 ]]; then
    if id -nG "$USER" | tr ' ' '\n' | grep -qx input; then
        echo "==> removing ${USER} from input group"
        sudo gpasswd -d "$USER" input
        echo "    (takes effect on next login)"
    fi
fi

echo ""
echo "Uninstall complete."
