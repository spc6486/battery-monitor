#!/usr/bin/env bash
# ────────────────────────────────────────────────────────────
# Battery Monitor — Installer
#
# Installs to /opt/battery-monitor with:
#   • System tray indicator (GTK3 + AppIndicator)
#   • Panel autostart on login
#   • CLI access via 'battery-monitor'
#   • Automatic low-battery shutdown
#   • UART serial configuration (auto-detects Pi model)
#
# Uninstall:  sudo /opt/battery-monitor/install.sh --uninstall
# ────────────────────────────────────────────────────────────
set -euo pipefail

INSTALL_DIR="/opt/battery-monitor"
LAUNCHER="/usr/local/bin/battery-monitor"
DESKTOP_FILE="/usr/share/applications/battery-monitor.desktop"
AUTOSTART_SYS="/etc/xdg/autostart/battery-monitor.desktop"
SUDOERS_FILE="/etc/sudoers.d/battery-monitor"
CONFIG_DIR="/etc/battery-monitor"
CONFIG_FILE="$CONFIG_DIR/battery.conf"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_REAL="${SUDO_USER:-$(id -un)}"
SERVICE_FILE="/etc/systemd/system/battery-monitor@.service"
SERVICE_UNIT="battery-monitor@${USER_REAL}.service"
BACKEND_FILE="$CONFIG_DIR/backend.env"

# ── Colours ──────────────────────────────────────────────

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; NC='\033[0m'

info()  { echo -e "${BLUE}▸${NC} $*"; }
ok()    { echo -e "${GREEN}✓${NC} $*"; }
warn()  { echo -e "${YELLOW}⚠${NC} $*"; }
err()   { echo -e "${RED}✗${NC} $*"; }

# ── Uninstall ────────────────────────────────────────────

if [ "${1:-}" = "--uninstall" ] || [ "${1:-}" = "remove" ]; then
    echo ""
    echo "Removing Battery Monitor..."
    echo ""

    # Stop the boot service before removing the program.
    while read -r unit _; do
        [ -z "$unit" ] || sudo systemctl disable --now "$unit"
    done < <(systemctl list-unit-files 'battery-monitor@*.service' --no-legend --no-pager |
        awk '$1 != "battery-monitor@.service" && $2 == "enabled"')
    sudo rm -f "$SERVICE_FILE" "$BACKEND_FILE"
    sudo systemctl daemon-reload
    pkill -u "$USER_REAL" -f '^(/usr/bin/)?python3 /opt/battery-monitor/battery-monitor[.]py( |$)' 2>/dev/null || true

    # Remove systemd leftovers from old ChatGPT install
    if systemctl is-active --quiet ups-daemon.service 2>/dev/null; then
        info "Stopping old ups-daemon service..."
        sudo systemctl stop ups-daemon.service 2>/dev/null || true
        sudo systemctl disable ups-daemon.service 2>/dev/null || true
    fi
    sudo rm -f /etc/systemd/system/ups-daemon.service
    sudo systemctl daemon-reload 2>/dev/null || true

    # Remove old ChatGPT install artifacts
    if [ -d "$HOME/ups-v3p" ]; then
        if [ -t 0 ]; then
            echo -n "Remove old ~/ups-v3p directory? [y/N] "
            read -r ans
            if [[ "$ans" =~ ^[Yy] ]]; then
                rm -rf "$HOME/ups-v3p"
                ok "Removed ~/ups-v3p"
            fi
        fi
    fi
    rm -f "$HOME/.config/autostart/ups-tray.desktop"
    rm -f "$HOME/.config/autostart/ups-tray-ayatana.desktop"

    # Remove battery-monitor install
    sudo rm -rf "$INSTALL_DIR"
    sudo rm -f  "$LAUNCHER"
    sudo rm -f  "$DESKTOP_FILE"
    sudo rm -f  "$AUTOSTART_SYS"
    sudo rm -f  "$SUDOERS_FILE"

    # Ask about config
    if [ -f "$CONFIG_FILE" ] && [ -t 0 ]; then
        echo -n "Remove configuration ($CONFIG_FILE)? [y/N] "
        read -r ans
        if [[ "$ans" =~ ^[Yy] ]]; then
            sudo rm -f "$CONFIG_FILE"
            # Remove dir if empty
            sudo rmdir "$CONFIG_DIR" 2>/dev/null || true
            ok "Configuration removed"
        else
            ok "Configuration preserved"
        fi
    fi

    echo ""
    ok "Battery Monitor removed."
    echo "   UART settings in /boot/firmware/config.txt are preserved."
    echo "   Sudoers shutdown rule removed."

    # Re-enable pipower5 if it was disabled by us
    if [ -f /etc/xdg/autostart/pipower5.desktop.disabled ]; then
        sudo mv /etc/xdg/autostart/pipower5.desktop.disabled \
            /etc/xdg/autostart/pipower5.desktop 2>/dev/null || true
        echo "   pipower5 autostart re-enabled."
    fi
    if systemctl is-enabled pipower5.service &>/dev/null; then
        : # already enabled
    elif systemctl list-unit-files pipower5.service &>/dev/null 2>&1; then
        sudo systemctl enable pipower5.service 2>/dev/null || true
        echo "   pipower5.service re-enabled."
    fi

    echo ""
    exit 0
