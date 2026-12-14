"""Deterministic checks for Battery Monitor. No UPS, shutdown, or GUI required."""

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("battery_monitor", ROOT / "battery-monitor.py")
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


class Clock:
    value = 1000.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class GuardTest(unittest.TestCase):
    def setUp(self):
        journal = patch.object(monitor, "_journal")
        journal.start()
        self.addCleanup(journal.stop)
        self.clock = Clock()
        self.actions = []
        self.guard = monitor.ShutdownGuard(
            monitor.DEFAULT_CONFIG, perform_shutdown=self.actions.append, clock=self.clock
        )

    def sample(self, **changes):
        data = {"ups_type": "pipower5", "sample_monotonic": self.clock(), "ac_power": False,
                "bat_percent": 8, "ocv_mv": 6900, "shutdown_request": 0}
        data.update(changes)
        self.guard.tick(data)
        self.clock.advance(1)

    def test_missing_voltage_cannot_trigger_percentage_shutdown(self):
        for _ in range(40):
            self.sample(ocv_mv=None)
        self.assertFalse(self.actions)
        for _ in range(31):
            self.sample()
        self.assertEqual(self.actions, [False])

    def test_request_requires_continuous_valid_evidence(self):
        for _ in range(10):
            self.sample(shutdown_request=1, bat_percent=None, ocv_mv=None)
        self.guard.tick(None)
        for _ in range(10):
            self.sample(shutdown_request=1, bat_percent=None, ocv_mv=None)
        self.assertFalse(self.actions)
        self.sample(shutdown_request=2, bat_percent=None, ocv_mv=None)
        self.assertFalse(self.actions)
        for _ in range(10):
            self.sample(shutdown_request=2, bat_percent=None, ocv_mv=None)
        self.assertEqual(self.actions, [False])

    def test_stale_and_unverified_request_ignored_and_ac_clears_warning(self):
        for _ in range(15):
            self.sample(bat_percent=None, shutdown_request=3)
        for _ in range(15):
            self.sample(shutdown_request=1, sample_monotonic=self.clock() - 4)
        for _ in range(30):
            self.sample()
        self.sample(ac_power=True)
        self.sample()
        self.assertFalse(self.actions)

    def test_failed_shutdown_is_reported_and_retried_once(self):
        failure = subprocess.CalledProcessError(1, "shutdown")

        def shutdown(reboot):
            self.actions.append(reboot)
            raise failure

        self.guard._perform_shutdown = shutdown
        for _ in range(75):
            self.sample()
        self.assertEqual(self.actions, [False, False])
        self.assertEqual(self.guard.result, "failed")

    def test_different_reason_cannot_bypass_a_required_voltage(self):
        for _ in range(11):
            self.sample(shutdown_request=1, ac_power=None, ocv_mv=None)
        self.assertFalse(self.actions)


class CapacityTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()

    def reading(self, soc, mv, ma, on_ac, charging):
        result = soc.update(mv, ma, on_ac, charging)
        self.clock.advance(1)
        return result

    def test_legacy_capacity_marks_unknown_and_rescales_without_jumping_soc(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "soc.json"
            path.write_text(json.dumps({"capacity_ah": 7, "q_ah": 3.5, "calibrated": True,
                                        "time": self.clock(), "since_empty_ah": 6}))
            soc = monitor.SocEstimator(state_path=str(path), clock=self.clock, wall_clock=self.clock)
            self.assertEqual(soc.capacity_source, "legacy")
            self.assertIsNone(soc.last_measurement_at)
            self.assertEqual(soc.measurements, 0)
            self.assertIsNone(soc._charge_ah)
            soc.configure_capacity(8, False)
            self.assertEqual(soc.capacity_source, "configured")
            self.assertAlmostEqual(soc.q_ah, 4)
            soc._save_state(force=True)
            stored = json.loads(path.read_text())
            self.assertEqual(stored["legacy_capacity_ah"], 7)
            self.assertEqual(stored["capacity_ah"], 8)

    def test_voltage_curve_interpolates_between_empty_and_full(self):
        soc = monitor.SocEstimator()
        for volts, percent in ((6.70, 0), (6.80, 0), (7.16, 5), (7.26, 7.5),
                               (7.68, 50), (8.22, 90), (8.40, 100), (8.50, 100)):
            with self.subTest(volts=volts):
                self.assertAlmostEqual(soc.ocv_percent(volts), percent)

    def test_bad_schema_two_estimate_reseeds_once_from_bookmac_readings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "soc.json"
            path.write_text(json.dumps({"schema": 2, "capacity_ah": 8,
                                        "q_ah": 0.037454528847, "calibrated": False,
                                        "charged_ah": 3.75368, "discharged_ah": 1.49667,
                                        "charged_wh": 30.29253, "discharged_wh": 11.18202,
                                        "time": self.clock()}))
            soc = monitor.SocEstimator(state_path=str(path), clock=self.clock, wall_clock=self.clock)
            self.assertEqual(self.reading(soc, 8276, 196, True, True), (91, 8231))
            self.assertFalse(soc.calibrated)
            self.assertEqual(soc.measurements, 0)
            self.assertIsNone(soc.last_measurement_at)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["schema"], 3)
            self.assertEqual(saved["charged_ah"], 3.75368)
            self.assertEqual(saved["discharged_ah"], 1.49667)
            self.assertEqual(saved["charged_wh"], 30.29253)
            self.assertEqual(saved["discharged_wh"], 11.18202)

            resumed = monitor.SocEstimator(state_path=str(path), clock=self.clock, wall_clock=self.clock)
            self.assertEqual(self.reading(resumed, 7750, 500, True, True)[0], 91)

    def test_reseed_preserves_learned_capacity_and_measurement_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "soc.json"
            history = {"learned_capacity_ah": 7.5, "accepted_measurements": 2,
                       "last_measurement_at": "2026-12-01T12:00:00Z",
                       "last_full_to_low": {"ah": 7.2, "wh": 52.0}}
            path.write_text(json.dumps(dict(history, schema=2, q_ah=0, capacity_ah=7.5,
                                           calibrated=True, time=self.clock())))
            soc = monitor.SocEstimator(state_path=str(path), clock=self.clock, wall_clock=self.clock)
            self.assertEqual(self.reading(soc, 8276, 196, True, True)[0], 91)
            self.assertEqual(soc.capacity_source, "learned")
            self.assertAlmostEqual(soc.q_ah / soc.capacity_ah, 0.9060666667)
            saved = json.loads(path.read_text())
            self.assertEqual({key: saved[key] for key in history}, history)

    def test_qualified_charge_counts_once(self):
        soc = monitor.SocEstimator(clock=self.clock)
        for _ in range(23):
            self.reading(soc, 6500, -500, False, False)
        self.assertEqual(soc._charge_ah, 0)
        for _ in range(21600):
            self.reading(soc, 7750, 1000, True, True)
        for _ in range(45):
            self.reading(soc, 8400, 0, True, False)
        self.assertEqual(soc.measurements, 1)
        self.assertEqual(soc.capacity_source, "learned")
        self.assertAlmostEqual(soc.learned_ah, 7.364, places=3)
        self.assertAlmostEqual(soc.throughput.totals["charged_ah"], 6, places=3)

    def test_discharge_records_observation_without_changing_capacity(self):
        soc = monitor.SocEstimator(clock=self.clock)
        for _ in range(23):
            self.reading(soc, 8400, 0, True, False)
        for _ in range(3601):
            self.reading(soc, 7500, -1000, False, False)
        soc.record_operating_low()
        self.assertAlmostEqual(soc.last_discharge["ah"], 1)
        self.assertAlmostEqual(soc.last_discharge["wh"], 7.5)
        self.assertEqual(soc.capacity_source, "configured")

    def test_gap_never_invents_charge_or_completes_a_learning_window(self):
        soc = monitor.SocEstimator(clock=self.clock)
        for _ in range(23):
            self.reading(soc, 6500, -500, False, False)
        self.reading(soc, 7700, 1000, True, True)
        self.clock.advance(60)
        self.reading(soc, 7700, 1000, True, True)
        self.assertIsNone(soc._charge_ah)
        self.assertEqual(soc.throughput.totals["charged_ah"], 0)

    def test_time_weighted_runtime_reserve_and_reset_on_external_power(self):
        load = monitor.BatteryLoad()
        for index in range(6):
            self.assertEqual(load.update(index, False, -12), 12 if index == 5 else None)
        self.assertEqual(monitor.runtime_minutes(60, 8, 10, load.power_w), 148)
        self.assertIsNone(load.update(6, True, 3))
        self.assertIsNone(load.update(7, False, -12))


