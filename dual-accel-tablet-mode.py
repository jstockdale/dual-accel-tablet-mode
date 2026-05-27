#!/usr/bin/env python3
"""Dual-accel hinge / tablet-mode daemon for laptops with separate display + base
BOSC0200 accelerometers (e.g. Lenovo Yoga / Flex hardware on Linux).

Reads the two IIO accelerometers, computes a hinge angle, debounces it, emits
SW_TABLET_MODE via uinput when crossing 270°, caches and restores the user's
display rotation across tablet transitions via Mutter's DisplayConfig D-Bus,
and optionally suspends the system when the lid is closed (small angle).
"""

import argparse
import glob
import logging
import math
import os
import signal
import sys
import time

import dbus
from evdev import UInput, ecodes as e


# ---- Geometry / state-machine constants ------------------------------------

TABLET_THRESHOLD = 270.0          # virtual angle ≥ this → tablet
TABLET_VIRTUAL_CEILING = 450.0    # upper bound on the 360+x rollover window
ROLLOVER_THRESHOLD = 90.0         # in tablet & hinge ≤ this → treat as 360+hinge
DEFAULT_SLEEP_THRESHOLD = 3.0     # degrees; below this, lid is "closed"
SLEEP_REARM_ANGLE = 30.0          # lid must open past this to re-arm sleep
DEFAULT_POLL_INTERVAL = 0.5       # seconds between samples
DEFAULT_DEBOUNCE_SAMPLES = 3      # consecutive samples needed to commit a transition
DEFAULT_SLEEP_DEBOUNCE_SAMPLES = 3  # consecutive sub-threshold samples needed to suspend
MIN_GRAVITY_MAGNITUDE = 100.0     # raw units; reject readings below this.
                                  # On BOSC0200 with the default IIO scale,
                                  # 1G ≈ 500 raw units, so 100 gives ~5x
                                  # headroom while still catching truly-zero
                                  # readings from uninitialized or glitched
                                  # sensors.


log = logging.getLogger("hinged")

# Process-global mutable state (kept small and explicit)
_shutdown_requested = False
_dry_run = False
_session_bus = None
_system_bus = None
_mutter_iface = None
_logind_iface = None
_read_failures = 0


# ---- Small utilities -------------------------------------------------------

class StableDetector:
    """Returns True only once a boolean condition has held for N consecutive
    samples. Resets to 0 on any False sample. Used to debounce tablet entry,
    tablet exit, and the sleep trigger."""

    def __init__(self, required_samples):
        self.required = max(1, int(required_samples))
        self.count = 0

    def check(self, condition):
        if condition:
            if self.count < self.required:
                self.count += 1
        else:
            self.count = 0
        return self.count >= self.required


def magnitude(reading):
    x, y, z = reading
    return math.sqrt(x * x + y * y + z * z)


def lid_planes_angle(disp, base, disp_mag, base_mag):
    """Angle in [0°, 180°] between the display and base sensor gravity
    vectors, computed via dot product. Stable everywhere — no ±180° wrap
    noise like the atan2-based hinge_angle.

    Empirical mapping on Lenovo Yoga-class BOSC0200 hardware
    (display + base sensors, mount-matrix-corrected via hwdb):
        lid closed (clamshell)    → planes ≈ 85°
        lid at ~10°               → planes ≈ 88°
        lid at ~55°               → planes ≈ 95°
        lid at ~125° (normal use) → planes ≈ 135°
        lid flat (180°)           → planes ≈ 180°
    Roughly: planes_angle ≈ 180° − (lid_angle / something), monotonic but
    nonlinear, and the gap between "closed" and "wide open" is only ~95°.

    Currently unused for control (the atan2 hinge_angle plus phase-unwrap
    is sufficient), kept available for diagnostic logging and potential
    future dual-check.
    """
    dot = disp[0]*base[0] + disp[1]*base[1] + disp[2]*base[2]
    cos_angle = dot / (disp_mag * base_mag)
    # Clamp to avoid acos domain errors from tiny float overshoot
    cos_angle = max(-1.0, min(1.0, cos_angle))
    return math.degrees(math.acos(cos_angle))


# ---- Sensor discovery and reading ------------------------------------------

def discover_accel_paths():
    """Locate the display and base BOSC0200 accelerometer iio device paths.

    Walks /sys/bus/iio/devices/ and resolves each iio:deviceN symlink to its
    realpath, which embeds the ACPI ID. The base sensor's ACPI ID is suffixed
    with :base; the display sensor is plain :00 (or similar). Returns the
    iio:deviceN symlink paths, which are more stable than the resolved paths.
    """
    display = None
    base = None
    for link in sorted(glob.glob('/sys/bus/iio/devices/iio:device*')):
        try:
            real = os.path.realpath(link)
        except OSError:
            continue
        if 'BOSC0200:base' in real:
            base = link
        elif 'BOSC0200' in real:
            display = link
    return display, base


