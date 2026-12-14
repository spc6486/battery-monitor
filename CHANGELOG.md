# Changelog

## 2.4.0

- Reduce diagnostic subprocesses and disk syncs on stable AC. Keep one-second
  battery polling, status publication, shutdown decisions and battery state checkpoints.
- Serialize both status snapshots once. Avoid redundant tray updates.
- Preserve pending shutdown confirmation across unrelated configuration reloads.
- Isolate the compatibility status file in tests. Cover AC batching, urgent
  transitions, full diagnostics and shutdown timer persistence.

## 2.3.2

- Fix the PiPower 5 voltage-to-charge lookup, which could report 0% below
  full voltage. Recalculate the saved charge estimate once from live
  telemetry while preserving capacity measurements and energy totals.

## 2.3.1

- Open Battery Monitor Settings taller on displays with room for the Protection
  controls. Limit the initial height to the monitor work area and keep scrolling
  available for smaller displays and longer diagnostics.

## 2.3.0

- Native GTK Preferences window shared by the desktop menu and tray, with live status,
  staged changes, and dedicated Battery, Protection, Power Saver, and Diagnostics tabs.
- Boot-started monitoring service owns the UPS, state, and shutdown guard. The tray and
  CLI consume shared snapshots. The session status JSON remains available to integrations.
- Missing readings stay unknown. Shutdown confirmations use fresh, continuous evidence;
  command failure is reported and retried once while the reason remains valid.
- Runtime uses recent battery-side draw and an advisory operating reserve. Configured
  and learned capacity are distinct, with provenance and accepted-measurement history.
- Persistent observed Ah/Wh, trace export, reset after pack replacement, and recorded
  full-to-normal-low discharge observations for field validation.

## 2.2.2

- **Fix:** the coulomb counter discarded its saved state on every restart.
  The timestamp in `soc.json` was written but never read back, so the
  counter always restarted from the pack voltage. It now continues the
  saved count when the gap is short (`pipower5.soc_resume_gap_seconds`,
  default 600 s) and re-seeds from voltage only after a longer one, when
  the machine may have been off while the UPS carried on charging.

## 2.2.1

- **Fix (safety):** the low-percentage shutdown path could fire on an
  uncalibrated coulomb counter. A fresh install starts the counter from the
  pack voltage, which reads far below the true charge until the first full
  charge; with the 10 % threshold that would have shut the machine down
  shortly after switching to battery. The percentage path now also requires
  the load-corrected pack voltage to be at or below `shutdown.low_volts`
  (default 7.00 V); a disagreement is logged instead of acted on. The UPS's
  own LOW_VOLTAGE request remains the hardware backstop, unchanged.
- The counter records whether it has seen an anchor (`calibrated` in
  soc.json, `soc_calibrated` in the status file); Settings shows "gauge not
  yet calibrated" until then.
- Fix: a shutdown could be issued repeatedly while a UPS request was still
  active (the percentage hysteresis cleared the trip). The trip now holds
  while the request is present, and the percentage/voltage disagreement is
  logged at most once every ten minutes.

## 2.2.0

- **Honest state of charge (PiPower 5):** the UPS's own percentage is a
  straight line from 6.0 V to 8.4 V, uncompensated for load — it read 24 %
  at the moment the UPS issued its LOW_VOLTAGE shutdown request and 45 %
  thirty seconds later on the charger. `bat_percent` is now computed by
  coulomb counting the reported battery current, anchored at 0 % (the
  LOW_VOLTAGE request, or a load-corrected 6.80 V) and 100 % (charge
  complete at 8.40 V), with the pack's real capacity learned from full
  cycles and kept in `~/.local/state/battery-monitor/soc.json`. The raw UPS
  figure is still published as `ups_percent`; the load-corrected voltage as
  `ocv_mv`. Runtime uses the learned capacity. Config: `pipower5.soc_*`,
  `internal_resistance_ohm`, `empty_volts`, `full_volts`.
- **Full power-off on shutdown (Pi 5):** the PiPower 5 cuts its output when
  the Pi's 3.3 V rail drops, which a Pi 5 only does with
  `POWER_OFF_ON_HALT=1` in its bootloader. `install.sh` now offers to set
  it, and the Settings window shows the state with an Enable button
  (`power-off-on-halt.sh`, allowed through sudoers).
- Trace: `ups_pct`, `ocv_mv` and `temp_c` (SoC temperature) columns; files
  with an older header are rotated out. Shutdown-request codes are named
  in log and trace events (LOW_BATTERY, BUTTON, LOW_VOLTAGE).

## 2.1.1

- Fix: script reported version 2.0.0 (constant not bumped in 2.1.0).

## 2.1.0