class FakeBus:
    def __init__(self):
        self.words = {0: 12000, 2: 1000, 4: 5000, 6: 1600, 8: 7500, 10: 65536 - 1600}
        self.bytes = {12: 70, 15: 1, 16: 0, 18: 0, 20: 0}

    def read_word_data(self, _address, register):
        return self.words[register]

    def read_byte_data(self, _address, register):
        result = self.bytes[register]
        if result is None:
            raise OSError("missing register")
        return result


class BackendTest(unittest.TestCase):
    def test_valid_zero_and_missing_fields_are_distinct(self):
        backend = monitor.PiPower5Backend()
        backend._bus = FakeBus()
        backend._soc = monitor.SocEstimator()
        data = backend.read_status()
        self.assertTrue(data["telemetry_valid"])
        self.assertEqual(data["battery_current_ma"], -1600)
        self.assertEqual(data["battery_signed_power_w"], -12)
        self.assertFalse(data["is_charging"])
        backend._bus.bytes[18] = None
        backend._bus.bytes[20] = 1
        incomplete = backend.read_status()
        self.assertFalse(incomplete["telemetry_valid"])
        self.assertIsNone(incomplete["is_charging"])
        self.assertIsNone(incomplete["ocv_mv"])
        self.assertEqual(incomplete["shutdown_request"], 1)
        self.assertIs(incomplete["ac_power"], False)

    def test_missing_telemetry_does_not_display_old_runtime(self):
        sample = {"bat_percent": 80, "estimated_runtime_min": 135,
                  "telemetry_valid": True, "sample_monotonic": 200, "ac_power": False}
        with patch.object(monitor.time, "monotonic", return_value=201):
            self.assertIn("2 hr 15 min", monitor.format_status(sample))
        with patch.object(monitor.time, "monotonic", return_value=206):
            self.assertEqual(monitor.format_status(sample), "Battery telemetry unavailable")


