# Battery Monitor

**Version 2.4.0** · [Release notes](CHANGELOG.md)

Battery monitoring, orderly shutdown, and GTK preferences for Raspberry Pi.
The boot service owns sampling and protection. The tray, preferences window,
and command line read its status.

## Features

- **PiPower 5 support** with single-register I2C telemetry
- **Tray icon** with standard battery icons (charging/discharging/full/low)
- **Auto-shutdown** with configurable threshold and hysteresis
- **Low battery notification** at configurable warning level
- **Native GTK preferences** with live readings, staged edits, and desktop menu access
- **CLI mode** for headless/SSH monitoring
- **Power saver** — configure CPU and radio policies for AC and battery use
- **Dynamic CPU capping** — set separate max CPU frequencies for AC and battery
- **Optional 30 Hz preview** for compatible HDMI controllers. See [display compatibility](#display-compatibility).
- **Live CPU monitoring** — real-time frequency display in the settings window
- **Predictive runtime** — estimated remaining runtime (PiPower 5 only)
- **Optional MQTT** publishing (disabled by default)
- **One boot service** for sampling and protection, with an optional desktop session indicator
- **Capacity history** and observed charge/discharge Ah and Wh (PiPower 5)

## Compatibility

### Supported UPS Hardware

| UPS | Connection | Data Available |
|-----|-----------|----------------|
| SunFounder PiPower 5 | I2C (GPIO2/3, addr 0x5C) | Voltage, current, power (in/out/bat), SOC%, runtime est. |
| Serial UPS | UART (9600 8N1) | SOC%, AC status, output voltage |

The installer selects PiPower 5 when it reads the PiPower 5 board ID. Subsequent reconnects use the same backend.

### Raspberry Pi

| Model | Status | Notes |
|-------|--------|-------|
| Pi 5 | Tested | UART setup skipped when PiPower 5 is detected |
| Pi 4 / Pi 400 | Supported | PL011 available on GPIO14/15 |
| Pi 3 / Zero 2 W | Supported | Serial installations may use a Bluetooth overlay change |
| Pi Zero / Pi 2 / older | Untested | May need manual UART configuration |

### Operating System

Requires Raspberry Pi OS Bookworm or later. The desktop tray and preferences window require GTK. The monitoring service runs without a desktop login.

## Install

See the [installation guide](docs/install.md) for I2C and UART setup,
[upgrade instructions](docs/install.md#updating), and service checks.

```bash
tar xzf battery-monitor.tar.gz
cd battery-monitor
./install.sh
```

Run the installer from the account that uses the desktop and owns the existing Battery Monitor state.
The installer preserves the existing YAML configuration, installs the desktop entries, and enables
`battery-monitor@<user>.service`. It grants the service account access to the UPS and permits
only the documented halt, reboot, and bootloader helper actions through its sudoers rule.

## Usage

Open **Preferences → Battery Monitor** or choose **Battery Settings…** from the tray. Both routes
open the same native settings window. The tray starts on login and shows battery percentage,
power state, and estimated time to shutdown when fresh readings support it.

| Tab | Contents |
| --- | --- |
| Battery | Live charge and runtime, expected capacity, learned-capacity control, active capacity source, accepted measurements and date |
| Protection | Warning and shutdown controls, guard status, Pi bootloader setting, and physical HAT cutoff verification status |
| Power Saver | CPU, radio, and display refresh controls |
| Diagnostics | Raw readings, pack alerts, charge/discharge totals, recent events, trace export, and a confirmed reset after pack replacement |

**Apply** validates and saves pending edits. **Cancel** closes the window and discards pending edits.
Live readings continue while settings are open. The desktop launcher accepts `--preferences`,
`--status` prints one status line, and `--cli` follows status over time.

## Uninstall

```bash
sudo /opt/battery-monitor/install.sh --uninstall
```

This stops and removes the monitoring service, launcher, autostart, and sudoers rule.
The installer offers to preserve or remove the configuration. Battery history is preserved.

## Configuration

Config file: `/etc/battery-monitor/battery.conf`

```yaml
serial:
  port: /dev/ttyAMA0
  baud: 9600
  timeout_s: 2

shutdown:
  enable: true
  low_percent: 10        # Shutdown below this % (on battery only)
  confirm_seconds: 30    # Must stay below for this long
  clear_percent: 25      # Rearm command retries once charge has recovered
  request_confirm_seconds: 10
  low_request_codes: [1] # SunFounder documents 1 as low battery
  low_volts: 7.00        # PiPower 5 percentage path also requires load-corrected voltage
  command: sudo /sbin/shutdown -h now

notifications:
  enable: true
  warn_percent: 20       # Desktop notification at this %

power_saver:
  cpu_governor: false    # Switch governor on battery
  governor_ac: ondemand
  governor_battery: powersave
  max_freq_ac: 0         # CPU max kHz on AC (0 = hardware max)
  max_freq_battery: 0    # CPU max kHz on battery (0 = hardware max)
  disable_bluetooth: false  # rfkill bluetooth on battery
  disable_wifi: false       # rfkill wifi on battery
  reduce_refresh_rate: false # HDMI 60→30 Hz

pipower5:
  battery_capacity_wh: 59.2  # Expected battery-side capacity
  use_learned_capacity: true
  soc_from_voltage: true     # Coulomb-counted charge with voltage anchors
  internal_resistance_ohm: 0.23  # Pack resistance for load correction
  empty_volts: 6.80          # Load-corrected pack voltage at 0 %
  full_volts: 8.40           # ... at 100 %
  soc_smoothing_samples: 20
  soc_resume_gap_seconds: 600  # Longer gaps restart the count from voltage

pack_alerts:
  min_volts: null
  max_volts: null
  max_charge_amps: null
  max_discharge_amps: null
  confirm_seconds: 10

trace:
  enable: true               # Power flight recorder (see below)
  interval_s: 1
  adaptive: true
  sync_seconds_ac: 5
  path: ~/.local/state/battery-monitor/trace.csv
  max_mb: 8                  # Rotate at this size
  keep: 3                    # Rotated files to keep

mqtt:
  enable: false          # Set true to publish to MQTT
  host: 127.0.0.1
  port: 1883
  topic: raspberrypi/ups/status
  client_id: rp5-ups
```

The service reloads settings after a successful save. Invalid live edits leave the last valid
configuration active. Existing standard Halt and Reboot settings carry forward. Choose one of those
actions in Protection if an older configuration used a custom shutdown command.

Leave optional pack limits unset until they have been verified for the installed battery and HAT.
Those limits trigger alerts after sustained readings. They do not control automatic shutdown.
The documented hardware button request is distinct from a low-battery request. Enable any
additional low-battery request code only after confirming it on the installed HAT firmware.

### Power trace (flight recorder)

Battery Monitor 2.4.0 keeps the one-second UPS, charge estimation, shutdown
and status updates independent of the trace worker. Both status files receive
the same serialized snapshot. The tray only updates changed labels and icons.

With tracing enabled the default writes a row for each sample. After ten
seconds of healthy AC operation with charging inactive, adaptive mode probes
`vcgencmd pmic_read_adc EXT5V_V` and `get_throttled` about every five seconds
(ten with HDMI disabled). Empty PMIC and throttling fields indicate no reading.
Brief rail transients between probes can be missed. Temperature and UPS
readings remain in each row. Battery operation, charging, low or missing
readings, alerts and shutdown requests bypass this optimization.

On stable AC, the trace worker requests a disk sync about every five seconds.
Unexpected power loss can cost the latest unsynced diagnostic records. Events
and power transitions trigger immediate writes and syncs. Set
`trace.sync_seconds_ac: 0` for per-row sync or `trace.adaptive: false` for
both per-row sync and full diagnostic sampling. The durable battery learning
checkpoints retain their original cadence.

Columns:

```
time,event,ac,pct,bat_mv,bat_ma,out_mv,out_ma,in_mv,in_ma,charging,shutdown_req,pmic_5v,throttled,ups_pct,ocv_mv,temp_c
```

Shutdown-guard decisions appear as `event` lines. To read the end of the
trace after an unexpected shutdown:

```bash
tail -n 40 ~/.local/state/battery-monitor/trace.csv
```

A hard power loss shows `bat_mv` or `pmic_5v` collapsing with no event
line; an orderly shutdown request is marked with its reason and outcome. At one line per
second the file grows about 6 MB/day; rotation keeps disk use bounded.

### Charge estimation and runtime (PiPower 5)

The monitor integrates signed battery current and uses sustained voltage-based anchors to correct charge.
It displays the UPS's raw percentage in the status data separately. The runtime estimate divides
estimated usable battery-side energy by smoothed battery-side discharge power. An advisory reserve
is deducted for the configured operating low point. Estimates are withheld while readings are
unavailable or the discharge load has yet to settle. The reserve is an approximation and has no
effect on shutdown decisions.

Expected capacity stays in the configuration file. Accepted empty-to-full measurements can refine
a separate learned value. A different capacity inherited from an older state file is labeled
**Source unknown** until a qualifying measurement replaces it. Full-to-normal-low observations
are recorded for validation. Partial discharge contributes to throughput history without updating
capacity. Gaps in telemetry break learning windows and are excluded from observed totals.

#### Upgrading to 2.3.2

Earlier versions could show 0% on a charging PiPower 5 because the voltage
table ran in the opposite direction to the lookup. Version 2.3.2 sorts
the voltage points from low to high before interpolating between them.

Keep the existing `soc.json`. When the monitor loads schema 2, it recalculates
charge from the first valid load-corrected voltage reading. The percentage
may jump even if the battery voltage barely changes. The monitor saves the
result as schema 3 so subsequent starts skip this migration. Learned capacity,
measurement history and cumulative charge and discharge totals (Ah and Wh)
are preserved. No manual reset is needed.

### Power cutoff on shutdown (Raspberry Pi 5)

The Protection tab shows the Pi bootloader's power-off-on-halt setting. The wiring and HAT
configuration determine whether Linux halt actually removes HAT output. Verify the physical
shutdown-sense connection and output behavior on an orderly halt. The software does not report
that the HAT has disconnected output based on the EEPROM setting alone.

## File Locations

| Path | Contents |
|------|----------|
| `/opt/battery-monitor/` | Application files |
| `/usr/local/bin/battery-monitor` | Launcher script |
| `/usr/share/applications/battery-monitor.desktop` | Menu entry |
| `/etc/xdg/autostart/battery-monitor.desktop` | Login autostart |
| `/etc/sudoers.d/battery-monitor` | Limited shutdown and bootloader permissions |
| `/etc/systemd/system/battery-monitor@.service` | Boot-started monitoring service |
| `/etc/battery-monitor/backend.env` | Optional service backend selection for PiPower 5 |
| `/run/battery-monitor/status.json` | Latest service snapshot |
| `/etc/battery-monitor/battery.conf` | Configuration |
| `$XDG_RUNTIME_DIR/battery-monitor-status.json` | Live UPS status (for external tools) |
| `~/.local/state/battery-monitor/trace.csv` | Power trace (flight recorder), rotated |
| `~/.local/state/battery-monitor/soc.json` | Coulomb-counter state and learned capacity |
| `/opt/battery-monitor/power-off-on-halt.sh` | Pi 5 bootloader POWER_OFF_ON_HALT helper (via sudo) |

## Display compatibility

Leave `power_saver.reduce_refresh_rate` off unless you have tested the installed
display and controller together. BookMac revisions use different controllers,
and two boards can report the same generic HDMI description. A successful mode
request does not establish picture quality, wake reliability or controller
temperature.

Use the Power Saver preview while you can see the panel. Confirm only if the
picture is stable. The preview attempts to restore the previous mode after
12 seconds without confirmation. Check sleep and wake as well. Disable this
option before swapping a controller or moving a system image to another unit.
Do not transfer a saved display confirmation between units.

The tray can reapply a confirmed 30 Hz mode at startup when the display
description matches, including on AC. Version 2.4.0 does not switch refresh
rates when an emulator starts or exits. Disabling the option requests 60 Hz.

## CPU policies

The tray applies CPU and radio settings on recognized power-source changes.
The boot service continues battery monitoring and shutdown protection without
the tray. On systems using the generic Linux `powersave` governor the CPU may
stay at its minimum frequency under load. For responsive emulation, test a
dynamic governor such as `ondemand` before imposing a frequency cap. Firmware
frequency limits still apply on both AC and battery.

## Running the tests

From the repository root, use the system Python with the GTK dependencies
listed in the [installation guide](docs/install.md#system-packages).

```bash
/usr/bin/python3 -B -m unittest discover -s tests -v
```

The tests run without a UPS or desktop session. They simulate shutdown requests
and direct both status files to temporary storage. Check
for a final `OK`. The PiPower 5 regression test starts with a near-empty
saved estimate and verifies that 8.276 V at +196 mA produces 91% while
charging. It also checks that restarting preserves the corrected estimate.

## License

MIT — see LICENSE file.