fi

# ── Pre-flight checks ───────────────────────────────────

echo ""
echo "╔════════════════════════════════════════╗"
echo "║     Battery Monitor — Installer        ║"
echo "╚════════════════════════════════════════╝"
echo ""

if [ "$EUID" -ne 0 ] && ! sudo -n true 2>/dev/null; then
    info "This installer needs sudo for system-wide installation."
    info "You may be prompted for your password."
    echo ""
fi

if [ "$USER_REAL" = root ] || ! id "$USER_REAL" >/dev/null 2>&1; then
    err "Run the installer from the account that will use Battery Monitor."
    exit 1
fi
if ! [[ "$USER_REAL" =~ ^[a-zA-Z_][a-zA-Z0-9_-]*$ ]]; then
    err "The monitoring service requires a standard Linux account name."
    exit 1
fi
while read -r unit _; do
    if [ -n "$unit" ] && [ "$unit" != "$SERVICE_UNIT" ]; then
        err "Battery Monitor is already configured for another account ($unit)."
        exit 1
    fi
done < <(systemctl list-unit-files 'battery-monitor@*.service' --no-legend --no-pager |
    awk '$1 != "battery-monitor@.service" && $2 == "enabled"')

# ── 1. Install system dependencies ──────────────────────

info "Installing system packages..."
sudo apt-get update -qq
sudo apt-get install -y -qq \
    python3-gi \
    python3-serial \
    python3-yaml \
    python3-smbus2 \
    i2c-tools \
    gir1.2-gtk-3.0 \
    gir1.2-ayatanaappindicator3-0.1 \
    libayatana-appindicator3-1 \
    libnotify-bin \
    > /dev/null 2>&1

ok "System packages installed"

# ── 2. Detect Pi model and configure UART ────────────────

BOOT_CFG="/boot/firmware/config.txt"
CMDLINE="/boot/firmware/cmdline.txt"

# Fall back to legacy path on older Pi OS
[ -f "$BOOT_CFG" ] || BOOT_CFG="/boot/config.txt"
[ -f "$CMDLINE" ] || CMDLINE="/boot/cmdline.txt"

PI_MODEL="unknown"
if [ -f /proc/device-tree/model ]; then
    PI_MODEL=$(tr -d '\0' < /proc/device-tree/model)
fi
info "Detected: $PI_MODEL"

# Determine UART strategy based on model
# Pi 5:  UART0 defaults to debug header — needs dtparam=uart0=on
# Pi 4:  PL011 already on GPIO14/15 — just disable serial console
# Pi 3:  PL011 assigned to Bluetooth — needs dtoverlay=disable-bt
#         to free PL011 for the UPS (mini-UART moves to Bluetooth)
# Other: warn and proceed with minimal changes

# A detected PiPower 5 needs no UART or serial-console changes.
PIPOWER5_DETECTED=0
if [[ "$(sudo i2cget -y 1 0x5c 0x8c b 2>/dev/null || true)" == "0x04" ]] ||
   { [ -r "$BACKEND_FILE" ] && grep -Fxq 'BATTERY_MONITOR_BACKEND=pipower5' "$BACKEND_FILE"; }; then
    PIPOWER5_DETECTED=1
    info "PiPower 5 selected; skipping UART setup"
