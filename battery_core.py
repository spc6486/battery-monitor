"""Platform-independent measurement and shutdown helpers."""

import datetime
import json
import math
import os
import tempfile
import time

POLL_SECONDS = 1.0
MAX_SAMPLE_GAP = 3.0
STATUS_MAX_AGE = 5.0
NOMINAL_VOLTS = 7.4
THROUGHPUT_FIELDS = ("charged_ah", "discharged_ah", "charged_wh", "discharged_wh")


def atomic_json(path, data, durable=False):
    atomic_text(path, json.dumps(data, allow_nan=False), durable)


def atomic_text(path, payload, durable=False):
    directory = os.path.dirname(path)
    with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as stream:
        name = stream.name
        try:
            stream.write(payload)
            stream.flush()
            if durable:
                os.fsync(stream.fileno())
            os.replace(name, path)
            if durable:
                fd = os.open(directory, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            if os.path.exists(name):
                os.unlink(name)


def plausible_number(value, default=None, minimum=0, maximum=math.inf):
    if type(value) in (int, float) and math.isfinite(value) and minimum <= value <= maximum:
        return float(value)
    return default


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def sample_age(data, now=None):
    stamp = plausible_number(data.get("sample_monotonic"))
    if stamp is None:
        return None
    age = (time.monotonic() if now is None else now) - stamp
    return age if age >= 0 else None


class BatteryLoad:
    """Time-weighted discharge power, separate from the SoC estimator."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.power_w = None
        self.started = None
        self.last = None

    def update(self, now, on_ac, signed_w):
        if on_ac is not False or signed_w is None or signed_w >= 0:
            self.reset()
            return None
        if self.last is None or not 0 < now - self.last <= MAX_SAMPLE_GAP:
            self.started = now
            self.power_w = -signed_w
        else:
            alpha = -math.expm1(-(now - self.last) / 25)
            self.power_w += alpha * (-signed_w - self.power_w)
        self.last = now
        if now - self.started >= 5 and self.power_w >= 0.25:
            return self.power_w
        return None


def runtime_minutes(percent, capacity_ah, reserve_pct, discharge_w):
    if percent is None or discharge_w is None:
        return None
    usable_wh = max(0, percent - reserve_pct) / 100 * capacity_ah * NOMINAL_VOLTS
    return math.ceil(60 * usable_wh / discharge_w)


class Throughput:
    """Observed battery-side charge and energy, with explicit missing intervals."""

    def __init__(self, state):
        self.totals = {key: plausible_number(state.get(key), 0.0) for key in THROUGHPUT_FIELDS}
        self.started_at = state.get("tracking_started_at") or utc_now()
        self.gaps = int(plausible_number(state.get("measurement_gaps"), 0))
        self.last = None
        self.in_gap = False

    def gap(self):
        if not self.in_gap:
            self.gaps += 1
        self.in_gap = True
        self.last = None

    def sample(self, now, amps, volts, on_ac):
        previous = self.last
        delta = None
        if previous is not None:
            before, old_amps, old_volts, old_source = previous
            seconds = now - before
            if not 0 < seconds <= MAX_SAMPLE_GAP:
                self.gap()
            elif old_source == on_ac and old_amps * amps >= 0:
                direction = "charged" if amps + old_amps >= 0 else "discharged"
                ah = abs(old_amps + amps) * seconds / 7200
                wh = abs(old_amps * old_volts + amps * volts) * seconds / 7200
                self.totals[f"{direction}_ah"] += ah
                self.totals[f"{direction}_wh"] += wh
                delta = (direction, ah, wh)
            else:
                self.gap()
        self.last = (now, amps, volts, on_ac)
        self.in_gap = False
        return delta

    def snapshot(self):
        return dict(self.totals, tracking_started_at=self.started_at, measurement_gaps=self.gaps)
