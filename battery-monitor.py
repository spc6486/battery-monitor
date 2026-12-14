#!/usr/bin/env python3
"""
Battery Monitor — UPS tray indicator for Raspberry Pi.

Supports both SunFounder PiPower 5 (I2C) and MakerFocus V3/V3P (UART).
Auto-detects which hardware is present at startup.

Install location: /opt/battery-monitor/
Config location:  /etc/battery-monitor/battery.conf
"""

import os
import datetime
import shutil
import sys
import re
import glob
import time
import json
import threading
import subprocess
import tempfile
import signal
import fcntl
import shlex
import queue
from concurrent.futures import ThreadPoolExecutor
from collections import deque

from battery_core import (BatteryLoad, MAX_SAMPLE_GAP, NOMINAL_VOLTS, POLL_SECONDS,
                          STATUS_MAX_AGE, Throughput, atomic_json, atomic_text, plausible_number,
                          runtime_minutes, sample_age, utc_now)

import gi
gi.require_version("Gtk", "3.0")
try:
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
except (ValueError, ImportError):
    AppIndicator3 = None

from gi.repository import Gtk, GLib, Gdk, Gio

try:
    import serial
except ImportError:
    serial = None

try:
    import smbus2
except ImportError:
    smbus2 = None

try:
    import yaml
except ImportError:
    yaml = None


# ═══════════════════════════════════════════════════════════════
# Constants
# ═══════════════════════════════════════════════════════════════

APP_ID = "battery-monitor"
VERSION = "2.4.0"
CONFIG_PATH = "/etc/battery-monitor/battery.conf"
POWEROFF_HELPER = "/opt/battery-monitor/power-off-on-halt.sh"


def power_off_on_halt_state():
    """True/False for the Pi 5 bootloader's POWER_OFF_ON_HALT, None if unknown."""
    try:
        r = subprocess.run(["sudo", "-n", POWEROFF_HELPER, "status"],
                           capture_output=True, text=True, timeout=20)
        out = r.stdout.strip()
        if out == "1":
            return True
        if out == "0":
            return False
    except Exception:
        pass
    return None

# Status file for external consumers (e.g. serial bridge)
_runtime = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
SERVICE_STATUS = "/run/battery-monitor/status.json"
SESSION_DIR = f"/run/user/{os.getuid()}"
STATE_PATH = os.path.expanduser("~/.local/state/battery-monitor/soc.json")
RESET_REQUEST = os.path.join(os.path.dirname(STATE_PATH), "reset-learning.json")
REFRESH_STATUS = os.path.join(_runtime, "battery-monitor-refresh.json")

# V3P protocol parsing
LINE_PAT = re.compile(
    r"(?i)\$?\s*SmartUPS\s+([^,]+),\s*Vin\s+(\w+)\s*,"
    r"\s*BATCAP\s+(\d+)\s*,\s*Vout\s+(\d+)"
)

VIN_AC = {"GOOD", "OK"}
VIN_BAT = {"NG", "BAD"}

# PiPower 5 I2C
PIPOWER5_ADDR = 0x5C
PIPOWER5_BUS = 1

# sysfs paths
GOVERNOR_PATH = "/sys/devices/system/cpu/cpufreq/policy0/scaling_governor"
AVAIL_FREQ_PATH = (
    "/sys/devices/system/cpu/cpufreq/policy0/scaling_available_frequencies"
)
MAX_FREQ_PATH = "/sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq"
CUR_FREQ_PATH = "/sys/devices/system/cpu/cpufreq/policy0/scaling_cur_freq"

# Default config
DEFAULT_CONFIG = {
    "serial": {
        "port": "/dev/ttyAMA0",
        "baud": 9600,
        "timeout_s": 2,
    },
    "shutdown": {
        "enable": True,
        "command": "sudo /sbin/shutdown -h now",
        "low_percent": 10,
        "confirm_seconds": 30,
        "clear_percent": 25,
        # PiPower 5 raises its own shutdown request from a voltage-derived
        # percentage, which dips under load transients (a backlight step at
        # 20-30 % is enough).  The request must persist this long, on
        # battery power, before it is honoured.
        "request_confirm_seconds": 10,
        "low_request_codes": [1],
        # The percentage path may only shut down when the pack voltage
        # agrees.  A coulomb counter that has not yet seen a full charge
        # (fresh install, or a restart mid-cycle) can read far too low, and
        # must never be able to power the machine off on its own.
        "low_volts": 7.00,
    },
    "notifications": {
        "enable": True,
        "warn_percent": 20,
    },
    "power_saver": {
        "cpu_governor": False,
        "governor_ac": "ondemand",
        "governor_battery": "powersave",
        "max_freq_ac": 0,
        "max_freq_battery": 0,
        "disable_bluetooth": False,
        "disable_wifi": False,
        "reduce_refresh_rate": False,
    },
    "pipower5": {
        "battery_capacity_wh": 59.2,
        "use_learned_capacity": True,
        # State of charge: coulomb counting of the reported battery current,
        # anchored at 0 % (PiPower 5 LOW_VOLTAGE request / empty_volts OCV)
        # and 100 % (charge complete at full_volts), with the learned
        # capacity kept in ~/.local/state/battery-monitor/soc.json.  The
        # PiPower 5's own figure is a straight line from 6.0 V to 8.4 V.
        "soc_from_voltage": True,
        "internal_resistance_ohm": 0.23,
        "empty_volts": 6.80,
        "full_volts": 8.40,
        "soc_smoothing_samples": 20,
        # After a gap longer than this (the machine was off, and the UPS may
        # have charged the pack meanwhile) the counter restarts from the
        # pack voltage instead of the saved count.
        "soc_resume_gap_seconds": 600,
    },
    "pack_alerts": {
        "min_volts": None,
        "max_volts": None,
        "max_charge_amps": None,
        "max_discharge_amps": None,
        "confirm_seconds": 10,
    },
    "trace": {
        # Power flight recorder: one CSV line per interval with the UPS
        # readings. Only stable AC operation qualifies for lighter diagnostics.
        "adaptive": True,
        "sync_seconds_ac": 5,
        "enable": True,
        "interval_s": 1,
        "path": "~/.local/state/battery-monitor/trace.csv",
        "max_mb": 8,
        "keep": 3,
    },
    "mqtt": {
        "enable": False,
        "host": "127.0.0.1",
        "port": 1883,
        "topic": "raspberrypi/ups/status",
        "client_id": "rp5-ups",
    },
}


# ═══════════════════════════════════════════════════════════════
# Config Management
# ═══════════════════════════════════════════════════════════════

def load_config():
    cfg = _deep_copy(DEFAULT_CONFIG)
    if not os.path.exists(CONFIG_PATH):
        return cfg
    try:
        with open(CONFIG_PATH, "r") as f:
            if yaml:
                user = yaml.safe_load(f) or {}
            else:
                user = {}
                for line in f:
                    line = line.strip()
                    if ":" in line and not line.startswith("#"):
                        k, v = line.split(":", 1)
                        user[k.strip()] = v.strip()
        _deep_merge(cfg, user)
    except Exception as e:
        print(f"Config load error: {e}", file=sys.stderr)
    return cfg


def save_config(cfg):
    if not yaml:
        return False
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(CONFIG_PATH),
                                         delete=False) as stream:
            name = stream.name
            try:
                yaml.safe_dump(cfg, stream, sort_keys=False)
                stream.flush()
                os.fsync(stream.fileno())
                os.replace(name, CONFIG_PATH)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
        return True
    except Exception as e:
        print(f"Config save error: {e}", file=sys.stderr)
        return False


def _deep_copy(d):
    return json.loads(json.dumps(d))


def _deep_merge(base, override):
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v


# ═══════════════════════════════════════════════════════════════
# CPU Frequency Helpers
# ═══════════════════════════════════════════════════════════════

def get_available_frequencies():
    try:
        with open(AVAIL_FREQ_PATH, "r") as f:
            return sorted(int(x) for x in f.read().split())
    except Exception:
        return []


def get_current_max_freq():
    try:
        with open(MAX_FREQ_PATH, "r") as f:
            return int(f.read().strip())
    except Exception:
        return 0


def get_current_freq():
    try:
        with open(CUR_FREQ_PATH, "r") as f:
            return int(f.read().strip())
    except Exception:
        return 0


def freq_khz_to_mhz(khz):
    return khz // 1000


def freq_mhz_to_khz(mhz):
    return mhz * 1000


# ═══════════════════════════════════════════════════════════════
# Display Refresh Rate (wlr-randr)
# ═══════════════════════════════════════════════════════════════