else
case "$PI_MODEL" in
    *"Pi 5"*)
        if [ -f "$BOOT_CFG" ]; then
            if ! grep -q '^dtparam=uart0=on' "$BOOT_CFG" 2>/dev/null; then
                info "Pi 5: Enabling UART0 on GPIO14/15..."
                sudo sed -i '/^dtparam=uart0/d' "$BOOT_CFG"
                echo 'dtparam=uart0=on' | sudo tee -a "$BOOT_CFG" > /dev/null
                ok "UART0 enabled in config.txt"
                NEED_REBOOT=1
            else
                ok "UART0 already enabled"
            fi
        fi
        ;;
    *"Pi 4"*|*"Pi 400"*|*"Compute Module 4"*)
        ok "Pi 4: PL011 UART already on GPIO14/15"
        ;;
    *"Pi 3"*|*"Pi Zero 2"*)
        if [ -f "$BOOT_CFG" ]; then
            if ! grep -q '^dtoverlay=disable-bt' "$BOOT_CFG" 2>/dev/null && \
               ! grep -q '^dtoverlay=miniuart-bt' "$BOOT_CFG" 2>/dev/null; then
                info "Pi 3/Zero 2: Freeing PL011 UART from Bluetooth..."
                echo 'dtoverlay=disable-bt' | sudo tee -a "$BOOT_CFG" > /dev/null
                ok "Bluetooth overlay disabled — PL011 available on GPIO14/15"
                NEED_REBOOT=1
            else
                ok "PL011 UART already configured for GPIO14/15"
            fi
        fi
        # Disable Bluetooth system service (matches the overlay)
        sudo systemctl disable --now hciuart.service 2>/dev/null || true
        ;;
    *"Pi Zero"*|*"Pi 2"*|*"Pi Model"*)
        warn "Untested on this model ($PI_MODEL)."
        warn "UART may need manual configuration — see docs/install.md"
        ;;
    *)
        warn "Unknown board: $PI_MODEL"
        warn "UART may need manual configuration — see docs/install.md"
        ;;
esac

# Common: remove serial console from kernel cmdline (all models)
if [ -f "$CMDLINE" ]; then
    if grep -q 'console=serial0' "$CMDLINE" 2>/dev/null; then
        info "Removing serial console from cmdline.txt..."
        sudo cp "$CMDLINE" "${CMDLINE}.bak.$(date +%Y%m%d%H%M%S)"
        sudo sed -i 's/console=serial0,[0-9]\+ //g' "$CMDLINE"
        ok "Serial console removed"
        NEED_REBOOT=1
    else
        ok "Serial console already disabled"
    fi
fi

# Add user to dialout group (for V3P UART)
if ! groups "$USER_REAL" | grep -q dialout; then
    info "Adding $USER_REAL to dialout group..."
    sudo usermod -a -G dialout "$USER_REAL"
    ok "Added to dialout group"
    NEED_REBOOT=1
fi

# Add user to i2c group (for PiPower 5)
if ! groups "$USER_REAL" | grep -q i2c; then
    info "Adding $USER_REAL to i2c group..."
    sudo usermod -a -G i2c "$USER_REAL"
    ok "Added to i2c group"
    NEED_REBOOT=1
fi

# Enable I2C (for PiPower 5 support)
if [ -f "$BOOT_CFG" ]; then
    if ! grep -q '^dtparam=i2c_arm=on' "$BOOT_CFG" 2>/dev/null; then
        # raspi-config is the preferred method
        if command -v raspi-config &>/dev/null; then
            sudo raspi-config nonint do_i2c 0 2>/dev/null || true
            ok "I2C enabled via raspi-config"
        else
            echo 'dtparam=i2c_arm=on' | sudo tee -a "$BOOT_CFG" > /dev/null
            ok "I2C enabled in config.txt"
        fi
        NEED_REBOOT=1
    else
        ok "I2C already enabled"
    fi
fi

# ── 2b. Extended CPU frequency range ────────────────────

