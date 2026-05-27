# dual-accel-tablet-mode — install as a systemd user service

The daemon needs Mutter's session-bus DisplayConfig to restore display
rotation on tablet-to-laptop transitions, so it's set up as a systemd
*user* service. It starts when you log into your Wayland session and
stops when you log out. (A system-service split for greeter-time support
is documented at the bottom for later.)

## Prerequisites

Python dependencies (install via distro packages or pip):

- `python3-evdev`
- `python3-dbus`

## Quick install (scripted)

From the directory containing all four files:

```bash
./install.sh
```

The script is idempotent — re-run it any time the `.py`, `.service`, or
`.rules` file changes to push the update and restart the service.

To remove:

```bash
./uninstall.sh            # removes daemon, unit, udev rule
./uninstall.sh --purge    # also removes drop-in overrides + input group membership
```

Both scripts refuse to run as root; they invoke `sudo` internally only
for the steps that touch `/usr/local/bin` and `/etc`.

## Manual install (one time)

```bash
# 1. Drop the script in /usr/local/bin (no .py extension is conventional)
sudo install -m 755 dual-accel-tablet-mode.py \
    /usr/local/bin/dual-accel-tablet-mode

# 2. Install the udev rule that opens /dev/uinput to the input group
sudo install -m 644 99-uinput-tablet-mode.rules /etc/udev/rules.d/

# 3. Reload udev and re-trigger so the rule applies without a reboot
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/uinput

# 4. Add yourself to the input group (re-login required after this)
sudo usermod -aG input "$USER"

# 5. Install the user service unit
mkdir -p ~/.config/systemd/user
install -m 644 dual-accel-tablet-mode.service \
    ~/.config/systemd/user/

# 6. Reload, enable, start
systemctl --user daemon-reload
systemctl --user enable --now dual-accel-tablet-mode.service
```

After step 4 you must log out and back in for group membership to take
effect. Step 6 will only succeed once you're back in a session that's
in the `input` group.

## Verify

```bash
systemctl --user status dual-accel-tablet-mode.service
journalctl --user -u dual-accel-tablet-mode.service -f
```

You should see startup lines for sensor discovery and sleep-on-close
enable. Fold the laptop past 270° and watch for a `--> TABLET MODE` line.

## Tweaking flags

Default `ExecStart` is:

```
/usr/local/bin/dual-accel-tablet-mode --sleep --quiet
```

To change flags (drop `--sleep`, raise `--debounce`, pin sensor paths
with `--display-path` / `--base-path`, etc.), use a drop-in override:

```bash
systemctl --user edit dual-accel-tablet-mode.service
```

That writes to `~/.config/systemd/user/dual-accel-tablet-mode.service.d/override.conf`
and survives reinstalls. In the override paste:

```ini
[Service]
ExecStart=
ExecStart=/usr/local/bin/dual-accel-tablet-mode --sleep --debounce 2 -v
```

The bare `ExecStart=` line is required to clear the inherited value
before setting a new one.

## Later: greeter-time support via a split

The current user service can't run at the GDM greeter (no user session
yet) and can't run in a non-graphical login (no Mutter to talk to).
If you want SW_TABLET_MODE + sleep to work before login, split into:

- **System service (root)**: handles UInput synthesis + logind suspend
  only. Skips `force_monitors_transform`. Runs from boot.
- **User service (this one)**: handles rotation restore only. Listens
  for tablet-mode transitions from the system service (e.g. via a small
  IPC socket or a watched flag file) and applies the cached transform.

The current script already has the structure for this — `force_monitors_transform`
is isolated and the tablet-mode emission is one call. A `--no-rotation`
flag on the system side and a small companion daemon on the user side
is the smallest version of the split.

## Uninstall

```bash
systemctl --user disable --now dual-accel-tablet-mode.service
rm ~/.config/systemd/user/dual-accel-tablet-mode.service
sudo rm /usr/local/bin/dual-accel-tablet-mode
sudo rm /etc/udev/rules.d/99-uinput-tablet-mode.rules
sudo udevadm control --reload-rules
# optional: sudo gpasswd -d "$USER" input
```