def read_accel(path):
    global _read_failures
    try:
        with open(f"{path}/in_accel_x_raw", "r") as fx, \
             open(f"{path}/in_accel_y_raw", "r") as fy, \
             open(f"{path}/in_accel_z_raw", "r") as fz:
            reading = (float(fx.read().strip()),
                       float(fy.read().strip()),
                       float(fz.read().strip()))
        _read_failures = 0
        return reading
    except OSError as err:
        _read_failures += 1
        # Log at 1, 10, 100, 1000... to avoid spamming during driver outages
        if _read_failures == 1 or (_read_failures > 0 and
                                   math.log10(_read_failures).is_integer()):
            log.warning("accel read failed on %s (count=%d): %s",
                        path, _read_failures, err)
        return None


# ---- D-Bus (cached interfaces) ---------------------------------------------

def _mutter():
    global _session_bus, _mutter_iface
    if _mutter_iface is None:
        _session_bus = dbus.SessionBus()
        obj = _session_bus.get_object('org.gnome.Mutter.DisplayConfig',
                                      '/org/gnome/Mutter/DisplayConfig')
        _mutter_iface = dbus.Interface(obj, 'org.gnome.Mutter.DisplayConfig')
    return _mutter_iface


def _logind():
    global _system_bus, _logind_iface
    if _logind_iface is None:
        _system_bus = dbus.SystemBus()
        obj = _system_bus.get_object('org.freedesktop.login1',
                                     '/org/freedesktop/login1')
        _logind_iface = dbus.Interface(obj, 'org.freedesktop.login1.Manager')
    return _logind_iface


def get_current_transform():
    """Return the current Mutter rotation transform id (0–7), or None on error.

    Returning None lets callers distinguish "haven't sampled yet" from a real
    transform value of 0 (landscape).
    """
    try:
        _, _, logical_monitors, _ = _mutter().GetCurrentState()
        if logical_monitors:
            x, y, scale, transform, is_primary, linked_monitors, props = logical_monitors[0]
            return int(transform)
    except Exception as err:
        log.debug("get_current_transform failed: %s", err)
    return None


def force_monitors_transform(target_transform):
    """Apply target_transform to all logical monitors via Mutter DisplayConfig.

    GetCurrentState returns logical monitors of type a(iiduba(ssss)a{sv}) –
    each output is (connector, vendor, product, serial). ApplyMonitorsConfig
    expects a(iiduba(ssa{sv})) – each output is (connector, mode_id, props).
    We translate by extracting the current mode id for each connector from the
    monitors array (the mode flagged is-current, falling back to the first
    mode), then rebuild the Apply payload with explicit dbus signatures.
    """
    if _dry_run:
        log.info("[dry-run] would ApplyMonitorsConfig(transform=%d)", target_transform)
        return
    try:
        iface = _mutter()
        serial, monitors, logical_monitors, _ = iface.GetCurrentState()

        # connector -> current mode id, from the physical monitors array.
        # Each monitor is ((connector, vendor, product, serial),
        #                  a(siiddada{sv}) modes, a{sv} props).
        # Each mode is (id, w, h, refresh, preferred_scale, scales, properties).
        connector_to_mode = {}
        for monitor in monitors:
            monitor_spec, modes, _mprops = monitor
            connector = str(monitor_spec[0])
            current_mode_id = None
            for mode in modes:
                mode_props = mode[6]
                if 'is-current' in mode_props and bool(mode_props['is-current']):
                    current_mode_id = str(mode[0])
                    break
            if current_mode_id is None and len(modes) > 0:
                current_mode_id = str(modes[0][0])
            if current_mode_id is not None:
                connector_to_mode[connector] = current_mode_id

        updated_monitors = []
        for lm in logical_monitors:
            lm_x, lm_y, lm_scale, _lm_transform, lm_is_primary, lm_outputs, _lm_props = lm

            apply_outputs = dbus.Array([], signature='(ssa{sv})')
            for output in lm_outputs:
                connector = str(output[0])
                mode_id = connector_to_mode.get(connector, '')
                apply_outputs.append(dbus.Struct(
                    (dbus.String(connector),
                     dbus.String(mode_id),
                     dbus.Dictionary({}, signature='sv')),
                    signature='ssa{sv}'
                ))

            updated_monitors.append(dbus.Struct(
                (dbus.Int32(lm_x),
                 dbus.Int32(lm_y),
                 dbus.Double(lm_scale),
                 dbus.UInt32(target_transform),
                 dbus.Boolean(lm_is_primary),
                 apply_outputs),
                signature='iiduba(ssa{sv})'
            ))

        iface.ApplyMonitorsConfig(
            dbus.UInt32(serial),
            dbus.UInt32(1),  # 0=verify, 1=temporary, 2=persistent
            dbus.Array(updated_monitors, signature='(iiduba(ssa{sv}))'),
            dbus.Dictionary({}, signature='sv')
        )
    except Exception as err:
        log.warning("ApplyMonitorsConfig failed: %s", err)