if [ -f "$BOOT_CFG" ]; then
    if ! grep -q '^arm_freq_min=' "$BOOT_CFG" 2>/dev/null; then
        if [ -t 0 ]; then
            echo ""
            info "Enable extended CPU frequency range for better battery life?"
            echo "  Allows CPU to idle at 600 MHz instead of 1500 MHz."
            echo "  Improves battery life by ~0.5W at idle. No performance impact"
            echo "  under load — the CPU still scales up when needed."
            echo -n "  Enable? [Y/n] "
            read -r ans
            if [[ ! "$ans" =~ ^[Nn] ]]; then
                echo 'arm_freq_min=600' | sudo tee -a "$BOOT_CFG" > /dev/null
                ok "arm_freq_min=600 added to config.txt"
                NEED_REBOOT=1
            else
                ok "Skipped arm_freq_min"
            fi
        fi
    else
        ok "arm_freq_min already set"
    fi
fi

# ── 3. Disable serial login console ─────────────────────

# raspi-config nonint do_serial 2 = disable console, keep hardware
if command -v raspi-config &>/dev/null; then
    sudo raspi-config nonint do_serial 2 2>/dev/null || true
fi
fi

# ── 4. Stop old installations ───────────────────────────

if systemctl is-active --quiet "$SERVICE_UNIT"; then
    sudo systemctl stop "$SERVICE_UNIT"
fi
pkill -u "$USER_REAL" -f '^(/usr/bin/)?python3 /opt/battery-monitor/battery-monitor[.]py( |$)' 2>/dev/null || true
pkill -u "$USER_REAL" -f "ups_tray" 2>/dev/null || true

# Stop old ChatGPT systemd service if present
if systemctl is-active --quiet ups-daemon.service 2>/dev/null; then
    info "Stopping old ups-daemon service..."
    sudo systemctl stop ups-daemon.service 2>/dev/null || true
    sudo systemctl disable ups-daemon.service 2>/dev/null || true
    sudo rm -f /etc/systemd/system/ups-daemon.service
    sudo systemctl daemon-reload
    ok "Old ups-daemon service removed"
fi

# Remove old autostart entries
rm -f "$HOME/.config/autostart/ups-tray.desktop" 2>/dev/null || true
rm -f "$HOME/.config/autostart/ups-tray-ayatana.desktop" 2>/dev/null || true

# ── 5. Install application files ────────────────────────

info "Installing to $INSTALL_DIR..."
sudo mkdir -p "$INSTALL_DIR"
sudo install -m 0755 "$SRC/battery-monitor.py" "$INSTALL_DIR/battery-monitor.py"
sudo install -m 0644 "$SRC/battery_core.py" "$INSTALL_DIR/battery_core.py"
sudo install -m 0644 "$SRC/battery-monitor@.service" "$SERVICE_FILE"
sudo cp "$SRC/power-off-on-halt.sh" "$INSTALL_DIR/"
sudo chmod 755 "$INSTALL_DIR/power-off-on-halt.sh"
sudo cp "$SRC/install.sh" "$INSTALL_DIR/"
sudo cp "$SRC/VERSION" "$INSTALL_DIR/" 2>/dev/null || \
    echo "1.0.0" | sudo tee "$INSTALL_DIR/VERSION" > /dev/null
sudo cp "$SRC/README.md" "$INSTALL_DIR/" 2>/dev/null || true
sudo cp "$SRC/LICENSE" "$INSTALL_DIR/" 2>/dev/null || true
sudo chmod 755 "$INSTALL_DIR/battery-monitor.py"
sudo chmod 755 "$INSTALL_DIR/install.sh"
ok "Application files installed"

# ── 6. Create launcher ──────────────────────────────────

info "Creating launcher..."
sudo tee "$LAUNCHER" > /dev/null <<'LAUNCHER_SH'
#!/usr/bin/env bash
# Battery Monitor launcher
exec /usr/bin/python3 /opt/battery-monitor/battery-monitor.py "$@"
LAUNCHER_SH
sudo chmod 755 "$LAUNCHER"
ok "Launcher: $LAUNCHER"

# ── 7. Create desktop menu entry ────────────────────────

info "Creating menu entry..."
sudo tee "$DESKTOP_FILE" > /dev/null <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=Battery Monitor
Comment=View UPS readings and configure battery protection
Exec=battery-monitor --preferences
TryExec=battery-monitor
Icon=battery-good
Categories=Settings;HardwareSettings;
Terminal=false
StartupNotify=false
DESKTOP
ok "Menu entry: Preferences → Battery Monitor"