## Troubleshooting

### Tablet mode triggers but screen doesn't rotate

The daemon emits `SW_TABLET_MODE`; screen rotation in tablet mode is
handled by `iio-sensor-proxy` + GNOME. If folding past 270° toggles
GNOME's tablet UI (on-screen keyboard, palm rejection) but the screen
doesn't rotate, the chain breaks somewhere downstream.

Step 1 — verify our switch is firing:

```bash
sudo evtest                  # pick "py-evdev-uinput"
# Fold past 270°; expect: type 5 (EV_SW), code 1 (SW_TABLET_MODE), value 1
```

Step 2 — verify `iio-sensor-proxy` reads the *display* accelerometer:

```bash
monitor-sensor
# In tablet mode, physically rotate the display. Expect "Accelerometer
# orientation changed: ..." events. If you only see "Tilt changed: ...",
# iio-sensor-proxy is reading the base sensor (which doesn't rotate
# when you spin the display) — go to step 3.
```

Step 3 — split the hwdb so the two accelerometers get distinct
`ACCEL_LOCATION` tags. The common mistake is a single entry with a
wildcard that matches both:

```
# /etc/udev/hwdb.d/61-sensor-local.hwdb — WRONG, matches both sensors
sensor:modalias:acpi:BOSC0200*:*
 ACCEL_MOUNT_MATRIX=1, 0, 0; 0, 1, 0; 0, 0, -1
 ACCEL_LOCATION=display
```

Correct version splits on the ACPI instance suffix:

```
# Display accelerometer (lid half)
sensor:modalias:acpi:BOSC0200:00*
 ACCEL_MOUNT_MATRIX=1, 0, 0; 0, 1, 0; 0, 0, -1
 ACCEL_LOCATION=display

# Base accelerometer (keyboard half)
sensor:modalias:acpi:BOSC0200:base*
 ACCEL_MOUNT_MATRIX=1, 0, 0; 0, 1, 0; 0, 0, -1
 ACCEL_LOCATION=base
```

Reload after editing:

```bash
sudo systemd-hwdb update
sudo udevadm control --reload
sudo udevadm trigger -s iio
sudo systemctl restart iio-sensor-proxy
monitor-sensor               # confirm "Accelerometer orientation changed" now fires
```

Verify the tagging with `udevadm info /sys/bus/iio/devices/iio:device0`
and `iio:device1` — one should now show `ACCEL_LOCATION=display`, the
other `ACCEL_LOCATION=base`.

The mount matrix above is correct for at least one Lenovo Yoga model;
if rotation lands at the wrong angle once everything else works,
tweak the matrix per
<https://www.kernel.org/doc/html/latest/iio/iio_internals.html#mount-matrix>.

### Screen rotates in tablet mode but locks back to landscape

GNOME's `orientation-lock` setting overrides everything else. Check
and unset:

```bash
gsettings get org.gnome.settings-daemon.peripherals.touchscreen orientation-lock
# If 'true':
gsettings set org.gnome.settings-daemon.peripherals.touchscreen orientation-lock false
```

The rotation-lock toggle in GNOME's quick settings panel (top-right
menu) is the same setting and persists.

### Tablet mode never triggers (`evtest` shows nothing)

Means our `ui.write()` isn't reaching the kernel. Almost always a
permissions issue on `/dev/uinput`. Verify:

```bash
ls -l /dev/uinput            # should be crw-rw---- root input
id                           # current user should include 'input'
```

If the group's missing, log out and back in after `usermod -aG input`.
If the device mode is wrong, the udev rule isn't loaded:

```bash
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/uinput
ls -l /dev/uinput
```

### Suspend triggers when I'm folding into tablet mode, not closing the lid

Lower `--debounce` is more responsive but more prone to misfires near
thresholds. Raise it for safety:

```bash
systemctl --user edit dual-accel-tablet-mode.service
# Add:
# [Service]
# ExecStart=
# ExecStart=/usr/local/bin/dual-accel-tablet-mode --sleep --quiet --debounce 5
```