def suspend_system():
    if _dry_run:
        log.info("[dry-run] would suspend via logind")
        return
    log.debug("calling logind Suspend()")
    try:
        _logind().Suspend(dbus.Boolean(True))  # interactive=True permits polkit
        log.debug("logind Suspend() returned")
    except Exception as err:
        log.warning("Suspend failed: %s", err)


# ---- Signal handling -------------------------------------------------------

def _install_signal_handlers():
    def handler(signum, frame):
        global _shutdown_requested
        log.info("caught signal %d, exiting", signum)
        _shutdown_requested = True
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


# ---- UInput wrappers (real + dry-run) --------------------------------------

class _DryRunUInput:
    def write(self, *args):
        log.info("[dry-run] UInput.write%s", args)

    def syn(self):
        pass

    def close(self):
        pass


def _make_uinput():
    if _dry_run:
        return _DryRunUInput()
    return UInput({e.EV_SW: [e.SW_TABLET_MODE]})


# ---- Main loop -------------------------------------------------------------

def main():
    global _dry_run

    parser = argparse.ArgumentParser(
        description="Dual-accel hinge/tablet-mode daemon")
    parser.add_argument('-s', '--sleep', action='store_true',
                        help='suspend when lid angle drops below --sleep-threshold')
    parser.add_argument('--sleep-threshold', type=float,
                        default=DEFAULT_SLEEP_THRESHOLD,
                        help=f'hinge angle (°) below which to suspend '
                             f'(default: {DEFAULT_SLEEP_THRESHOLD})')
    parser.add_argument('--poll-interval', type=float,
                        default=DEFAULT_POLL_INTERVAL,
                        help=f'seconds between samples '
                             f'(default: {DEFAULT_POLL_INTERVAL})')
    parser.add_argument('--debounce', type=int,
                        default=DEFAULT_DEBOUNCE_SAMPLES,
                        help=f'consecutive samples required to commit a state '
                             f'transition (default: {DEFAULT_DEBOUNCE_SAMPLES})')
    parser.add_argument('--sleep-debounce', type=int,
                        default=DEFAULT_SLEEP_DEBOUNCE_SAMPLES,
                        help=f'consecutive sub-threshold samples required to '
                             f'trigger sleep (default: '
                             f'{DEFAULT_SLEEP_DEBOUNCE_SAMPLES}). Separate '
                             f'from --debounce so suspend sensitivity can be '
                             f'tuned independently of tablet-mode sensitivity.')
    parser.add_argument('--display-path',
                        help='override autodetected display sensor sysfs path')
    parser.add_argument('--base-path',
                        help='override autodetected base sensor sysfs path')
    parser.add_argument('--dry-run', action='store_true',
                        help='log actions but do not open UInput, suspend, '
                             'or apply display transforms')
    parser.add_argument('-q', '--quiet', action='store_true',
                        help='suppress the per-tick angle log line')
    parser.add_argument('-v', '--verbose', action='store_true',
                        help='enable debug logging (raw accel values, etc.)')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)s %(message)s',
        datefmt='%H:%M:%S')

    _dry_run = args.dry_run

    # Sensor paths
    auto_display, auto_base = discover_accel_paths()
    display_path = args.display_path or auto_display
    base_path = args.base_path or auto_base
    if not display_path or not base_path:
        log.error("could not locate accelerometers (display=%s base=%s); "
                  "specify --display-path and --base-path manually",
                  display_path, base_path)
        return 2
    log.info("display sensor: %s", display_path)
    log.info("base sensor:    %s", base_path)

    # Session sanity check
    session_type = os.environ.get('XDG_SESSION_TYPE', 'unknown')
    if session_type != 'wayland':
        log.warning("XDG_SESSION_TYPE=%s; ApplyMonitorsConfig is Mutter/Wayland "
                    "only and will no-op on X11", session_type)

    # Hardware switch (or its dry-run stub)
    ui = _make_uinput()
    _install_signal_handlers()

    # Debouncers
    tablet_detector = StableDetector(args.debounce)
    laptop_detector = StableDetector(args.debounce)
    sleep_detector = StableDetector(args.sleep_debounce)

    # Runtime state
    is_tablet = False
    sleep_armed = True
    last_laptop_transform = get_current_transform() or 0
    prev_hinge_angle = None       # for phase-unwrap of the hinge calculation

    log.info("dual-accel hinge daemon running (debounce=%d samples, "
             "poll=%.2fs, dry_run=%s)",
             args.debounce, args.poll_interval, _dry_run)
    if args.sleep:
        log.info("sleep-on-close enabled (threshold %.1f°, re-arm %.1f°)",
                 args.sleep_threshold, SLEEP_REARM_ANGLE)

    try:
        while not _shutdown_requested:
            time.sleep(args.poll_interval)

            disp_reading = read_accel(display_path)
            base_reading = read_accel(base_path)
            if disp_reading is None or base_reading is None:
                continue

            # Zero-magnitude guard: reject uninitialized / driver-glitch samples
            # (notably common in the moments right after S3 resume).
            disp_mag = magnitude(disp_reading)
            base_mag = magnitude(base_reading)
            if disp_mag < MIN_GRAVITY_MAGNITUDE or base_mag < MIN_GRAVITY_MAGNITUDE:
                log.debug("skipping low-magnitude reading (disp=%.0f base=%.0f)",
                          disp_mag, base_mag)
                continue

            dx, dy, dz = disp_reading
            bx, by, bz = base_reading
            log.debug("disp(%.0f,%.0f,%.0f) base(%.0f,%.0f,%.0f)",
                      dx, dy, dz, bx, by, bz)

            # Hinge angle calculation (axis mapping per existing empirical fit)
            disp_angle = math.degrees(math.atan2(dx, dz))
            base_angle = math.degrees(math.atan2(by, bz))
            hinge_angle = disp_angle - base_angle
            if hinge_angle < 0:
                hinge_angle += 360.0

            # Phase-unwrap relative to previous sample. Lid sitting at
            # physical ~0° produces raw differences that fluctuate ±2° around
            # zero; the [0,360) wrap snaps the negative ones to ~358°, which
            # falls in the tablet window (≥270°) and triggers false tablet
            # mode entries. The hinge cannot physically move >180° per 0.5s
            # sample, so any apparent jump that large is the wrap, not motion;
            # adjust by ±360° to keep the angle continuous and let small
            # negative values pass through naturally.
            if prev_hinge_angle is not None:
                delta = hinge_angle - prev_hinge_angle
                if delta > 180:
                    hinge_angle -= 360.0
                elif delta < -180:
                    hinge_angle += 360.0
            prev_hinge_angle = hinge_angle

            if not args.quiet:
                log.info("hinge angle: %.1f°", hinge_angle)

            # Track the user's intended laptop-mode rotation continuously, so
            # the restore target reflects any rotation the user made while in
            # laptop mode (and isn't a stale value from session start).
            if not is_tablet:
                t = get_current_transform()
                if t is not None:
                    last_laptop_transform = t

            # 270° rollover: once in tablet, a hinge_angle that wraps back
            # under 90° is interpreted as 360+x to stay above the threshold.
            if is_tablet and hinge_angle <= ROLLOVER_THRESHOLD:
                virtual_angle = 360.0 + hinge_angle
            else:
                virtual_angle = hinge_angle

            in_tablet_window = (TABLET_THRESHOLD <= virtual_angle <
                                TABLET_VIRTUAL_CEILING)
            tablet_stable = tablet_detector.check(in_tablet_window)
            laptop_stable = laptop_detector.check(not in_tablet_window)

            if tablet_stable and not is_tablet:
                log.info("--> TABLET MODE (cached rotation transform=%d)",
                         last_laptop_transform)
                ui.write(e.EV_SW, e.SW_TABLET_MODE, 1)
                ui.syn()
                is_tablet = True
            elif laptop_stable and is_tablet:
                log.info("--> LAPTOP MODE (restoring rotation transform=%d)",
                         last_laptop_transform)
                ui.write(e.EV_SW, e.SW_TABLET_MODE, 0)
                ui.syn()
                is_tablet = False
                force_monitors_transform(last_laptop_transform)

            # Sleep-on-close. Tablet mode can produce small hinge_angle values
            # due to the 270° rollover, so gate on is_tablet. Re-arm is not
            # debounced; suspend is.
            if args.sleep and not is_tablet:
                planes_angle = lid_planes_angle(disp_reading, base_reading,
                                                disp_mag, base_mag)
                atan_closed = hinge_angle < args.sleep_threshold
                log.debug("sleep check: hinge=%.1f° planes=%.1f° "
                          "atan_closed=%s",
                          hinge_angle, planes_angle, atan_closed)
                small_stable = sleep_detector.check(atan_closed)
                if small_stable and sleep_armed:
                    log.info("--> lid closed (hinge=%.1f° planes=%.1f°), "
                             "suspending", hinge_angle, planes_angle)
                    sleep_armed = False
                    suspend_system()
                elif hinge_angle > SLEEP_REARM_ANGLE and not sleep_armed:
                    log.info("sleep re-armed (lid past %.1f°)", SLEEP_REARM_ANGLE)
                    sleep_armed = True
    finally:
        ui.close()

    return 0


if __name__ == '__main__':
    sys.exit(main())