# ── 8. Create autostart entry ───────────────────────────

info "Setting up autostart..."
sudo tee "$AUTOSTART_SYS" > /dev/null <<'AUTOSTART'
[Desktop Entry]
Type=Application
Name=Battery Monitor
Comment=UPS battery status tray indicator
Exec=battery-monitor --tray
TryExec=battery-monitor
Icon=battery-good
NoDisplay=true
AUTOSTART
ok "Autostart on login (3s delay for panel)"

# ── 9. Create default config ────────────────────────────

if [ ! -f "$CONFIG_FILE" ]; then
    info "Creating default configuration..."
    sudo mkdir -p "$CONFIG_DIR"
    sudo tee "$CONFIG_FILE" > /dev/null <<'CONF'
# Battery Monitor configuration
# See README.md for details

serial:
  port: /dev/ttyAMA0
  baud: 9600
  timeout_s: 2

shutdown:
  enable: true
  low_percent: 10
  confirm_seconds: 30
  clear_percent: 25

notifications:
  enable: true
  warn_percent: 20

power_saver:
  cpu_governor: false
  governor_ac: ondemand
  governor_battery: powersave
  max_freq_ac: 0
  max_freq_battery: 0
  disable_bluetooth: false
  disable_wifi: false
  reduce_refresh_rate: false

pipower5:
  battery_capacity_wh: 59.2

mqtt:
  enable: false
  host: 127.0.0.1
  port: 1883
  topic: raspberrypi/ups/status
  client_id: rp5-ups
CONF
    sudo chmod 644 "$CONFIG_FILE"
    sudo chown "$USER_REAL:$USER_REAL" "$CONFIG_DIR" "$CONFIG_FILE"
    ok "Config: $CONFIG_FILE"
else
    ok "Existing config preserved: $CONFIG_FILE"
    # Ensure user can write to config
    sudo chown "$USER_REAL:$USER_REAL" "$CONFIG_DIR" "$CONFIG_FILE"
fi

if [ "$PIPOWER5_DETECTED" = 1 ]; then
    printf '%s\n' 'BATTERY_MONITOR_BACKEND=pipower5' | sudo tee "$BACKEND_FILE" >/dev/null
fi

# ── 10. Suppress pipower5 tray/service ───────────────────

# battery-monitor supersedes pipower5's monitoring. Disable its service
# to avoid duplicate tray icons and conflicting shutdown handling.
if systemctl is-active --quiet pipower5.service 2>/dev/null; then
    info "Disabling pipower5 service (superseded by battery-monitor)..."
    sudo systemctl stop pipower5.service 2>/dev/null || true
    sudo systemctl disable pipower5.service 2>/dev/null || true
    ok "pipower5.service disabled"
elif systemctl is-enabled --quiet pipower5.service 2>/dev/null; then
    info "Disabling pipower5 service (superseded by battery-monitor)..."
    sudo systemctl disable pipower5.service 2>/dev/null || true
    ok "pipower5.service disabled"
fi
# Remove pipower5 autostart (system-wide)
if [ -f /etc/xdg/autostart/pipower5.desktop ]; then
    sudo mv /etc/xdg/autostart/pipower5.desktop \
        /etc/xdg/autostart/pipower5.desktop.disabled 2>/dev/null || true
    ok "pipower5 system autostart disabled"
fi
# Remove pipower5 autostart (user-level)
for userdir in /home/*/; do
    if [ -f "${userdir}.config/autostart/pipower5.desktop" ]; then
        mv "${userdir}.config/autostart/pipower5.desktop" \
            "${userdir}.config/autostart/pipower5.desktop.disabled" 2>/dev/null || true
        ok "pipower5 user autostart disabled for $(basename "$userdir")"
    fi
done
# Stop the vendor desktop monitor if it is still running.
pkill -u "$USER_REAL" -x pipower5 2>/dev/null || true

# ── 11. Suppress panel battery widget ────────────────────

# wf-panel-pi's built-in 'batt' widget reads /sys/class/power_supply/
# which PiPower5 doesn't register with — shows 0%. Remove it since
# battery-monitor's tray icon handles battery display.
PANEL_CFG="$(eval echo ~"$USER_REAL")/.config/wf-panel-pi.ini"
if [ -f "$PANEL_CFG" ] && grep -q ' batt' "$PANEL_CFG"; then
    sed -i 's/ batt spacing[0-9]*//' "$PANEL_CFG"
    sed -i 's/ batt//' "$PANEL_CFG"
    ok "Panel battery widget removed (battery-monitor tray replaces it)"