- **Power trace (flight recorder):** one CSV line per second (configurable)
  with the UPS readings — battery voltage/current, output voltage/current,
  input, percentage, charging, shutdown request — plus the Pi 5 PMIC's own
  5 V input voltage (`vcgencmd pmic_read_adc` EXT5V_V) and `get_throttled`
  flags. Each line is fsync'd so the seconds before a sudden power loss are
  on disk afterwards; rotated at 8 MB, 3 files kept. Shutdown-guard events
  (request seen, cleared, shutdown) are written as marker lines. Default
  `~/.local/state/battery-monitor/trace.csv`; `trace:` section in the config.

- **Fix:** the PiPower 5 `shutdown_request` register was honoured on a
  single reading, with no confirmation and no check for external power.
  The UPS derives that request from its own voltage-based percentage,
  which sags under load transients (a backlight step at 20-30 % charge
  was enough), so the Pi shut down cleanly with hours of runtime left.
  The request now has to persist for `request_confirm_seconds` (default
  10 s) on battery power before the shutdown command runs; a request that
  clears is logged and ignored.
- Shutdown decisions are logged to the system journal (`logger -t
  battery-monitor`) as well as stderr, so the reason survives the reboot.

## 2.0.0

- **Dual UPS support:** auto-detects SunFounder PiPower 5 (I2C) or MakerFocus V3/V3P (UART)
- Backend abstraction: `UPSBackend` base class with `V3PBackend` and `PiPower5Backend`
- PiPower 5 provides: input/output/battery voltage and current, power draw,
  charge state, and estimated runtime
- Predictive runtime estimation (PiPower 5 only, rolling 30-sample power average)
- PiPower 5 `shutdown_request` register honored immediately
- Settings window adapts to show backend-specific information
- CLI shows UPS type, connection info, and PiPower 5 power/runtime data
- Status file extended with PiPower 5 fields (V3P fields remain for backward compat)
- Installer adds `smbus2` dependency (apt with pip fallback)
- Battery capacity (Wh) configurable for runtime estimation accuracy
- UPS settings tab: battery capacity (PiPower 5) or serial port (V3P)
- PiPower 5 hardware info display: firmware, shutdown %, charge current
- Installer removes wf-panel-pi `batt` widget (shows 0% with PiPower 5)
- Installer suppresses pipower5.service (re-enabled on uninstall)
- Refresh rate change includes safety revert (auto-recovers if display goes dark)

## 1.1.1

- Refresh rate is now persistent — set once at startup and on Apply, no toggling
  on AC↔battery transitions (eliminates screen flash on power state changes)
- Refresh rate display updates live in the settings window
- Display section separated from CPU Frequency in Power Saver tab

## 1.1.0

- Refresh rate switching: drops HDMI from 60Hz to 30Hz (~0.3–0.5W saved)
- Wi-Fi disable on battery via rfkill (~0.1–0.3W saved)
- Installer prompts to enable extended CPU frequency range (arm_freq_min=600)
- Live CPU frequency display in Power Saver tab (updates every second)
- Current refresh rate shown in Display section of Power Saver tab
- CPU frequency and refresh rate included in status file for external tools

## 1.0.3

- CLI mode falls back to status file when serial port is held by tray app
- Added "Reboot instead of shutdown" checkbox for auto-restart on AC return
- CLI shows helpful error when neither serial nor status file is available

## 1.0.2

- Unified Settings and Power Saver into single tabbed window
  (matches kiosk-manager UI pattern)
- Added Uninstall option to tray menu (with confirmation dialog)
- Window uses Gtk.Window with Notebook tabs instead of separate Dialogs
- Header shows version, battery status, and serial port status
- Bottom bar with Close + Apply buttons

## 1.0.1

- Added status file (`$XDG_RUNTIME_DIR/battery-monitor-status.json`) for
  external tool integration
- Fixed `AyatanaAppIndicator3.Indicator.set_icon` deprecation warning
- Removed screen blanking from Power Saver (compositor-dependent, better
  handled by Pi OS's built-in screen blanking settings)
- Split Settings and Power Saver into separate dialogs

## 1.0.0 — Initial Release

- System tray indicator with standard battery icons (charging/discharging/full/low)
- UPS serial reader for MakerFocus UPSPack V3/V3P (9600 8N1 UART)
- Auto-shutdown with configurable threshold and hysteresis
- Low battery desktop notification (configurable warning level)
- Settings dialog: UPS info, shutdown thresholds, notification settings
- Power Saver dialog:
  - CPU governor switching on battery (ondemand ↔ powersave)
  - Dynamic CPU frequency capping (separate AC/battery maximums)
  - Bluetooth disable on battery (via rfkill)
- CLI mode for headless/SSH monitoring (`battery-monitor --cli`)
- Optional MQTT publishing (disabled by default)
- FHS-compliant install: `/opt/battery-monitor/`, `/etc/battery-monitor/`
- Pi model auto-detection for UART configuration (Pi 3/4/5)
- Old `~/ups-v3p` install migration/cleanup built into installer
- Uninstaller with interactive config cleanup