def detect_hdmi_output():
    """Detect the HDMI output name from wlr-randr. Returns name or None."""
    try:
        out = subprocess.check_output(
            ["wlr-randr"], text=True, timeout=3,
            stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("HDMI-"):
                return line.split()[0]
    except Exception:
        pass
    return None


def get_display_description():
    """Get the full display description string from wlr-randr.
    Returns e.g. 'XXX HDMI' or 'TYT HDMI HDMI', or None."""
    try:
        out = subprocess.check_output(
            ["wlr-randr"], text=True, timeout=3,
            stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("HDMI-"):
                # Format: HDMI-A-1 "Description (HDMI-A-1)"
                m = re.match(r'HDMI-\S+\s+"([^"]+)"', line)
                if m:
                    return m.group(1)
    except Exception:
        pass
    return None


def get_current_refresh_rate():
    """Read current refresh rate in Hz from wlr-randr. Returns int or 0."""
    try:
        out = subprocess.check_output(
            ["wlr-randr"], text=True, timeout=3,
            stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            if "current" in line and "Hz" in line:
                m = re.search(r"([\d.]+)\s*Hz", line)
                if m:
                    return int(float(m.group(1)))
    except Exception:
        pass
    return 0


def set_refresh_rate(hz):
    """Set HDMI refresh rate via wlr-randr custom mode.
    Returns True on success. Does NOT verify display health —
    caller should use confirm_or_revert_refresh() for user-initiated changes."""
    current_hz = get_current_refresh_rate()
    if current_hz == hz:
        return True
    if current_hz == 0:
        return False
    output = detect_hdmi_output()
    if not output:
        return False
    try:
        out = subprocess.check_output(
            ["wlr-randr"], text=True, timeout=3,
            stderr=subprocess.DEVNULL,
        )
        res = None
        for line in out.splitlines():
            if "current" in line and "px" in line:
                m = re.match(r"\s*(\d+x\d+)\s+px", line)
                if m:
                    res = m.group(1)
                    break
        if not res:
            return False
        subprocess.run(
            ["wlr-randr", "--output", output,
             "--custom-mode", f"{res}@{hz}Hz"],
            check=True, timeout=5,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
        return False


# ═══════════════════════════════════════════════════════════════
# UPS Backend Abstraction
# ═══════════════════════════════════════════════════════════════

def detect_ups_type():
    """Detect which UPS hardware is present. Returns 'pipower5', 'v3p', or None."""
    # Try I2C first (PiPower 5) — use individual reads like SPC library
    if smbus2:
        try:
            with smbus2.SMBus(PIPOWER5_BUS) as bus:
                out_mv = bus.read_word_data(PIPOWER5_ADDR, 4)
                pct = bus.read_byte_data(PIPOWER5_ADDR, 12)
            # Sanity: output voltage 3000-6000 mV and percent 0-100
            if 3000 <= out_mv <= 6000 and 0 <= pct <= 100:
                return "pipower5"
        except Exception:
            pass
    # Try UART (V3P)
    if serial:
        try:
            ports = ["/dev/ttyAMA0", "/dev/serial0"]
            for port in ports:
                if os.path.exists(port):
                    ser = serial.Serial(port, 9600, timeout=2)
                    data = ser.read(200)
                    ser.close()
                    if b"SmartUPS" in data:
                        return "v3p"
        except Exception:
            pass
    return None


class UPSBackend:
    """Abstract base for UPS communication backends."""

    def open(self):
        """Open the connection. Returns True on success."""
        raise NotImplementedError

    def close(self):
        """Close the connection."""
        pass

    def is_connected(self):
        """Returns True if backend is connected."""
        return False

    def read_status(self):
        """Read UPS status. Returns standardized dict or None."""
        raise NotImplementedError

    def get_type_name(self):
        """Human-readable UPS type."""
        return "Unknown"

    def get_connection_info(self):
        """Human-readable connection info."""
        return "—"

    def get_hardware_info(self):
        """Hardware-specific details dict."""
        return {}


class V3PBackend(UPSBackend):
    """UART-based MakerFocus V3/V3P communication."""

    def __init__(self, port, baud, timeout):
        self.port = port
        self.baud = baud
        self.timeout = timeout
        self._ser = None
        self._lock = threading.Lock()

    def open(self):
        if serial is None:
            print("pyserial not installed", file=sys.stderr)
            return False
        try:
            self._ser = serial.Serial(
                self.port, self.baud, timeout=self.timeout
            )
            return True
        except Exception as e:
            print(f"Cannot open {self.port}: {e}", file=sys.stderr)
            return False

    def close(self):
        if self._ser:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None

    def is_connected(self):
        return self._ser is not None and self._ser.is_open

    def read_status(self):
        if not self._ser:
            return None
        with self._lock:
            try:
                raw = self._ser.readline().decode(errors="ignore").strip()
            except Exception:
                return None
        if not raw:
            return None
        m = LINE_PAT.search(raw)
        if not m:
            return None
        ups_ver, vin_str, bat_str, vout_str = m.groups()
        vin = vin_str.upper()
        if vin not in VIN_AC | VIN_BAT or not 0 <= int(bat_str) <= 100:
            return None
        return {
            "ups_type": "v3p",
            "ups_version": ups_ver.strip(),
            "vin_state": vin,
            "ac_power": vin in VIN_AC,
            "bat_percent": int(bat_str),
            "vout_volts": int(vout_str) / 1000.0,
            "raw": raw,
            # PiPower5-only fields (None for V3P)
            "input_voltage_mv": None,
            "input_current_ma": None,
            "output_current_ma": None,
            "battery_voltage_mv": None,
            "battery_current_ma": None,
            "input_power_w": None,
            "output_power_w": None,
            "battery_power_w": None,
            "is_charging": None,
            "estimated_runtime_min": None,
            "timestamp": int(time.time()),
        }

    def get_type_name(self):
        return "MakerFocus V3P"

    def get_connection_info(self):
        if self.is_connected():
            return f"{self.port} connected"
        return f"{self.port} not responding"

    def get_hardware_info(self):
        return {
            "port": self.port,
            "baud": self.baud,
        }


class SocEstimator:
    """Integrate measured current and anchor at sustained full/low voltage.

    Only qualified empty-to-full charge windows update capacity. Full-to-low
    discharge observations are kept separately for validation.
    """

    _CELL_CURVE = [
        (4.20, 100), (4.11, 90), (4.02, 80), (3.95, 70), (3.87, 60),
        (3.84, 50), (3.80, 40), (3.77, 30), (3.73, 20), (3.68, 10),
        (3.58, 5), (3.40, 0),
    ]

    def __init__(self, r_ohm=0.23, empty_v=6.80, full_v=8.40, smoothing=20,
                 capacity_ah=8.0, state_path=None, clock=time.monotonic,
                 resume_gap_s=600, wall_clock=time.time, use_learned=True):
        self.r_ohm = float(r_ohm)
        self.empty_v = float(empty_v)
        self.full_v = float(full_v)
        self.smoothing = max(1, int(smoothing))
        self.resume_gap_s = float(resume_gap_s)
        self.state_path = state_path
        self._clock = clock
        self._wall_clock = wall_clock
        self.configured_ah = float(capacity_ah)
        self.use_learned = use_learned
        self.learned_ah = None
        self.legacy_ah = None
        self.q_ah = None
        self.calibrated = False
        self._saved_t = None
        self._last_observed_wall = None
        self._ema = None
        self._last_t = None
        self._last_save = None
        self._anchor = None
        self._candidate = None
        self._candidate_since = None
        self._charge_ah = None
        self._discharge = None
        self.measurements = 0
        self.last_measurement_at = None
        self.last_discharge = None
        lo, hi = 3.40 * 2, 4.20 * 2
        self._curve = sorted(
            (self.empty_v + (v * 2 - lo) / (hi - lo) * (self.full_v - self.empty_v), pct)
            for v, pct in self._CELL_CURVE
        )
        self._load_state()

    @property
    def capacity_source(self):
        if self.use_learned and self.learned_ah is not None:
            return "learned"
        if self.use_learned and self.legacy_ah is not None:
            return "legacy"
        return "configured"

    @property
    def capacity_ah(self):
        return {"learned": self.learned_ah, "legacy": self.legacy_ah,
                "configured": self.configured_ah}[self.capacity_source]

    def configure_capacity(self, capacity_ah, use_learned):
        old = self.capacity_ah
        self.configured_ah = capacity_ah
        self.use_learned = use_learned
        if self.q_ah is not None:
            self.q_ah *= self.capacity_ah / old

    def _load_state(self):
        state = {}
        if self.state_path:
            try:
                with open(self.state_path) as stream:
                    candidate = json.load(stream)
                if isinstance(candidate, dict):
                    state = candidate
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as error:
                _journal(f"Cannot read battery state: {error}")
        self.throughput = Throughput(state)
        self.learned_ah = plausible_number(state.get("learned_capacity_ah"), minimum=0.05, maximum=100)
        self.legacy_ah = plausible_number(state.get("legacy_capacity_ah"), minimum=0.05, maximum=100)
        saved_capacity = plausible_number(state.get("capacity_ah"), minimum=0.05, maximum=100)
        if "schema" not in state and saved_capacity and abs(saved_capacity - self.configured_ah) > 0.001:
            self.legacy_ah = saved_capacity
        self.q_ah = plausible_number(state.get("q_ah"), maximum=100)
        if self.q_ah is not None and saved_capacity:
            self.q_ah *= self.capacity_ah / saved_capacity
        self.calibrated = state.get("calibrated") is True
        if state.get("schema") == 2:
            # Recalculate charge from the first valid sample after the curve fix.
            self.q_ah = None
            self.calibrated = False
        self._saved_t = plausible_number(state.get("time"))
        self.measurements = int(plausible_number(state.get("accepted_measurements"), 0))
        stamp = state.get("last_measurement_at")
        self.last_measurement_at = stamp if isinstance(stamp, str) else None
        observed = state.get("last_full_to_low")
        self.last_discharge = observed if isinstance(observed, dict) else None
        if self._saved_t is not None:
            self.throughput.gap()

    def status(self):
        return dict(self.throughput.snapshot(),
                    capacity_source=self.capacity_source,
                    configured_capacity_wh=self.configured_ah * NOMINAL_VOLTS,
                    effective_capacity_wh=self.capacity_ah * NOMINAL_VOLTS,
                    learned_capacity_ah=self.learned_ah,
                    accepted_measurements=self.measurements,
                    last_measurement_at=self.last_measurement_at,
                    last_measurement_method="empty-to-full charge" if self.measurements else None,
                    last_full_to_low=self.last_discharge)

    def _save_state(self, force=False):
        if not self.state_path:
            return
        now = self._clock()
        if not force and self._last_save is not None and now - self._last_save < 60:
            return
        self._last_save = now
        state = dict(self.status(), schema=3, q_ah=self.q_ah, capacity_ah=self.capacity_ah,
                     legacy_capacity_ah=self.legacy_ah, since_empty_ah=self._charge_ah,
                     calibrated=self.calibrated,
                     time=self._last_observed_wall if self._last_observed_wall is not None else self._saved_t)
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            atomic_json(self.state_path, state, durable=True)
            return True
        except (OSError, ValueError) as error:
            _journal(f"Cannot save battery state: {error}")

    def gap(self):
        self.throughput.gap()
        self._last_t = None
        self._anchor = self._candidate = self._candidate_since = None
        self._charge_ah = self._discharge = None

    def reset_learning(self):
        self.learned_ah = self.legacy_ah = self.q_ah = None
        self.last_measurement_at = self.last_discharge = self._ema = None
        self.calibrated = False
        self.measurements = 0
        self.gap()
        self._saved_t = self._last_observed_wall = None
        self.throughput = Throughput({})
        return self._save_state(force=True)

    def record_operating_low(self):
        if self._discharge and self._discharge["ah"] > 0:
            self.last_discharge = dict(self._discharge, observed_at=utc_now())
            self._discharge = None
            self._save_state(force=True)

    def reserve_percent(self, low_percent, low_volts):
        terminal_floor = self.ocv_percent(low_volts)
        return max(low_percent, terminal_floor)

    # ---- voltage model ----
    def ocv(self, bat_mv, bat_ma):
        return bat_mv / 1000.0 - (bat_ma / 1000.0) * self.r_ohm

    def ocv_percent(self, ocv_v):
        pts = self._curve
        if ocv_v <= pts[0][0]:
            return 0.0
        if ocv_v >= pts[-1][0]:
            return 100.0
        for (v0, p0), (v1, p1) in zip(pts, pts[1:]):
            if v0 <= ocv_v <= v1:
                return p0 + (p1 - p0) * (ocv_v - v0) / (v1 - v0)
        return 0.0

    def update(self, bat_mv, bat_ma, on_ac, charging):
        """Update using complete, validated telemetry."""
        now = self._clock()
        ocv_v = self.ocv(bat_mv, bat_ma)
        soc_ocv = self.ocv_percent(ocv_v)
        i_a = bat_ma / 1000.0
        if self._last_t is not None and not 0 < now - self._last_t <= MAX_SAMPLE_GAP:
            self.gap()
        if self._last_t is None:
            prior = self._last_observed_wall if self._last_observed_wall is not None else self._saved_t
            age = self._wall_clock() - prior if prior is not None else None
            if self.q_ah is None or (age is not None and not 0 <= age <= self.resume_gap_s):
                self.q_ah = soc_ocv / 100 * self.capacity_ah
                self.calibrated = False
                self._ema = None
            self._saved_t = None
        self._last_observed_wall = self._wall_clock()
        previous = self.throughput.last
        delta = self.throughput.sample(now, i_a, bat_mv / 1000.0, on_ac)
        if delta is None and previous is not None and previous[3] == on_ac:
            self._charge_ah = self._discharge = None
        if delta:
            direction, ah, wh = delta
            if direction == "charged":
                self.q_ah += 0.98 * ah
                if self._charge_ah is not None:
                    self._charge_ah += 0.98 * ah
            else:
                self.q_ah -= ah
                if self._charge_ah is not None and ah > 0:
                    self._charge_ah = None
                if self._discharge is not None:
                    self._discharge["ah"] += ah
                    self._discharge["wh"] += wh
        if on_ac and (charging or i_a < -0.05 or (self._discharge and self._discharge["ah"] > 0)):
            self._discharge = None
        self._last_t = now

        anchor = None
        if on_ac and not charging and abs(i_a) <= 0.3 and ocv_v >= self.full_v - 0.15:
            anchor = "full"
        elif not on_ac and ocv_v <= self.empty_v:
            anchor = "empty"
        if anchor != self._candidate:
            self._candidate, self._candidate_since = anchor, now
        if anchor != self._anchor:
            self._anchor = None
        transitioned = bool(anchor and now - self._candidate_since >= 20 and self._anchor != anchor)
        if transitioned:
            self._anchor = anchor
            self.calibrated = True
            if anchor == "full":
                measured = self._charge_ah
                if measured and 0.5 * self.configured_ah <= measured <= 1.5 * self.configured_ah:
                    previous = self.learned_ah or self.legacy_ah or self.configured_ah
                    self.learned_ah = 0.7 * previous + 0.3 * measured
                    self.legacy_ah = None
                    self.measurements += 1
                    self.last_measurement_at = utc_now()
                self._charge_ah = None
                self._discharge = {"ah": 0.0, "wh": 0.0}
            else:
                self._charge_ah = 0.0
        if self._anchor == "full":
            self.q_ah, self._ema = self.capacity_ah, 100.0
        elif self._anchor == "empty":
            self.q_ah, self._ema = 0.0, 0.0
            self._charge_ah = 0.0
        else:
            soc_cc = self.q_ah / self.capacity_ah * 100
            if abs(i_a) < 0.3 and abs(soc_cc - soc_ocv) > 10:
                self.q_ah += (soc_ocv - soc_cc) / 100 * self.capacity_ah * 0.02
            if ocv_v < self.empty_v + 0.35:
                self.q_ah = min(self.q_ah, (soc_ocv + 5) / 100 * self.capacity_ah)
        self.q_ah = min(max(self.q_ah, 0.0), self.capacity_ah)
        pct = self.q_ah / self.capacity_ah * 100
        if self._ema is None:
            self._ema = pct
        else:
            self._ema += 2.0 / (self.smoothing + 1) * (pct - self._ema)
        self._save_state(force=transitioned)
        return round(self._ema), round(ocv_v * 1000)


class PiPower5Backend(UPSBackend):
    """I2C-based SunFounder PiPower 5 communication."""

    # PiPower 5 I²C register offsets
    _OFF_INPUT_VOLTAGE = 0       # word (2 bytes)
    _OFF_INPUT_CURRENT = 2       # word
    _OFF_OUTPUT_VOLTAGE = 4      # word
    _OFF_OUTPUT_CURRENT = 6      # word
    _OFF_BATTERY_VOLTAGE = 8     # word
    _OFF_BATTERY_CURRENT = 10    # word (signed)
    _OFF_BATTERY_PERCENTAGE = 12 # byte
    _OFF_BATTERY_CAPACITY = 13   # word
    _OFF_POWER_SOURCE = 15       # byte
    _OFF_IS_PLUGGED_IN = 16      # byte
    _OFF_IS_CHARGING = 18        # byte
    _OFF_SHUTDOWN_REQUEST = 20   # byte

    def __init__(self, battery_capacity_wh=59.2):
        self._bus = None
        self._lock = threading.Lock()
        self._battery_capacity_wh = battery_capacity_wh
        self._soc = None                      # set by create_backend
        self._load = BatteryLoad()
        self._low_percent = 10
        self._low_volts = 7.0

    def configure(self, cfg):
        pp, sd = cfg["pipower5"], cfg["shutdown"]
        self._battery_capacity_wh = float(pp["battery_capacity_wh"])
        self._low_percent = int(sd["low_percent"]) if sd["enable"] else 0
        self._low_volts = float(sd["low_volts"])
        if self._soc:
            self._soc.configure_capacity(self._battery_capacity_wh / NOMINAL_VOLTS,
                                         bool(pp["use_learned_capacity"]))

    def gap(self):
        self._load.reset()
        if self._soc:
            self._soc.gap()

    def open(self):
        if smbus2 is None:
            print("smbus2 not installed", file=sys.stderr)
            return False
        try:
            self._bus = smbus2.SMBus(PIPOWER5_BUS)
            # Verify device responds
            self._bus.read_byte(PIPOWER5_ADDR)
            return True
        except Exception as e:
            print(f"Cannot open I2C: {e}", file=sys.stderr)
            self.close()
            return False

    def close(self):
        if self._bus:
            try:
                self._bus.close()
            except Exception:
                pass
            self._bus = None

    def is_connected(self):
        if not self._bus:
            return False
        try:
            self._bus.read_byte(PIPOWER5_ADDR)
            return True
        except Exception:
            return False

    def _read_word(self, reg):
        """Read one 16-bit little-endian register."""
        with self._lock:
            try:
                return self._bus.read_word_data(PIPOWER5_ADDR, reg)
            except OSError:
                return None

    def _read_word_signed(self, reg):
        value = self._read_word(reg)
        return value - 65536 if value is not None and value >= 32768 else value

    def _read_byte(self, reg):
        with self._lock:
            try:
                return self._bus.read_byte_data(PIPOWER5_ADDR, reg)
            except OSError:
                return None

    def read_status(self):
        if self._bus is None:
            return None
        started = time.monotonic()
        input_v = self._read_word(self._OFF_INPUT_VOLTAGE)
        input_a = self._read_word(self._OFF_INPUT_CURRENT)
        output_v = self._read_word(self._OFF_OUTPUT_VOLTAGE)
        output_a = self._read_word(self._OFF_OUTPUT_CURRENT)
        bat_v = self._read_word(self._OFF_BATTERY_VOLTAGE)
        bat_a = self._read_word_signed(self._OFF_BATTERY_CURRENT)
        ups_pct = self._read_byte(self._OFF_BATTERY_PERCENTAGE)
        source = self._read_byte(self._OFF_POWER_SOURCE)
        plugged = self._read_byte(self._OFF_IS_PLUGGED_IN)
        charge_flag = self._read_byte(self._OFF_IS_CHARGING)
        request = self._read_byte(self._OFF_SHUTDOWN_REQUEST)
        if source != self._read_byte(self._OFF_POWER_SOURCE):
            source = None
        now = time.monotonic()
        if now - started > MAX_SAMPLE_GAP:
            self.gap()
            return None

        if source == 1:
            on_ac = False
        elif source == 0 and plugged == 1:
            on_ac = True
        else:
            on_ac = None
        charging = bool(charge_flag) if charge_flag in (0, 1) else None
        if bat_v == 0:
            bat_v = None
        if ups_pct is not None and ups_pct > 100:
            ups_pct = None
        usable = None not in (bat_v, bat_a, on_ac, charging)
        bat_pct = ups_pct if self._soc is None else None
        ocv_mv = None
        if usable:
            if self._soc:
                bat_pct, ocv_mv = self._soc.update(bat_v, bat_a, on_ac, charging)
            else:
                ocv_mv = bat_v
        else:
            self.gap()

        def watts(mv, ma):
            return round(mv * ma / 1_000_000, 3) if mv is not None and ma is not None else None

        signed_w = watts(bat_v, bat_a)
        load = self._load.update(now, on_ac, signed_w if usable else None)
        if self._soc:
            capacity = self._soc.capacity_ah
            reserve = self._soc.reserve_percent(self._low_percent, self._low_volts)
        else:
            capacity = self._battery_capacity_wh / NOMINAL_VOLTS
            reserve = self._low_percent
        remaining = runtime_minutes(bat_pct, capacity, reserve, load)
        if all(value is None for value in (bat_v, bat_a, source, request, output_v)):
            return None
        data = {
            "ups_type": "pipower5",
            "ups_version": "PiPower 5",
            "vin_state": {True: "GOOD", False: "NG"}.get(on_ac),
            "ac_power": on_ac,
            "bat_percent": bat_pct,
            "vout_volts": output_v / 1000.0 if output_v is not None else None,
            "input_voltage_mv": input_v,
            "input_current_ma": input_a,
            "output_current_ma": output_a,
            "battery_voltage_mv": bat_v,
            "battery_current_ma": bat_a,
            "input_power_w": watts(input_v, input_a),
            "output_power_w": watts(output_v, output_a),
            "battery_power_w": abs(signed_w) if signed_w is not None else None,
            "battery_signed_power_w": signed_w,
            "is_charging": charging,
            "estimated_runtime_min": remaining,
            "runtime_average_discharge_w": load,
            "runtime_reserve_percent": reserve,
            "shutdown_request": request,
            "ups_percent": ups_pct,
            "ocv_mv": ocv_mv,
            "soc_calibrated": self._soc.calibrated if self._soc else None,
            "telemetry_valid": usable and bat_pct is not None,
            "sample_monotonic": now,
            "timestamp": int(time.time()),
            "configured_capacity_wh": self._battery_capacity_wh,
            "effective_capacity_wh": self._battery_capacity_wh,
            "capacity_source": "configured",
        }
        if self._soc:
            data.update(self._soc.status())
        return data

    def get_type_name(self):
        return "SunFounder PiPower 5"

    def get_connection_info(self):
        if self.is_connected():
            return f"I2C 0x{PIPOWER5_ADDR:02X} connected"
        return f"I2C 0x{PIPOWER5_ADDR:02X} not responding"

    def get_hardware_info(self):
        """Read hardware info from extended registers."""
        info = {}
        if not self._bus:
            return info
        try:
            with self._lock:
                # Firmware version (regs 128, 129, 130)
                fw_maj = self._bus.read_byte_data(PIPOWER5_ADDR, 128)
                fw_min = self._bus.read_byte_data(PIPOWER5_ADDR, 129)
                fw_pat = self._bus.read_byte_data(PIPOWER5_ADDR, 130)
                info["firmware"] = f"{fw_maj}.{fw_min}.{fw_pat}"
                # Shutdown percentage (reg 143)
                info["shutdown_pct"] = self._bus.read_byte_data(
                    PIPOWER5_ADDR, 143
                )
                # Max charge current (reg 155, N*100mA)
                raw = self._bus.read_byte_data(PIPOWER5_ADDR, 155)
                info["max_charge_ma"] = raw * 100
                # Default on (reg 139)
                info["default_on"] = bool(
                    self._bus.read_byte_data(PIPOWER5_ADDR, 139)
                )
        except Exception as e:
            print(f"PiPower5 hw info read failed: {e}",
                  file=sys.stderr)
        return info


def create_backend(cfg):
    """Auto-detect UPS hardware and create appropriate backend."""
    ups_type = os.environ.get("BATTERY_MONITOR_BACKEND") or detect_ups_type()
    if ups_type == "pipower5":
        pp = cfg.get("pipower5", {})
        be = PiPower5Backend(
            battery_capacity_wh=float(pp.get("battery_capacity_wh", 59.2))
        )
        if pp.get("soc_from_voltage", True):
            cap_wh = float(pp.get("battery_capacity_wh", 59.2))
            be._soc = SocEstimator(
                r_ohm=pp.get("internal_resistance_ohm", 0.23),
                empty_v=pp.get("empty_volts", 6.80),
                full_v=pp.get("full_volts", 8.40),
                smoothing=pp.get("soc_smoothing_samples", 20),
                capacity_ah=cap_wh / 7.4,
                resume_gap_s=pp.get("soc_resume_gap_seconds", 600),
                state_path=STATE_PATH,
            )
        be.configure(cfg)
        return be
    elif ups_type == "v3p":
        sc = cfg.get("serial", {})
        return V3PBackend(
            sc.get("port", "/dev/ttyAMA0"),
            int(sc.get("baud", 9600)),
            int(sc.get("timeout_s", 2)),
        )
    else:
        # Default to V3P backend (will fail gracefully if no hardware)
        sc = cfg.get("serial", {})
        return V3PBackend(
            sc.get("port", "/dev/ttyAMA0"),
            int(sc.get("baud", 9600)),
            int(sc.get("timeout_s", 2)),
        )


# ═══════════════════════════════════════════════════════════════
# Power Saver
# ═══════════════════════════════════════════════════════════════

class PowerSaver:
    """Switches CPU governor, frequency cap, Wi-Fi/BT, and refresh rate."""

    def __init__(self, cfg):
        self._prev_ac = None
        self.update_config(cfg)

    def update_config(self, cfg):
        ps = cfg.get("power_saver", {})
        self.cpu_gov = ps.get("cpu_governor", False)
        self.gov_ac = ps.get("governor_ac", "ondemand")
        self.gov_bat = ps.get("governor_battery", "powersave")
        self.bt_toggle = ps.get("disable_bluetooth", False)
        self.wifi_toggle = ps.get("disable_wifi", False)
        self.refresh_toggle = ps.get("reduce_refresh_rate", False)
        self.max_freq_ac = int(ps.get("max_freq_ac", 0))
        self.max_freq_bat = int(ps.get("max_freq_battery", 0))

    def has_any_action(self):
        return (self.cpu_gov or self.bt_toggle or self.wifi_toggle
                or self.refresh_toggle)

    def tick(self, data):
        if data is None:
            return
        if not self.has_any_action():
            return
        ac = data["ac_power"]
        if ac is None or ac == self._prev_ac:
            return
        self._prev_ac = ac
        if ac:
            self._apply_ac()
        else:
            self._apply_battery()

    def _apply_ac(self):
        if self.cpu_gov:
            self._set_governor(self.gov_ac)
        if self.max_freq_ac > 0:
            self._set_max_freq(self.max_freq_ac)
        elif self.cpu_gov:
            freqs = get_available_frequencies()
            if freqs:
                self._set_max_freq(freqs[-1])
        if self.bt_toggle:
            self._rfkill("bluetooth", block=False)
        if self.wifi_toggle:
            self._rfkill("wifi", block=False)

    def _apply_battery(self):
        if self.cpu_gov:
            self._set_governor(self.gov_bat)
        if self.max_freq_bat > 0:
            self._set_max_freq(self.max_freq_bat)
        if self.bt_toggle:
            self._rfkill("bluetooth", block=True)
        if self.wifi_toggle:
            self._rfkill("wifi", block=True)

    def apply_refresh_rate(self):
        if self.refresh_toggle:
            return set_refresh_rate(30)
        else:
            return set_refresh_rate(60)

    def _set_governor(self, gov):
        for policy in glob.glob(
            "/sys/devices/system/cpu/cpufreq/policy*/scaling_governor"
        ):
            try:
                try:
                    with open(policy, "w") as f:
                        f.write(gov)
                except PermissionError:
                    subprocess.run(
                        ["sudo", "-n", "tee", policy], input=gov + "\n",
                        text=True, check=True, timeout=5, stdout=subprocess.DEVNULL,
                    )
            except Exception as e:
                print(f"Governor set failed: {e}", file=sys.stderr)

    def _set_max_freq(self, freq_khz):
        for policy in glob.glob(
            "/sys/devices/system/cpu/cpufreq/policy*/scaling_max_freq"
        ):
            try:
                try:
                    with open(policy, "w") as f:
                        f.write(str(freq_khz))
                except PermissionError:
                    subprocess.run(
                        ["sudo", "-n", "tee", policy], input=f"{freq_khz}\n",
                        text=True, check=True, timeout=5, stdout=subprocess.DEVNULL,
                    )
            except Exception as e:
                print(f"Max freq set failed: {e}", file=sys.stderr)

    def _rfkill(self, device, block):
        action = "block" if block else "unblock"
        try:
            subprocess.run(
                ["rfkill", action, device],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=5,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

    def get_current_governor(self):
        try:
            with open(GOVERNOR_PATH, "r") as f:
                return f.read().strip()
        except Exception:
            return "unknown"


# ═══════════════════════════════════════════════════════════════
# Shutdown Guard
# ═══════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════
# Power Trace (flight recorder)
# ═══════════════════════════════════════════════════════════════

TRACE_COLUMNS = [
    "time", "event", "ac", "pct", "bat_mv", "bat_ma", "out_mv", "out_ma",
    "in_mv", "in_ma", "charging", "shutdown_req", "pmic_5v", "throttled",
    "ups_pct", "ocv_mv", "temp_c",
]
TRACE_HEADER = ",".join(TRACE_COLUMNS)

REQUEST_NAMES = {0: "NONE", 1: "LOW_BATTERY", 2: "BUTTON", 3: "LOW_VOLTAGE"}


def _soc_temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return f"{int(f.read().strip()) / 1000:.1f}"
    except Exception:
        return ""


class PowerTrace:
    """Record UPS readings with adaptive PMIC probes and bounded AC batching."""

    def __init__(self, cfg):
        self._last_write = float("-inf")
        self._dirty = False
        self._last_data = None
        self._pmic_ok = True
        self._pmic_retry_at = 0.0
        self._fh = None
        self.update_config(cfg)

    def update_config(self, cfg):
        tr = cfg.get("trace", {})
        self.adaptive = tr.get("adaptive", True) is True
        self.sync_ac = plausible_number(tr.get("sync_seconds_ac", 5), 0, 0, 10)
        self.low_pct = cfg["shutdown"]["low_percent"]
        self.low_mv = cfg["shutdown"]["low_volts"] * 1000
        self._stable_since = None
        self._next_probe = self._next_sync = 0
        self._mode = None
        self.enabled = bool(tr.get("enable", True))
        self.interval = max(0.2, float(tr.get("interval_s", 1)))
        self.path = os.path.expanduser(
            tr.get("path", "~/.local/state/battery-monitor/trace.csv"))
        self.max_bytes = int(float(tr.get("max_mb", 8)) * 1024 * 1024)
        self.keep = max(0, int(tr.get("keep", 3)))
        self._close()

    def _close(self):
        if self._fh:
            try:
                if self._dirty:
                    os.fsync(self._fh.fileno())
            except OSError as error:
                _journal(f"Trace sync failed: {error}")
            finally:
                self._dirty = False
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None

    def _open(self):
        if self._fh:
            return True
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            # A file written by an older version (different header) is rotated out.
            if os.path.exists(self.path) and os.path.getsize(self.path) > 0:
                with open(self.path) as f:
                    if f.readline().strip() != TRACE_HEADER:
                        self._rotate_now()
            new = not os.path.exists(self.path) or os.path.getsize(self.path) == 0
            self._fh = open(self.path, "a", buffering=1)
            if new:
                self._fh.write(TRACE_HEADER + "\n")
                self._fh.flush()
            return True
        except Exception as e:
            print(f"trace: cannot open {self.path}: {e}", file=sys.stderr)
            self.enabled = False
            return False

    def _rotate_if_needed(self):
        try:
            if os.path.getsize(self.path) < self.max_bytes:
                return
        except OSError:
            return
        self._rotate_now()

    def _rotate_now(self):
        self._close()
        try:
            for i in range(self.keep, 0, -1):
                src = f"{self.path}.{i - 1}" if i > 1 else self.path
                dst = f"{self.path}.{i}"
                if os.path.exists(src):
                    os.replace(src, dst)
            if self.keep == 0:
                os.remove(self.path)
        except Exception:
            pass

    def _pmic(self):
        """EXT5V_V (the 5 V feeding the Pi 5, as its PMIC sees it) and the
        throttled flags.  Returns (volts or "", throttled hex or "")."""
        now = time.time()
        if not self._pmic_ok and now < self._pmic_retry_at:
            return "", ""
        volts, thr = "", ""
        try:
            out = subprocess.run(["vcgencmd", "pmic_read_adc", "EXT5V_V"],
                                 capture_output=True, text=True, timeout=2).stdout
            for line in out.splitlines():
                if "EXT5V_V" in line:
                    volts = line.split("=")[-1].strip().rstrip("V")
                    break
            out = subprocess.run(["vcgencmd", "get_throttled"],
                                 capture_output=True, text=True, timeout=2).stdout
            if "=" in out:
                thr = out.strip().split("=")[-1]
            self._pmic_ok = True
        except Exception:
            self._pmic_ok = False
            self._pmic_retry_at = now + 60
        return volts, thr

    @staticmethod
    def _fmt(v):
        if v is None:
            return ""
        if isinstance(v, bool):
            return "1" if v else "0"
        return str(v)

    def _stable(self, data):
        return (self.adaptive and data.get("telemetry_valid") is True
                and data.get("ac_power") is True and data.get("is_charging") is False
                and data.get("shutdown_request") == 0 and not data.get("pack_alerts")
                and (data.get("bat_percent") or 0) > self.low_pct
                and (data.get("ocv_mv") or 0) > self.low_mv
                and 4.75 <= (data.get("vout_volts") or 0) <= 5.5)

    @staticmethod
    def _display_off():
        paths = glob.glob("/sys/class/drm/card*-HDMI-*/enabled")
        if not paths:
            return False
        try:
            for path in paths:
                with open(path) as f:
                    if f.read().strip() != "disabled":
                        return False
            return True
        except OSError:
            return False

    def _write(self, data, event, stable=False):
        if not self._open():
            return
        now = time.monotonic()
        volts = thr = ""
        if not stable or now >= self._next_probe:
            volts, thr = self._pmic()
            try:
                if not (4.75 <= float(volts) <= 5.5) or int(thr, 16) & 0xf:
                    stable = False
            except ValueError:
                stable = False
            self._next_probe = now + ((10 if self._display_off() else 5) if stable else 0)
        row = [
            time.strftime("%Y-%m-%dT%H:%M:%S") + f".{int((time.time() % 1) * 10)}",
            event or "",
            self._fmt(data.get("ac_power")),
            self._fmt(data.get("bat_percent")),
            self._fmt(data.get("battery_voltage_mv")),
            self._fmt(data.get("battery_current_ma")),
            self._fmt(int(round(data["vout_volts"] * 1000)) if data.get("vout_volts") is not None else None),
            self._fmt(data.get("output_current_ma")),
            self._fmt(data.get("input_voltage_mv")),
            self._fmt(data.get("input_current_ma")),
            self._fmt(data.get("is_charging")),
            self._fmt(data.get("shutdown_request")),
            volts, thr,
            self._fmt(data.get("ups_percent")),
            self._fmt(data.get("ocv_mv")),
            _soc_temp_c(),
        ]
        try:
            self._fh.write(",".join(row) + "\n")
            self._dirty = True
            if not stable or now >= self._next_sync:
                os.fsync(self._fh.fileno())
                self._dirty = False
                self._next_sync = now + self.sync_ac if stable else 0
        except Exception as e:
            print(f"trace: write failed: {e}", file=sys.stderr)
            self._close()
        self._rotate_if_needed()

    def record(self, data):
        """Called on every backend read; writes at most once per interval."""
        if not self.enabled or data is None:
            return
        self._last_data = data
        now = time.monotonic()
        safe = self._stable(data)
        mode = (data.get("ac_power"), data.get("is_charging"),
                data.get("shutdown_request"), safe)
        changed = mode != self._mode
        self._mode = mode
        if not safe or changed:
            self._stable_since = now
        stable = safe and now - self._stable_since >= 10
        # The service already supplies one sample per second. Worker scheduling
        # jitter must not skip alternate records at the default interval.
        if (changed or self.interval <= POLL_SECONDS or now - self._last_write >= self.interval
                or (self._dirty and now >= self._next_sync)):
            self._last_write = now
            self._write(data, None, stable)

    def mark(self, event):
        """Write a line immediately with an event marker (shutdown guard)."""
        if not self.enabled or self._last_data is None:
            return
        self._write(self._last_data, event.replace(",", ";"))


def _journal(msg):
    """Log to stderr and to the system journal (survives a shutdown)."""
    print(msg, file=sys.stderr)
    try:
        subprocess.run(["logger", "-t", "battery-monitor", msg],
                       check=False, timeout=5)
    except Exception:
        pass


class ShutdownGuard:
    """Confirm continuous, fresh evidence independently for UPS and SoC paths."""

    def __init__(self, cfg, on_event=None, perform_shutdown=None, clock=time.monotonic,
                 before_shutdown=None):
        self._clock = clock
        self._perform_shutdown = perform_shutdown or self._run_shutdown
        self._on_event = on_event
        self._before_shutdown = before_shutdown
        self.result = None
        self.reason = None
        self._attempts = 0
        self._retry_at = 0
        self.update_config(cfg)

    def _event(self, message):
        _journal(message)
        if self._on_event:
            self._on_event(message)

    def _run_shutdown(self, reboot):
        action = "-r" if reboot else "-h"
        return subprocess.run(["sudo", "-n", "/sbin/shutdown", action, "now"],
                              check=True, timeout=8, capture_output=True, text=True)

    def tick(self, data):
        now = self._clock()
        current_age = sample_age(data, now) if data else None
        if not self.enabled or current_age is None or current_age > MAX_SAMPLE_GAP:
            self._request = self._low_since = self._last = None
            return
        if self._last is None or now - self._last > MAX_SAMPLE_GAP:
            self._request = self._low_since = None
        self._last = now
        on_ac, pct = data.get("ac_power"), data.get("bat_percent")
        req, voltage = data.get("shutdown_request"), data.get("ocv_mv")
        if on_ac is True or (req == 0 and pct is not None and pct >= self.clear_pct):
            self._attempts = 0
        if self.result == "accepted":
            return

        known_request = req in self.low_request_codes or req == 2
        if on_ac is False and known_request:
            if self._request is None or self._request[0] != req:
                self._request = (req, now)
                self._event(f"Confirming UPS shutdown request {req}")
        else:
            self._request = None

        volts_ok = data.get("ups_type") != "pipower5" or (
            voltage is not None and voltage <= self.low_volts * 1000
        )
        if on_ac is False and pct is not None and pct <= self.low_pct and volts_ok:
            if self._low_since is None:
                self._low_since = now
        else:
            self._low_since = None

        if self._request and now - self._request[1] >= self.req_confirm_s:
            reason = f"UPS request {req}"
        elif self._low_since is not None and now - self._low_since >= self.confirm_s:
            reason = "Confirmed low battery"
        else:
            return
        if self._attempts >= 2 or now < self._retry_at:
            return
        self._attempts += 1
        self.reason = reason
        if not self.command_supported:
            self.result = "unsupported configuration"
            self._event(f"Shutdown unavailable: {reason}; configure Halt or Reboot in Protection")
            self._attempts = 2
            return
        self._event(f"Requesting shutdown: {reason}; charge={pct}, voltage={voltage} mV")
        try:
            if self._before_shutdown:
                self._before_shutdown(req != 2 or reason == "Confirmed low battery")
            self._perform_shutdown(self.reboot)
        except (OSError, subprocess.SubprocessError) as error:
            self.result = "failed"
            self._retry_at = now + 10
            self._event(f"Shutdown command failed: {error}")
        else:
            self.result = "accepted"
            self._event(f"Shutdown command accepted: {reason}")

    def update_config(self, cfg):
        sd = cfg["shutdown"]
        self.enabled = bool(sd["enable"])
        self.low_pct = int(sd["low_percent"])
        self.clear_pct = int(sd["clear_percent"])
        self.confirm_s = float(sd["confirm_seconds"])
        self.req_confirm_s = float(sd["request_confirm_seconds"])
        self.low_volts = float(sd["low_volts"])
        codes = sd.get("low_request_codes", [1])
        self.low_request_codes = {code for code in codes if type(code) is int and code in (1, 3)}
        command = sd["command"]
        try:
            args = shlex.split(command)
        except (ValueError, TypeError):
            args = []
        self.command_supported = (
            len(args) in (4, 5) and args[:2] == ["sudo", "/sbin/shutdown"] and
            args[2] in ("-h", "-r") and args[3] == "now"
        )
        self.reboot = self.command_supported and args[2] == "-r"
        self._request = self._low_since = self._last = None


class MQTTPublisher:
    """Publishes UPS status to MQTT if enabled."""

    def __init__(self, cfg):
        self._client = None
        self._enabled = False
        self._topic = "raspberrypi/ups/status"
        self.update_config(cfg)

    def update_config(self, cfg):
        mq = cfg.get("mqtt", {})
        self._enabled = mq.get("enable", False)
        if not self._enabled:
            self._disconnect()
            return
        try:
            import paho.mqtt.client as mqtt_mod
        except ImportError:
            print("paho-mqtt not installed, MQTT disabled",
                  file=sys.stderr)
            self._enabled = False
            return
        self._topic = mq.get("topic", "raspberrypi/ups/status")
        try:
            try:
                cbv = mqtt_mod.CallbackAPIVersion.VERSION2
                self._client = mqtt_mod.Client(
                    callback_api_version=cbv,
                    client_id=mq.get("client_id", "rp5-ups"),
                )
            except (AttributeError, TypeError):
                self._client = mqtt_mod.Client(
                    client_id=mq.get("client_id", "rp5-ups"),
                )
            host = mq.get("host", "127.0.0.1")
            port = int(mq.get("port", 1883))
            self._client.connect(host, port, keepalive=30)
            self._client.loop_start()
        except Exception as e:
            print(f"MQTT connect failed: {e}", file=sys.stderr)
            self._enabled = False

    def publish(self, data):
        if not self._enabled or not self._client or data is None:
            return
        try:
            payload = json.dumps(data)
            self._client.publish(self._topic, payload, retain=True)
        except Exception:
            pass

    def _disconnect(self):
        if self._client:
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None



def read_service_status():
    """Read the shared snapshot. Use the service's monotonic clock for age."""
    try:
        with open(SERVICE_STATUS) as stream:
            result = json.load(stream)
        if isinstance(result, dict):
            return result
    except (OSError, ValueError):
        pass
    return {}


def telemetry_available(data):
    age = sample_age(data)
    return bool(age is not None and age <= STATUS_MAX_AGE and data.get("telemetry_valid"))


def format_status(data):
    if not telemetry_available(data):
        return "Battery telemetry unavailable" if data else "Monitoring service unavailable"
    pct = data["bat_percent"]
    if data["ac_power"] is True:
        if data.get("is_charging") is True:
            return f"{pct}% · Charging"
        if data.get("soc_calibrated") and pct == 100:
            return "100% · Fully charged"
        return f"{pct}% · External power"
    minutes = data.get("estimated_runtime_min")
    if minutes is None:
        return f"{pct}% · On battery"
    if minutes < 1:
        return f"{pct}% · At estimated shutdown reserve"
    if minutes < 60:
        return f"{pct}% · ~{minutes} min to shutdown"
    hours, minutes = divmod(minutes, 60)
    return f"{pct}% · ~{hours} hr {minutes:02d} min to shutdown"


def read_service_config():
    """Keep the last valid configuration if a live edit is invalid."""
    with open(CONFIG_PATH) as stream:
        overrides = yaml.safe_load(stream) or {}
    if not isinstance(overrides, dict):
        raise ValueError("Configuration must be a mapping")
    cfg = _deep_copy(DEFAULT_CONFIG)
    for key, value in overrides.items():
        if key in cfg and not isinstance(value, dict):
            raise ValueError(f"{key} must be a mapping")
    _deep_merge(cfg, overrides)
    pp, sd, alerts = cfg["pipower5"], cfg["shutdown"], cfg["pack_alerts"]
    limits = [(pp, "battery_capacity_wh", 1, 200), (sd, "low_percent", 1, 50),
              (sd, "clear_percent", 1, 100), (sd, "low_volts", 1, 20),
              (sd, "confirm_seconds", 1, 3600), (sd, "request_confirm_seconds", 1, 3600),
              (pp, "internal_resistance_ohm", 0, 5), (pp, "empty_volts", 1, 20),
              (pp, "full_volts", 1, 20), (pp, "soc_smoothing_samples", 1, 10000),
              (pp, "soc_resume_gap_seconds", 0, 86400),
              (alerts, "confirm_seconds", 1, 3600)]
    for section, key, minimum, maximum in limits:
        if plausible_number(section[key], minimum=minimum, maximum=maximum) is None:
            raise ValueError(f"Invalid {key}")
    for section, key in [(pp, "use_learned_capacity"), (pp, "soc_from_voltage"), (sd, "enable")]:
        if type(section[key]) is not bool:
            raise ValueError(f"Invalid {key}")
    if not isinstance(sd["low_request_codes"], list) or not isinstance(sd["command"], str):
        raise ValueError("Invalid shutdown configuration")
    if pp["empty_volts"] >= pp["full_volts"]:
        raise ValueError("empty_volts must be below full_volts")
    for key in ("min_volts", "max_volts", "max_charge_amps", "max_discharge_amps"):
        if alerts[key] is not None and plausible_number(alerts[key], minimum=0.01) is None:
            raise ValueError(f"Invalid {key}")
    if alerts["min_volts"] and alerts["max_volts"] and alerts["min_volts"] >= alerts["max_volts"]:
        raise ValueError("min_volts must be below max_volts")
    return cfg


class PackAlerts:
    """Optional, user-verified pack limits. Alerts never request shutdown."""

    def __init__(self):
        self.pending = {}
        self.active = set()

    def update(self, data, limits, now):
        v, a = data.get("battery_voltage_mv"), data.get("battery_current_ma")
        conditions = (
            ("Pack voltage low", v, limits["min_volts"], -1),
            ("Pack voltage high", v, limits["max_volts"], 1),
            ("Charge current high", a, limits["max_charge_amps"], 1),
            ("Discharge current high", a, limits["max_discharge_amps"], -1),
        )
        active = set()
        for label, reading, limit, sign in conditions:
            if reading is None or limit is None or sign * reading / 1000 <= sign * limit:
                self.pending.pop(label, None)
                continue
            started, last = self.pending.get(label, (now, now))
            if now - last > MAX_SAMPLE_GAP:
                started = now
            self.pending[label] = (started, now)
            if now - started >= limits["confirm_seconds"]:
                active.add(label)
        new = sorted(active - self.active)
        self.active = active
        return new


class MonitorService:
    """Boot-started single writer for the UPS, state, and status snapshots."""

    def __init__(self):
        self.cfg = read_service_config()
        self.config_stamp = os.stat(CONFIG_PATH).st_mtime_ns
        self.backend = None
        self.connected = False
        self.hardware = {}
        self.last_valid = None
        self.events = deque(maxlen=12)
        self.output = queue.Queue(maxsize=64)
        self.stop = threading.Event()
        self.alarms = PackAlerts()
        self.guard = ShutdownGuard(self.cfg, on_event=self.event,
                                   before_shutdown=self.checkpoint)
        self._last_good = None
        self._diagnostic = threading.Thread(target=self.record, daemon=True)

    def enqueue(self, kind, value):
        try:
            self.output.put_nowait((kind, value))
        except queue.Full:
            if kind != "sample":
                _journal("Diagnostic queue full; event retained in status and journal")

    def event(self, message):
        self.events.append({"time": utc_now(), "message": message})
        self.enqueue("event", message)

    def checkpoint(self, record_low=False):
        if self.backend and getattr(self.backend, "_soc", None):
            if record_low:
                self.backend._soc.record_operating_low()
            self.backend._soc._save_state(force=True)

    def record(self):
        trace = PowerTrace(self.cfg)
        mqtt = MQTTPublisher(self.cfg)
        while True:
            kind, value = self.output.get()
            try:
                if kind == "stop":
                    trace._close()
                    return
                if kind == "config":
                    trace.update_config(value)
                    mqtt._disconnect()
                    mqtt.update_config(value)
                elif kind == "event":
                    trace.mark(value)
                else:
                    trace.record(value)
                    mqtt.publish(value)
            except Exception as error:
                _journal(f"Diagnostic output failed: {error}")

    def reload_config(self):
        try:
            stamp = os.stat(CONFIG_PATH).st_mtime_ns
            if stamp == self.config_stamp:
                return
            self.config_stamp = stamp
            new = read_service_config()
        except (OSError, ValueError, yaml.YAMLError) as error:
            _journal(f"Configuration reload failed; previous settings still active: {error}")
            self.event("Configuration reload failed")
            return
        old, self.cfg = self.cfg, new
        if old["shutdown"] != new["shutdown"]:
            self.guard.update_config(new)
        if self.backend:
            old_battery = {key: value for key, value in old["pipower5"].items()
                           if key not in ("battery_capacity_wh", "use_learned_capacity")}
            new_battery = {key: value for key, value in new["pipower5"].items()
                           if key not in ("battery_capacity_wh", "use_learned_capacity")}
            if old["serial"] != new["serial"] or old_battery != new_battery:
                self.checkpoint()
                self.backend.close()
                self.backend = None
                self.connected = False
            elif isinstance(self.backend, PiPower5Backend):
                self.backend.configure(new)
        self.enqueue("config", new)

    def read(self, reconnect):
        if not self.connected:
            if not reconnect:
                return None
            if self.backend is None:
                self.backend = create_backend(self.cfg)
            self.connected = self.backend.open()
            if not self.connected:
                self.backend.close()
                # Detection can change after late hardware startup or a bus reset.
                self.checkpoint()
                self.backend = None
                return None
            self.hardware = self.backend.get_hardware_info()
        result = self.backend.read_status()
        if result is None:
            self.connected = False
            self.backend.close()
            if isinstance(self.backend, PiPower5Backend):
                self.backend.gap()
            else:
                self.backend = None
            return None
        result.setdefault("sample_monotonic", time.monotonic())
        result.setdefault("telemetry_valid", result.get("bat_percent") is not None)
        return result

    def publish(self, data):
        record = dict(data, monitor_version=VERSION, last_valid_monotonic=self.last_valid,
                      hardware=self.hardware, shutdown_enabled=self.guard.enabled,
                      shutdown_status=self.guard.result, shutdown_reason=self.guard.reason,
                      shutdown_command_supported=self.guard.command_supported,
                      events=list(self.events), pack_alerts=sorted(self.alarms.active))
        record["cpu_freq_mhz"] = freq_khz_to_mhz(get_current_freq())
        session_dir = SESSION_DIR
        try:
            with open(os.path.join(session_dir, "battery-monitor-refresh.json")) as stream:
                refresh = json.load(stream)
            age = sample_age(refresh)
            record["refresh_hz"] = refresh.get("refresh_hz") if age is not None and age <= 45 else None
        except (OSError, ValueError, AttributeError):
            record["refresh_hz"] = None
        payload = json.dumps(record, allow_nan=False)
        atomic_text(SERVICE_STATUS, payload)
        if os.path.isdir(session_dir):
            try:
                atomic_text(os.path.join(session_dir, "battery-monitor-status.json"), payload)
            except OSError as error:
                _journal(f"Cannot publish compatibility status: {error}")
        self.enqueue("sample", record)

    def run(self):
        self._diagnostic.start()
        signal.signal(signal.SIGTERM, lambda *_: self.stop.set())
        signal.signal(signal.SIGINT, lambda *_: self.stop.set())
        retry_at = 0.0
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                self.reload_config()
                reconnect = not self.connected and now >= retry_at
                if reconnect:
                    retry_at = now + 5
                data = self.read(reconnect)
                if self.backend and getattr(self.backend, "_soc", None) and os.path.isfile(RESET_REQUEST):
                    if self.backend._soc.reset_learning():
                        os.unlink(RESET_REQUEST)
                        self.event("Battery learning and energy history reset")
                    data = None
                valid = data is not None and data["telemetry_valid"]
                if valid:
                    self.last_valid = data["sample_monotonic"]
                if self._last_good is not None and self._last_good != valid:
                    self.event("Battery telemetry restored" if valid else "Battery telemetry unavailable")
                self._last_good = valid
                for alert in self.alarms.update(data or {}, self.cfg["pack_alerts"], now):
                    self.event(alert)
                self.guard.tick(data)
                self.publish(data or {"telemetry_valid": False, "timestamp": int(time.time())})
                self.stop.wait(max(0, POLL_SECONDS - (time.monotonic() - now)))
        finally:
            self.checkpoint()
            if self.backend:
                self.backend.close()
            self.enqueue("stop", None)
            self._diagnostic.join(timeout=1)


# ═══════════════════════════════════════════════════════════════
# Battery Icon Selection
# ═══════════════════════════════════════════════════════════════

def battery_icon_name(percent, ac_power):
    if ac_power:
        if percent >= 95:
            return "battery-full-charged"
        elif percent >= 70:
            return "battery-full-charging"
        elif percent >= 40:
            return "battery-good-charging"
        elif percent >= 15:
            return "battery-low-charging"
        else:
            return "battery-caution-charging"
    else:
        if percent >= 70:
            return "battery-full"
        elif percent >= 40:
            return "battery-good"
        elif percent >= 15:
            return "battery-low"
        else:
            return "battery-caution"


def battery_icon_fallback(percent, ac_power):
    if percent >= 70:
        return "battery-full"
    elif percent >= 40:
        return "battery-good"
    elif percent >= 15:
        return "battery-low"
    else:
        return "battery-caution"


def get_best_icon(percent, ac_power):
    name = battery_icon_name(percent, ac_power)
    theme = Gtk.IconTheme.get_default()
    if theme.has_icon(name):
        return name
    return battery_icon_fallback(percent, ac_power)


# ═══════════════════════════════════════════════════════════════
# Settings Window (tabbed)
# ═══════════════════════════════════════════════════════════════

class BatterySettingsWindow(Gtk.Dialog):
    """One native preferences window with live readings and staged edits."""

    def __init__(self, application, cfg, on_save):
        super().__init__(title="Battery Monitor Settings", application=application)
        width, height = 570, 680
        display = self.get_display()
        if display.get_n_monitors():
            monitor = display.get_primary_monitor() or display.get_monitor(0)
            workarea = monitor.get_workarea()
            # Leave space for the compositor's panel and window decorations.
            width = min(width, workarea.width)
            height = min(height, max(1, workarea.height - 48))
        self.set_default_size(width, height)
        self.cfg = _deep_copy(cfg)
        self.on_save = on_save
        self._build_ui()

    def _page(self, notebook, name):
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("start", "end", "top", "bottom"):
            getattr(content, f"set_margin_{side}")(14)
        scroll.add(content)
        notebook.append_page(scroll, Gtk.Label(label=name))
        return content

    def _section(self, parent, title):
        frame = Gtk.Frame(label=title)
        grid = Gtk.Grid(column_spacing=16, row_spacing=8)
        for side in ("start", "end", "top", "bottom"):
            getattr(grid, f"set_margin_{side}")(10)
        frame.add(grid)
        parent.pack_start(frame, False, False, 0)
        return grid

    def _field(self, grid, row, title, widget=None, unit=None):
        label = Gtk.Label(label=title, xalign=0)
        label.set_line_wrap(True)
        label.set_hexpand(True)
        grid.attach(label, 0, row, 1, 1)
        if widget is None:
            widget = Gtk.Label(xalign=1, selectable=True, wrap=True, max_width_chars=29)
        else:
            label.set_mnemonic_widget(widget)
        box = Gtk.Box(spacing=6)
        box.pack_start(widget, True, True, 0)
        if unit:
            box.pack_start(Gtk.Label(label=unit), False, False, 0)
        grid.attach(box, 1, row, 1, 1)
        return widget

    def _build_ui(self):
        outer = self.get_content_area()
        outer.set_spacing(8)
        notebook = Gtk.Notebook()
        notebook.set_scrollable(True)
        outer.pack_start(notebook, True, True, 0)

        battery = self._page(notebook, "Battery")
        status = self._section(battery, "Live status")
        self.live = Gtk.Label(xalign=0, wrap=True)
        self.live.get_style_context().add_class("title")
        status.attach(self.live, 0, 0, 2, 1)
        self.level = Gtk.ProgressBar()
        self.level.set_hexpand(True)
        status.attach(self.level, 0, 1, 2, 1)
        self.sample = Gtk.Label(xalign=0, wrap=True)
        status.attach(self.sample, 0, 2, 2, 1)

        capacity = self._section(battery, "Capacity")
        pp = self.cfg["pipower5"]
        self.ups_capacity = Gtk.SpinButton.new_with_range(1, 200, 0.1)
        self.ups_capacity.set_digits(1)
        self.ups_capacity.set_value(pp["battery_capacity_wh"])
        self._field(capacity, 0, "Expected capacity", self.ups_capacity, "Wh")
        self.capacity_learning = Gtk.CheckButton.new_with_mnemonic("_Use learned capacity when available")
        self.capacity_learning.set_active(pp["use_learned_capacity"])
        capacity.attach(self.capacity_learning, 0, 1, 2, 1)
        self.cap_in_use = self._field(capacity, 2, "Capacity in use")
        self.measurements = self._field(capacity, 3, "Accepted measurements")
        self.last_measurement = self._field(capacity, 4, "Last measurement")

        protection = self._page(notebook, "Protection")
        guard = self._section(protection, "Automatic shutdown")
        sd, nf = self.cfg["shutdown"], self.cfg["notifications"]
        self.sd_enable = Gtk.CheckButton.new_with_mnemonic("_Shut down on low battery")
        self.sd_enable.set_active(sd["enable"])
        guard.attach(self.sd_enable, 0, 0, 2, 1)
        self.sd_low = Gtk.SpinButton.new_with_range(1, 50, 1)
        self.sd_low.set_value(sd["low_percent"])
        self._field(guard, 1, "Low battery threshold", self.sd_low, "%")
        self.sd_confirm = Gtk.SpinButton.new_with_range(1, 3600, 1)
        self.sd_confirm.set_value(sd["confirm_seconds"])
        self._field(guard, 2, "Confirmation delay", self.sd_confirm, "s")
        self.sd_action = Gtk.ComboBoxText()
        self.sd_action.append("halt", "Halt")
        self.sd_action.append("reboot", "Reboot")
        current = ShutdownGuard(self.cfg)
        if not current.command_supported:
            self.sd_action.append("custom", "Custom command · unsupported")
        self.sd_action.set_active_id("reboot" if current.reboot else
                                     "halt" if current.command_supported else "custom")
        self._field(guard, 3, "Low battery action", self.sd_action)
        self.guard_label = self._field(guard, 4, "Shutdown status")
        hw = self._section(protection, "Power cutoff")
        self._poweroff_label = self._field(hw, 0, "Pi bootloader power-off on halt")
        self._poweroff_label.set_text("Checking…")
        self._field(hw, 1, "HAT output cutoff").set_text("Physical verification required")
        enable = Gtk.Button(label="Enable power-off on halt")
        enable.connect("clicked", self._on_enable_poweroff)
        hw.attach(enable, 0, 2, 2, 1)
        alerts = self._section(protection, "Notifications")
        self.nf_enable = Gtk.CheckButton.new_with_mnemonic("Low battery _warning")
        self.nf_enable.set_active(nf["enable"])
        alerts.attach(self.nf_enable, 0, 0, 2, 1)
        self.nf_warn = Gtk.SpinButton.new_with_range(1, 50, 1)
        self.nf_warn.set_value(nf["warn_percent"])
        self._field(alerts, 1, "Warn at", self.nf_warn, "%")

        power_page = self._page(notebook, "Power Saver")
        ps = self.cfg.get("power_saver", {})

        # On Battery
        bat_frame = Gtk.Frame(label="  On Battery  ")
        bat_grid = Gtk.Grid(column_spacing=12, row_spacing=2)
        bat_grid.set_margin_start(12)
        bat_grid.set_margin_end(12)
        bat_grid.set_margin_top(4)
        bat_grid.set_margin_bottom(4)

        self.ps_cpu = Gtk.CheckButton(
            label="Switch CPU to power saving on battery"
        )
        self.ps_cpu.set_active(ps.get("cpu_governor", False))
        bat_grid.attach(self.ps_cpu, 0, 0, 2, 1)

        self.ps_bt = Gtk.CheckButton(
            label="Disable Bluetooth on battery"
        )
        self.ps_bt.set_active(ps.get("disable_bluetooth", False))
        bat_grid.attach(self.ps_bt, 0, 1, 2, 1)

        self.ps_wifi = Gtk.CheckButton(
            label="Disable Wi-Fi on battery"
        )
        self.ps_wifi.set_active(ps.get("disable_wifi", False))
        bat_grid.attach(self.ps_wifi, 0, 2, 2, 1)

        bat_frame.add(bat_grid)
        power_page.pack_start(bat_frame, False, False, 0)

        # CPU Frequency
        freq_frame = Gtk.Frame(label="  CPU Frequency  ")
        freq_grid = Gtk.Grid(column_spacing=12, row_spacing=2)
        freq_grid.set_margin_start(12)
        freq_grid.set_margin_end(12)
        freq_grid.set_margin_top(4)
        freq_grid.set_margin_bottom(4)

        avail = get_available_frequencies()
        avail_mhz = [freq_khz_to_mhz(f) for f in avail] if avail else []
        self._avail_mhz = avail_mhz
        hw_max = avail_mhz[-1] if avail_mhz else 0

        freq_grid.attach(Gtk.Label(label="Max on AC:", xalign=0),
                         0, 0, 1, 1)
        self.freq_ac_combo = Gtk.ComboBoxText()
        self.freq_ac_combo.append_text(
            f"Default ({hw_max} MHz)" if hw_max else "Default"
        )
        cfg_ac_khz = int(ps.get("max_freq_ac", 0))
        cfg_ac_mhz = freq_khz_to_mhz(cfg_ac_khz) if cfg_ac_khz else 0
        ac_active = 0
        for i, mhz in enumerate(avail_mhz):
            self.freq_ac_combo.append_text(f"{mhz} MHz")
            if cfg_ac_mhz == mhz:
                ac_active = i + 1
        self.freq_ac_combo.set_active(ac_active)
        freq_grid.attach(self.freq_ac_combo, 1, 0, 1, 1)

        freq_grid.attach(Gtk.Label(label="Max on battery:", xalign=0),
                         0, 1, 1, 1)
        self.freq_bat_combo = Gtk.ComboBoxText()
        self.freq_bat_combo.append_text(
            f"Default ({hw_max} MHz)" if hw_max else "Default"
        )
        cfg_bat_khz = int(ps.get("max_freq_battery", 0))
        cfg_bat_mhz = freq_khz_to_mhz(cfg_bat_khz) if cfg_bat_khz else 0
        bat_active = 0
        for i, mhz in enumerate(avail_mhz):
            self.freq_bat_combo.append_text(f"{mhz} MHz")
            if cfg_bat_mhz == mhz:
                bat_active = i + 1
        self.freq_bat_combo.set_active(bat_active)
        freq_grid.attach(self.freq_bat_combo, 1, 1, 1, 1)

        # Live CPU status
        freq_grid.attach(Gtk.Label(label="Current:", xalign=0),
                         0, 2, 1, 1)
        self._freq_label = Gtk.Label(xalign=0)
        self._update_freq_label()
        freq_grid.attach(self._freq_label, 1, 2, 1, 1)

        freq_frame.add(freq_grid)
        power_page.pack_start(freq_frame, False, False, 0)

        # Display
        disp_frame = Gtk.Frame(label="  Display  ")
        disp_grid = Gtk.Grid(column_spacing=12, row_spacing=2)
        disp_grid.set_margin_start(12)
        disp_grid.set_margin_end(12)
        disp_grid.set_margin_top(4)
        disp_grid.set_margin_bottom(4)

        self.ps_refresh = Gtk.CheckButton(
            label="Reduce refresh rate (60→30 Hz)"
        )
        self.ps_refresh.set_tooltip_text(
            "Lowers HDMI refresh rate to save ~0.3–0.5W.\n"
            "Applied at startup while battery-monitor is running.\n"
            "No visual impact on LCD panels."
        )
        self.ps_refresh.set_active(ps.get("reduce_refresh_rate", False))
        disp_grid.attach(self.ps_refresh, 0, 0, 2, 1)

        disp_grid.attach(Gtk.Label(label="Current:", xalign=0),
                         0, 1, 1, 1)
        refresh_hz = get_current_refresh_rate()
        self._refresh_label = Gtk.Label(
            label=f"{refresh_hz} Hz" if refresh_hz else "—", xalign=0
        )
        disp_grid.attach(self._refresh_label, 1, 1, 1, 1)

        disp_frame.add(disp_grid)
        power_page.pack_start(disp_frame, False, False, 0)

        diagnostics = self._page(notebook, "Diagnostics")
        readings = self._section(diagnostics, "Readings")
        fields = ("UPS firmware", "Pack voltage and current", "UPS input", "UPS output",
                  "UPS request code", "Pack alerts", "Observed charged", "Observed discharged",
                  "Tracking started", "Measurement gaps", "Last full-to-low observation")
        self.readings = {name: self._field(readings, row, name) for row, name in enumerate(fields)}
        serial = self._section(diagnostics, "Serial connection")
        self.ups_port = Gtk.Entry()
        self.ups_port.set_text(self.cfg["serial"]["port"])
        self._field(serial, 0, "Serial port", self.ups_port)
        history = self._section(diagnostics, "Recent events")
        self.events_label = Gtk.Label(xalign=0, selectable=True, wrap=True, width_chars=36)
        history.attach(self.events_label, 0, 0, 2, 1)
        tools = Gtk.Box(spacing=8)
        diagnostics.pack_start(tools, False, False, 0)
        export = Gtk.Button(label="Export trace…")
        export.connect("clicked", self._export_trace)
        tools.pack_start(export, False, False, 0)
        self.reset_button = Gtk.Button(label="Reset for new battery…")
        self.reset_button.connect("clicked", self._reset_pack)
        tools.pack_start(self.reset_button, False, False, 0)

        self.message = Gtk.Label(xalign=0, wrap=True)
        self.message.set_margin_start(12)
        self.message.set_margin_end(12)
        outer.pack_start(self.message, False, False, 0)
        self.add_button("_Cancel", Gtk.ResponseType.CANCEL)
        apply = self.add_button("_Apply", Gtk.ResponseType.APPLY)
        apply.get_style_context().add_class("suggested-action")
        self.set_response_sensitive(Gtk.ResponseType.APPLY, False)
        self.connect("response", self._response)
        for widget, event in (
            (self.ups_capacity, "value-changed"), (self.capacity_learning, "toggled"),
            (self.sd_enable, "toggled"), (self.sd_low, "value-changed"),
            (self.sd_confirm, "value-changed"), (self.sd_action, "changed"),
            (self.nf_enable, "toggled"), (self.nf_warn, "value-changed"),
            (self.ps_cpu, "toggled"), (self.ps_bt, "toggled"), (self.ps_wifi, "toggled"),
            (self.freq_ac_combo, "changed"), (self.freq_bat_combo, "changed"),
            (self.ps_refresh, "toggled"), (self.ups_port, "changed"),
        ):
            widget.connect(event, self._changed)
        self._freq_timer = GLib.timeout_add_seconds(2, self._update_freq_label)
        self.connect("destroy", self._on_destroy)
        threading.Thread(target=self._query_poweroff, daemon=True).start()

    def _query_poweroff(self):
        state = power_off_on_halt_state()
        GLib.idle_add(self._poweroff_label.set_text,
                      {True: "Enabled", False: "Disabled", None: "Unavailable"}[state])

    def _refresh_poweroff_label(self):
        threading.Thread(target=self._query_poweroff, daemon=True).start()

    def show_status(self, data):
        self.live.set_text(format_status(data))
        valid = telemetry_available(data)
        self.level.set_fraction(data["bat_percent"] / 100 if valid else 0)
        self.level.set_visible(valid)
        age = sample_age({"sample_monotonic": data.get("last_valid_monotonic")})
        self.sample.set_text(f"Last valid reading {int(age)} s ago" if age is not None and not valid else "")
        self.sample.set_visible(bool(self.sample.get_text()))
        source = {"configured": "Configured", "learned": "Learned",
                  "legacy": "Source unknown"}.get(data.get("capacity_source"), "—")
        value = data.get("effective_capacity_wh")
        self.cap_in_use.set_text(f"{value:.1f} Wh · {source}" if value is not None else "—")
        self.measurements.set_text(str(data.get("accepted_measurements", "—")))
        date = self._local_date(data.get("last_measurement_at"))
        method = data.get("last_measurement_method")
        self.last_measurement.set_text(f"{date} · {method}" if method else date)
        if not data or (sample_age(data) is None and age is None):
            guard = "Waiting for UPS telemetry" if data else "Service unavailable"
        elif not valid:
            guard = "Battery telemetry unavailable"
        elif not data.get("shutdown_enabled"):
            guard = "Disabled"
        elif not data.get("shutdown_command_supported"):
            guard = "Choose Halt or Reboot"
        else:
            guard = "Monitoring"
        if data.get("shutdown_status"):
            guard = f"{guard} · {data['shutdown_status'].capitalize()}"
        self.guard_label.set_text(guard)
        hardware = data.get("hardware", {})
        self.readings["UPS firmware"].set_text(str(hardware.get("firmware", "—")))
        electrical = data if sample_age(data) is not None and sample_age(data) <= STATUS_MAX_AGE else {}
        self.readings["Pack voltage and current"].set_text(
            self._reading(electrical, ("battery_voltage_mv", 1000, "V"), ("battery_current_ma", 1000, "A")))
        self.readings["UPS input"].set_text(self._reading(electrical, ("input_power_w", 1, "W")))
        self.readings["UPS output"].set_text(self._reading(electrical, ("output_power_w", 1, "W")))
        request = electrical.get("shutdown_request")
        self.readings["UPS request code"].set_text(str(request) if request is not None else "—")
        self.readings["Pack alerts"].set_text(", ".join(data.get("pack_alerts", [])) or "—")
        self.readings["Observed charged"].set_text(
            self._reading(data, ("charged_ah", 1, "Ah"), ("charged_wh", 1, "Wh")))
        self.readings["Observed discharged"].set_text(
            self._reading(data, ("discharged_ah", 1, "Ah"), ("discharged_wh", 1, "Wh")))
        self.readings["Tracking started"].set_text(self._local_date(data.get("tracking_started_at")))
        self.readings["Measurement gaps"].set_text(str(data.get("measurement_gaps", "—")))
        self.readings["Last full-to-low observation"].set_text(
            self._reading(data.get("last_full_to_low") or {}, ("ah", 1, "Ah"), ("wh", 1, "Wh")))
        self.events_label.set_text("\n".join(
            f"{self._local_date(event.get('time'))}  {event['message']}"
            for event in reversed(data.get("events", [])[-6:])
        ) or "No events recorded")
        self.reset_button.set_sensitive(data.get("ups_type") == "pipower5" and
                                        "tracking_started_at" in data)

    @staticmethod
    def _local_date(value):
        try:
            return datetime.datetime.fromisoformat(value).astimezone().strftime("%b %d, %Y %H:%M")
        except (TypeError, ValueError):
            return "—"

    @staticmethod
    def _reading(data, *columns):
        return " · ".join(
            f"{data[key] / scale:.2f} {unit}" if data.get(key) is not None else "—"
            for key, scale, unit in columns
        )

    def _export_trace(self, _button):
        path = os.path.expanduser(self.cfg["trace"]["path"])
        chooser = Gtk.FileChooserDialog(title="Export battery trace", transient_for=self,
                                        action=Gtk.FileChooserAction.SAVE)
        chooser.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Save", Gtk.ResponseType.OK)
        chooser.set_current_name("battery-monitor-trace.csv")
        chooser.set_do_overwrite_confirmation(True)
        if chooser.run() == Gtk.ResponseType.OK:
            try:
                shutil.copyfile(path, chooser.get_filename())
                self.message.set_text("Trace exported.")
            except OSError as error:
                self.message.set_text(f"Trace export failed: {error}")
        chooser.destroy()

    def _reset_pack(self, _button):
        dlg = Gtk.MessageDialog(transient_for=self, modal=True,
                                message_type=Gtk.MessageType.WARNING,
                                text="Reset battery learning and energy history?")
        dlg.format_secondary_text("Use this after replacing the battery pack.")
        dlg.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Reset", Gtk.ResponseType.OK)
        dlg.set_default_response(Gtk.ResponseType.CANCEL)
        response = dlg.run()
        dlg.destroy()
        if response == Gtk.ResponseType.OK:
            try:
                os.makedirs(os.path.dirname(RESET_REQUEST), exist_ok=True)
                atomic_json(RESET_REQUEST, {"requested_at": utc_now()}, durable=True)
                self.message.set_text("Battery reset requested.")
            except OSError as error:
                self.message.set_text(f"Battery reset could not be requested: {error}")

    def _on_enable_poweroff(self, _btn):
        confirm = Gtk.MessageDialog(transient_for=self, modal=True,
                                    message_type=Gtk.MessageType.QUESTION,
                                    text="Enable Pi bootloader power-off on halt?")
        confirm.format_secondary_text(
            "The change takes effect after a reboot. HAT output cutoff also requires the shutdown-sense connection.")
        confirm.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Enable", Gtk.ResponseType.OK)
        confirm.set_default_response(Gtk.ResponseType.CANCEL)
        response = confirm.run()
        confirm.destroy()
        if response != Gtk.ResponseType.OK:
            return
        try:
            r = subprocess.run(["sudo", "-n", POWEROFF_HELPER, "enable"],
                               capture_output=True, text=True, timeout=120)
            msg = (r.stdout + r.stderr).strip().splitlines()[-1] if (r.stdout + r.stderr).strip() else f"exit {r.returncode}"
        except Exception as e:
            msg = str(e)
        self._refresh_poweroff_label()
        dlg = Gtk.MessageDialog(transient_for=self, modal=True,
                                message_type=Gtk.MessageType.INFO,
                                buttons=Gtk.ButtonsType.OK,
                                text="Power-off on halt")
        dlg.format_secondary_text(msg + "\n\nThe bootloader change takes effect at the next reboot.")
        dlg.run()
        dlg.destroy()

    def _update_freq_label(self):
        gov = PowerSaver(self.cfg).get_current_governor()
        cur = freq_khz_to_mhz(get_current_freq())
        cap = freq_khz_to_mhz(get_current_max_freq())
        self._freq_label.set_text(f"{gov}, {cur}/{cap} MHz" if cur else gov)
        if hasattr(self, "_refresh_label"):
            hz = get_current_refresh_rate()
            self._refresh_label.set_text(f"{hz} Hz" if hz else "—")
        return True

    def _on_destroy(self, _widget):
        if hasattr(self, "_freq_timer"):
            GLib.source_remove(self._freq_timer)

    def _parse_freq_combo(self, combo):
        idx = combo.get_active()
        if idx <= 0:
            return 0
        mhz = self._avail_mhz[idx - 1]
        return freq_mhz_to_khz(mhz)

    def _form_config(self):
        cfg = _deep_copy(self.cfg)
        sd, nf, pp, ps = (cfg[key] for key in ("shutdown", "notifications", "pipower5", "power_saver"))
        sd.update(enable=self.sd_enable.get_active(), low_percent=self.sd_low.get_value_as_int(),
                  confirm_seconds=self.sd_confirm.get_value_as_int())
        action = self.sd_action.get_active_id()
        original = ShutdownGuard(self.cfg)
        original_action = "reboot" if original.reboot else "halt" if original.command_supported else "custom"
        if action != original_action:
            option = "-r" if action == "reboot" else "-h"
            sd["command"] = f"sudo /sbin/shutdown {option} now"
        nf.update(enable=self.nf_enable.get_active(), warn_percent=self.nf_warn.get_value_as_int())
        pp.update(battery_capacity_wh=round(self.ups_capacity.get_value(), 1),
                  use_learned_capacity=self.capacity_learning.get_active())
        cfg["serial"]["port"] = self.ups_port.get_text().strip()
        ps.update(cpu_governor=self.ps_cpu.get_active(), disable_bluetooth=self.ps_bt.get_active(),
                  disable_wifi=self.ps_wifi.get_active(), reduce_refresh_rate=self.ps_refresh.get_active())
        if self._avail_mhz:
            ps.update(max_freq_ac=self._parse_freq_combo(self.freq_ac_combo),
                      max_freq_battery=self._parse_freq_combo(self.freq_bat_combo))
        return cfg

    def _changed(self, _widget):
        self.set_response_sensitive(Gtk.ResponseType.APPLY, self._form_config() != self.cfg)

    def _response(self, _dialog, response):
        if response != Gtk.ResponseType.APPLY:
            self.destroy()
            return
        cfg = self._form_config()
        if cfg["shutdown"]["enable"] and cfg["notifications"]["enable"]:
            if cfg["notifications"]["warn_percent"] <= cfg["shutdown"]["low_percent"]:
                self.message.set_text("Set the warning above the shutdown percentage.")
                return
        if not cfg["serial"]["port"]:
            self.message.set_text("Enter a serial device path.")
            return
        old = self.cfg["power_saver"]["reduce_refresh_rate"]
        new = cfg["power_saver"]["reduce_refresh_rate"]
        preview = None
        if new and not old:
            preview = self._confirm_refresh_change()
            if not preview:
                self.message.set_text("Refresh rate change was not applied.")
                self.ps_refresh.set_active(old)
                return
            cfg["power_saver"]["refresh_confirmed_display"] = preview[0]
        elif old and not new:
            cfg["power_saver"].pop("refresh_confirmed_display", None)
        if not self.on_save(cfg):
            if preview:
                preview[1].close()
            self.message.set_text("Settings could not be saved. Check configuration permissions.")
            return
        if preview:
            try:
                with preview[1] as acknowledgement:
                    acknowledgement.write(b"keep")
            except OSError as error:
                _journal(f"Display preview acknowledgement failed: {error}")
        elif old and not new:
            set_refresh_rate(60)
        self.cfg = cfg
        self.message.set_text("Settings applied.")
        self._changed(None)

    def _confirm_refresh_change(self):
        """Restore the previous mode if the preview is cancelled or the UI exits."""
        display = get_display_description()
        rate = get_current_refresh_rate()
        if not display or not rate:
            return None
        try:
            restore = subprocess.Popen(
                [sys.executable, __file__, "--restore-refresh", str(rate), display],
                stdin=subprocess.PIPE, start_new_session=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            return None
        if not set_refresh_rate(30):
            restore.stdin.close()
            return None
        dlg = Gtk.MessageDialog(transient_for=self, modal=True,
                                message_type=Gtk.MessageType.QUESTION,
                                text="Keep 30 Hz?")
        dlg.format_secondary_text(f"The display returns to {rate} Hz in 12 seconds.")
        dlg.add_buttons("_Revert", Gtk.ResponseType.CANCEL, "_Keep 30 Hz", Gtk.ResponseType.OK)
        dlg.set_default_response(Gtk.ResponseType.CANCEL)

        def timeout():
            dlg.response(Gtk.ResponseType.CANCEL)
            return True

        timer = GLib.timeout_add_seconds(11, timeout)
        response = dlg.run()
        GLib.source_remove(timer)
        dlg.destroy()
        if response == Gtk.ResponseType.OK:
            return display, restore.stdin
        restore.stdin.close()
        return None


# ═══════════════════════════════════════════════════════════════
# Tray Application
# ═══════════════════════════════════════════════════════════════

class BatteryTray:
    """System tray indicator for UPS battery status."""

    def __init__(self, application):
        self.application = application
        self.settings = None
        self.cfg = load_config()
        self.data = {}
        self._warned = False
        self._pack_alerts = set()
        self._shutdown_failure = False
        self._warned_stale = False
        self._had_telemetry = False
        self.power = PowerSaver(self.cfg)
        self._power_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="power-saver")
        self._power_future = None
        self._refresh_retries = 0
        self._last_icon = self._last_label = None
        self._build_indicator()
        self._build_menu()
        self._update_ui()
        self._update_refresh_cache()
        GLib.timeout_add_seconds(2, self._update_ui)
        GLib.timeout_add_seconds(3, self._apply_startup_refresh)
        GLib.timeout_add_seconds(30, self._update_refresh_cache)

    def _build_indicator(self):
        self.status_icon = None
        if AppIndicator3:
            self.indicator = AppIndicator3.Indicator.new(
                APP_ID,
                "battery-missing",
                AppIndicator3.IndicatorCategory.HARDWARE,
            )
            self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
            self.indicator.set_title("Battery Monitor")
        else:
            self.indicator = None
            display = Gdk.Display.get_default()
            if display is None or "X11" not in display.__gtype__.name:
                return
            self.status_icon = Gtk.StatusIcon.new_from_icon_name(
                "battery-missing"
            )
            self.status_icon.set_tooltip_text("Battery Monitor")
            self.status_icon.connect("popup-menu", self._on_status_popup)
            self.status_icon.connect("activate", self._on_status_activate)

    def _on_status_popup(self, icon, button, time):
        self.menu.popup(None, None, Gtk.StatusIcon.position_menu,
                        icon, button, time)

    def _on_status_activate(self, icon):
        self.menu.popup(None, None, None, None, 0,
                        Gtk.get_current_event_time())

    # ── Menu ─────────────────────────────────────────────────

    def _build_menu(self):
        self.menu = Gtk.Menu()

        self.mi_status = Gtk.MenuItem(label="Battery: —")
        self.mi_status.set_sensitive(False)
        self.menu.append(self.mi_status)

        self.menu.append(Gtk.SeparatorMenuItem())

        item = Gtk.MenuItem(label="Battery Settings…")
        item.connect("activate", self._on_settings)
        self.menu.append(item)

        self.menu.append(Gtk.SeparatorMenuItem())

        self.menu.show_all()
        if self.indicator:
            self.indicator.set_menu(self.menu)

    def _update_ui(self):
        data = read_service_status()
        self.data = data
        label = format_status(data)
        if not telemetry_available(data):
            self._set_icon("battery-missing")
            age = sample_age({"sample_monotonic": data.get("last_valid_monotonic")})
            if age is not None:
                label += f" · Last reading {int(age)} s ago"
            if self._had_telemetry and not self._warned_stale:
                self._warned_stale = True
                self._notify("Battery telemetry unavailable", "Check Battery Monitor diagnostics.",
                             "battery-missing")
        else:
            self._had_telemetry = True
            self._warned_stale = False
            pct, ac = data["bat_percent"], data["ac_power"]
            self._set_icon(get_best_icon(pct, ac and data.get("is_charging") is True))
            if (ac is not None and ac != self.power._prev_ac and self.power.has_any_action()
                    and (self._power_future is None or self._power_future.done())):
                self._power_future = self._power_worker.submit(self.power.tick, data)
            nf = self.cfg["notifications"]
            if ac or pct > nf["warn_percent"] + 3:
                self._warned = False
            elif nf["enable"] and pct <= nf["warn_percent"] and not self._warned:
                self._warned = True
                self._notify("Low Battery", f"Battery at {pct}%. Connect charger.", "battery-caution")
        if telemetry_available(data):
            active = set(data.get("pack_alerts", []))
            for alert in sorted(active - self._pack_alerts):
                self._notify(alert, "Check the readings in Battery Monitor diagnostics.", "battery-caution")
            self._pack_alerts = active
        failed = data.get("shutdown_status") in ("failed", "unsupported configuration")
        if failed and not self._shutdown_failure:
            self._notify("Automatic shutdown unavailable", "Check Battery Monitor protection settings.",
                         "battery-caution")
        self._shutdown_failure = failed
        if label != self._last_label:
            self.mi_status.set_label(label)
            self._last_label = label
        if self.settings and self.settings.get_visible():
            self.settings.show_status(data)
        return True

    def _set_icon(self, name):
        if name == self._last_icon:
            return
        self._last_icon = name
        if self.indicator:
            self.indicator.set_icon_full(name, "Battery status")
        elif self.status_icon:
            self.status_icon.set_from_icon_name(name)

    def _notify(self, title, body, icon):
        try:
            subprocess.Popen(
                ["notify-send", "-i", icon, "-u", "critical", title, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            pass

    def _update_refresh_cache(self):
        self._cached_refresh_hz = get_current_refresh_rate()
        if os.environ.get("XDG_RUNTIME_DIR"):
            try:
                atomic_json(REFRESH_STATUS, {"refresh_hz": self._cached_refresh_hz,
                                             "sample_monotonic": time.monotonic()})
            except OSError:
                pass
        return True

    def _apply_startup_refresh(self):
        """Apply refresh rate at startup — only if this display was
        previously confirmed to work at 30Hz."""
        if not self.power.refresh_toggle:
            return False
        # Only apply if the current display matches what was confirmed
        confirmed = self.cfg.get("power_saver", {}).get(
            "refresh_confirmed_display"
        )
        if not confirmed:
            return False  # never confirmed, skip
        current_display = get_display_description()
        if not current_display or confirmed not in current_display:
            print(f"Skipping 30Hz: display '{current_display}' "
                  f"doesn't match confirmed '{confirmed}'",
                  file=sys.stderr)
            return False
        if self.power.apply_refresh_rate():
            self._cached_refresh_hz = get_current_refresh_rate()
            return False  # success
        self._refresh_retries = getattr(self, "_refresh_retries", 0) + 1
        if self._refresh_retries >= 5:
            return False
        return True  # retry

    def _on_settings(self, _widget=None):
        if self.settings is None:
            self.cfg = load_config()
            self.settings = BatterySettingsWindow(self.application, self.cfg, self._save_settings)
            self.settings.connect("destroy", self._forget_settings)
            self.settings.show_all()
            self.settings.show_status(read_service_status())
        self.settings.present()

    def _forget_settings(self, _widget):
        self.settings = None

    def _save_settings(self, new_cfg):
        if not save_config(new_cfg):
            return False
        if self.cfg["power_saver"] != new_cfg["power_saver"]:
            self.power = PowerSaver(new_cfg)
        self.cfg = new_cfg
        return True


class BatteryApplication(Gtk.Application):
    """One session instance; the menu activates the running app's preferences."""

    def __init__(self):
        super().__init__(application_id="io.github.spc6486.BatteryMonitor")
        self.tray = None
        self.open_preferences = False
        self.add_main_option("preferences", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Open Battery Monitor settings", None)
        self.add_main_option("tray", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start the tray indicator", None)
        self.connect("handle-local-options", self._handle_local_options)

    def _handle_local_options(self, _app, options):
        if options.contains("preferences"):
            self.open_preferences = True
            self.register(None)
            if self.get_is_remote():
                self.activate_action("preferences", None)
                return 0
        return -1

    def do_startup(self):
        Gtk.Application.do_startup(self)
        action = Gio.SimpleAction.new("preferences", None)
        action.connect("activate", self._show_preferences)
        self.add_action(action)

    def _ensure_tray(self):
        if self.tray is None:
            self.tray = BatteryTray(self)
            self.hold()

    def _show_preferences(self, _action=None, _parameter=None):
        self._ensure_tray()
        self.tray._on_settings()

    def do_activate(self):
        self._ensure_tray()
        if self.open_preferences:
            self.open_preferences = False
            self._show_preferences()



def cli_status(follow=False):
    print(f"Battery Monitor v{VERSION}")
    try:
        while True:
            data = read_service_status()
            print(format_status(data), flush=True)
            if not follow:
                return 0 if telemetry_available(data) else 1
            time.sleep(2)
    except KeyboardInterrupt:
        return 0


def restore_refresh(args):
    import select
    try:
        readable, _, _ = select.select([sys.stdin], [], [], 12)
        if readable and sys.stdin.read() == "keep":
            return 0
        if get_display_description() == args[1]:
            set_refresh_rate(int(args[0]))
    except (OSError, ValueError):
        return 1
    return 0


def main():
    args = sys.argv[1:]
    if args == ["--service"]:
        try:
            lock = open("/run/battery-monitor/service.lock", "a")
            with lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                MonitorService().run()
        except (OSError, ValueError, yaml.YAMLError) as error:
            _journal(f"Monitoring service cannot start: {error}")
            return 1
        return 0
    if args[:1] == ["--restore-refresh"] and len(args) == 3:
        return restore_refresh(args[1:])
    if args in (["--cli"], ["--status"]):
        return cli_status(follow=args == ["--cli"])
    if args in (["--help"], ["-h"]):
        print("Usage: battery-monitor [--preferences | --status | --cli | --version]")
        return 0
    if args == ["--version"]:
        print(f"Battery Monitor v{VERSION}")
        return 0
    if args not in ([], ["--preferences"], ["--tray"]):
        print("Unknown option. See battery-monitor --help.", file=sys.stderr)
        return 2
    return BatteryApplication().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