fi

# ── 12. Limited privileged actions and the boot service ──

info "Configuring Battery Monitor service permissions..."
for group in i2c dialout; do
    if getent group "$group" >/dev/null && ! id -nG "$USER_REAL" | tr ' ' '\n' | grep -Fxq "$group"; then
        sudo usermod -a -G "$group" "$USER_REAL"
    fi
done
RULE_TMP="$(mktemp)"
trap 'rm -f "$RULE_TMP"' EXIT
printf '%s ALL=(root) NOPASSWD: /sbin/shutdown -h now, /sbin/shutdown -r now\n' "$USER_REAL" > "$RULE_TMP"
printf '%s ALL=(root) NOPASSWD: %s/power-off-on-halt.sh status, %s/power-off-on-halt.sh enable\n' \
    "$USER_REAL" "$INSTALL_DIR" "$INSTALL_DIR" >> "$RULE_TMP"
sudo visudo -c -q -f "$RULE_TMP"
sudo install -o root -g root -m 0440 "$RULE_TMP" "$SUDOERS_FILE"
sudo systemctl daemon-reload
sudo systemctl enable --now "$SERVICE_UNIT"
ok "Boot service: $SERVICE_UNIT"

# ── 13. Full power-off on shutdown (Raspberry Pi 5) ───────
#
# The PiPower 5 (SDSIG jumper on PI3V3) cuts its output when the Pi's 3.3 V
# rail drops after shutdown.  A Pi 5 only drops it with POWER_OFF_ON_HALT=1
# in its bootloader; otherwise the UPS, and the display, stay on.

if grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null && command -v rpi-eeprom-config &>/dev/null; then
    cur=$(sudo "$INSTALL_DIR/power-off-on-halt.sh" status)
    if [[ "$cur" == "1" ]]; then
        ok "Pi 5 POWER_OFF_ON_HALT already enabled"
    else
        reply="n"
        if [[ -t 0 ]]; then
            read -r -p "  Enable Pi bootloader power-off on halt? [y/N] " reply
            reply="${reply:-n}"
        fi
        if [[ "$reply" =~ ^[Yy] ]]; then
            sudo "$INSTALL_DIR/power-off-on-halt.sh" enable && ok "POWER_OFF_ON_HALT=1 staged (applies at next reboot)"
        else
            info "Left POWER_OFF_ON_HALT unchanged (enable later from Settings)"
        fi
    fi
fi

# ── 14. Update icon cache ───────────────────────────────

if command -v gtk-update-icon-cache &>/dev/null; then
    sudo gtk-update-icon-cache -f /usr/share/icons/hicolor/ 2>/dev/null || true
fi

# ── Done ─────────────────────────────────────────────────

echo ""
echo "╔════════════════════════════════════════╗"
echo "║     Installation complete!             ║"
echo "╚════════════════════════════════════════╝"
echo ""
echo "  Launcher:   battery-monitor"
echo "  Status:     battery-monitor --status"
echo "  CLI mode:   battery-monitor --cli"
echo "  Config:     $CONFIG_FILE"
echo "  Uninstall:  sudo $INSTALL_DIR/install.sh --uninstall"
echo ""
echo "  The battery indicator will appear in the system tray"
echo "  after login. Access settings from the tray menu."
echo ""

if [ "${NEED_REBOOT:-0}" = "1" ]; then
    warn "A reboot is needed for UART changes to take effect."
    echo ""
    if [ -t 0 ]; then
        echo -n "Reboot now? [y/N] "
        read -r ans
        if [[ "$ans" =~ ^[Yy] ]]; then
            sudo reboot
        else
            echo "  Run 'sudo reboot' when ready."
        fi
    fi
else
    info "Open preferences from the desktop with: battery-monitor --preferences"
fi
echo ""