class ServiceTest(unittest.TestCase):
    def test_service_status_keeps_bridge_fields_and_accepts_legacy_halt(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = pathlib.Path(tmp) / "battery.conf"
            status = pathlib.Path(tmp) / "status.json"
            config.write_text('shutdown:\n  command: sudo /sbin/shutdown -h now "UPS low battery"\n')
            with patch.multiple(monitor, CONFIG_PATH=str(config), SERVICE_STATUS=str(status), SESSION_DIR=tmp):
                service = monitor.MonitorService()
                self.assertTrue(service.guard.command_supported)
                self.assertFalse(service.guard.reboot)
                self.assertEqual(service.guard.low_request_codes, {1})
                data = dict(ac_power=False, bat_percent=79, sample_monotonic=monitor.time.monotonic(),
                            telemetry_valid=True, output_power_w=7.25, estimated_runtime_min=135,
                            timestamp=1000, shutdown_request=0, is_charging=False)
                service.publish(data)
                self.assertEqual(status.read_bytes(), (pathlib.Path(tmp) / "battery-monitor-status.json").read_bytes())
                saved = json.loads(status.read_text())
                for field in data:
                    self.assertEqual(saved[field], data[field])
                self.assertEqual(saved["monitor_version"], monitor.VERSION)

    def test_pack_alert_requires_sustained_valid_measurements(self):
        alerts = monitor.PackAlerts()
        limits = dict(monitor.DEFAULT_CONFIG["pack_alerts"], max_volts=8.5, confirm_seconds=2)
        high = {"battery_voltage_mv": 8600}
        self.assertFalse(alerts.update(high, limits, 0))
        self.assertFalse(alerts.update({}, limits, 1))
        self.assertFalse(alerts.update(high, limits, 2))
        self.assertFalse(alerts.update(high, limits, 3))
        self.assertEqual(alerts.update(high, limits, 4), ["Pack voltage high"])
        self.assertFalse(alerts.update(high, limits, 5))
        self.assertFalse(alerts.update({}, limits, 6))
        self.assertFalse(alerts.active)


class EfficiencyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = pathlib.Path(tmp.name) / "trace.csv"
        self.cfg = monitor._deep_copy(monitor.DEFAULT_CONFIG)
        self.cfg["trace"]["path"] = str(self.path)
        self.data = dict(telemetry_valid=True, ac_power=True, is_charging=False,
                         bat_percent=80, ocv_mv=8000, shutdown_request=0, vout_volts=5.2)
        self.trace = monitor.PowerTrace(self.cfg)
        self.addCleanup(self.trace._close)

    def test_adaptive_and_urgent(self):
        clock = Clock()
        with patch.object(monitor.time, "monotonic", clock), patch.object(
                self.trace, "_pmic", return_value=("5.2", "0xe0000")) as probe, patch.object(
                self.trace, "_display_off", return_value=True), patch.object(monitor.os, "fsync") as sync:
            for _ in range(20):
                self.trace.record(self.data)
                clock.advance(1)
            self.assertEqual(probe.call_count, 11)
            self.assertEqual(sync.call_count, 12)
            self.assertEqual(len(self.path.read_text().splitlines()), 21)
            self.assertEqual(self.path.read_text().splitlines()[-1].split(",")[12:14], ["", ""])
            for change in (dict(ac_power=False), dict(is_charging=True), dict(shutdown_request=1),
                           dict(telemetry_valid=False), dict(vout_volts=4), dict(bat_percent=5)):
                self.assertFalse(self.trace._stable(dict(self.data, **change)))
                self.trace.record(dict(self.data, **change))
            self.trace.mark("guard")
            self.assertEqual(probe.call_count, 18)
            self.assertEqual(sync.call_count, 19)

    def test_full_diagnostics(self):
        self.cfg["trace"]["adaptive"] = False
        self.trace.update_config(self.cfg)
        with patch.object(self.trace, "_pmic", return_value=("5.2", "0x0")) as probe, patch.object(
                monitor.os, "fsync") as sync:
            for _ in range(12):
                self.trace.record(self.data)
            self.assertEqual((probe.call_count, sync.call_count), (12, 12))

    def test_unrelated_reload_preserves_confirmations(self):
        path = self.path.with_suffix(".conf")
        path.write_text("{}")
        with patch.object(monitor, "CONFIG_PATH", str(path)):
            service = monitor.MonitorService()
            service.guard._request = (1, 100)
            service.guard._low_since = 100
            service.config_stamp = None
            path.write_text("trace: {adaptive: false}")
            service.reload_config()
            self.assertEqual(service.guard._request, (1, 100))
            self.assertEqual(service.guard._low_since, 100)
            service.config_stamp = None
            path.write_text("shutdown: {low_percent: 8}")
            service.reload_config()
            self.assertIsNone(service.guard._request)
            self.assertIsNone(service.guard._low_since)


if __name__ == "__main__":
    unittest.main()
