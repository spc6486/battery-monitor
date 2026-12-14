# Installing Battery Monitor

Use the Raspberry Pi desktop account that will run the monitor and own its
[configuration and history](../README.md#file-locations). The installer needs
sudo access and an internet connection for apt. It stops if the service is
already enabled for another account.

## Before installing

- **SunFounder PiPower 5 (I2C)** — Enable I2C in Raspberry Pi Configuration
  or `sudo raspi-config` and check that `/dev/i2c-1` exists before installing.
  The installer checks bus 1 at address `0x5c`. If it detects the board or
  finds a saved PiPower 5 selection, it skips UART and serial console changes.
  If neither check succeeds, it proceeds with serial setup.
- **MakerFocus UPSPack V3/V3P (UART)** — The installer frees the serial
  console for the UPS. On Pi 5 it enables UART0 on GPIO14/15. Pi 4 and
  Pi 400 need no additional overlay. On Pi 3 and Zero 2 W it disables
  Bluetooth to free the PL011 UART. Plan for a reboot after UART changes.

## Install

From the root of a complete checkout or extracted source archive, run

```bash
./install.sh
```

Follow the prompts and reboot if requested. On Pi 5, review the
[power cutoff settings](../README.md#power-cutoff-on-shutdown-raspberry-pi-5)
before enabling the optional bootloader change.

### System packages

The installer uses apt to install the following packages for the system Python.

```text
python3-gi python3-serial python3-yaml python3-smbus2 i2c-tools
gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1
libayatana-appindicator3-1 libnotify-bin
```

### Service and desktop

The installer copies the application to `/opt/battery-monitor/`, installs
the `battery-monitor` launcher and enables `battery-monitor@<user>.service`.
The service reads the UPS and handles shutdown protection from boot. The
tray starts at desktop login. The tray and CLI read the service snapshot
in `/run/battery-monitor/status.json`.

The installer adds the account to the available `i2c` and `dialout` groups.
It grants limited passwordless access to halt, reboot and the bootloader
helper. It also disables the vendor PiPower 5 service and autostart entries
to avoid duplicate monitoring.

For PiPower 5 the installer records `BATTERY_MONITOR_BACKEND=pipower5` in
`/etc/battery-monitor/backend.env`. The service reads this optional file
at startup. User settings live in `/etc/battery-monitor/battery.conf`.

## Updating

Use the same account as the original installation. From your Git checkout,
run `git status --short` and save any local changes before updating. For a
clean checkout on `main`, run

```bash
git pull --ff-only origin main && ./install.sh
```

For an archive install, extract the complete new source into a separate
directory and run `./install.sh` there. The installer stops the old service,
replaces the application files, preserves the YAML configuration and starts
the service again. Log back into the desktop to start the updated tray.

Keep `~/.local/state/battery-monitor/soc.json`. The
[2.3.2 migration](../README.md#upgrading-to-232) corrects the PiPower 5
charge estimate once while retaining capacity history and energy totals.

Version 2.4.0 defaults to [adaptive trace diagnostics](../README.md#power-trace-flight-recorder)
even when the previous configuration omitted the new trace keys. For full
diagnostic sampling and per-row synchronization, set `adaptive: false` in
the `trace` section. Review [display compatibility](../README.md#display-compatibility)
before reusing a configuration with another display controller.

## Verify the installation

Run these commands as the installation account on the Pi.

```bash
cat /opt/battery-monitor/VERSION
systemctl is-active "battery-monitor@$(id -un).service"
battery-monitor --status
```

For 2.4.0, expect `2.4.0`, `active` and a current reading once telemetry
arrives. Use `battery-monitor --cli` to follow changes. The percentage
depends on the battery and load.

## Troubleshooting

### No current reading

Check the service log first.

```bash
journalctl -b -u "battery-monitor@$(id -un).service" -n 50 --no-pager
```

**PiPower 5** — Check the I2C device, group membership and saved backend.

```bash
ls -l /dev/i2c-1
id -nG
cat /etc/battery-monitor/backend.env
```

If the device is missing, check I2C enablement and reboot if prompted.
If the backend selection is missing, check the board connection and rerun
the installer once I2C is available. For a persistent 0% reading, check
voltage and current in **Diagnostics** and verify the installed version
before considering a battery reset.

**Serial UPS** — Check the port configured in `battery.conf` (default
`/dev/ttyAMA0`), membership in `dialout` and whether another program has
the port open.

```bash
ls -l /dev/ttyAMA0
id -nG
sudo fuser -v /dev/ttyAMA0
```

Battery Monitor itself may appear in the output. If another service owns
the port, identify it before making changes. Reboot after UART changes
and log in again after group changes.

### No tray icon

Check the service with `battery-monitor --status`. If readings are current,
check that the panel has a system tray widget and log out and back in.
Open settings directly with `battery-monitor --preferences`.

## Uninstall

```bash
sudo /opt/battery-monitor/install.sh --uninstall
```

The uninstaller removes the service, backend selection, application,
launcher, desktop entries and sudoers rule. It prompts about removing
the YAML configuration. Battery history and UART boot settings remain.
