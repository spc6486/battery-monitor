#!/bin/bash
# power-off-on-halt.sh — read or set the Raspberry Pi 5 bootloader's
# POWER_OFF_ON_HALT flag.  With it set, shutdown powers the Pi off fully
# (its 3.3 V rail drops), which is how the PiPower 5 (SDSIG jumper on
# PI3V3) knows to cut its output.  Installed by battery-monitor; called
# through sudo from the Settings window and by install.sh.
#
#   power-off-on-halt.sh status   -> prints 1, 0, or "unknown"
#   power-off-on-halt.sh enable   -> stages POWER_OFF_ON_HALT=1 (applies at next boot)
set -e
if ! command -v rpi-eeprom-config >/dev/null 2>&1 || ! grep -q "Raspberry Pi 5" /proc/device-tree/model 2>/dev/null; then
    echo "unknown"; exit 0
fi
case "${1:-status}" in
    status)
        v=$(rpi-eeprom-config 2>/dev/null | sed -n 's/^POWER_OFF_ON_HALT=//p' | tail -1)
        echo "${v:-0}" ;;
    enable)
        tmp=$(mktemp)
        rpi-eeprom-config > "$tmp"
        if grep -q '^POWER_OFF_ON_HALT=1' "$tmp"; then
            echo "POWER_OFF_ON_HALT is already 1"; rm -f "$tmp"; exit 0
        fi
        if grep -q '^POWER_OFF_ON_HALT=' "$tmp"; then
            sed -i 's/^POWER_OFF_ON_HALT=.*/POWER_OFF_ON_HALT=1/' "$tmp"
        else
            printf 'POWER_OFF_ON_HALT=1\n' >> "$tmp"
        fi
        rpi-eeprom-config --apply "$tmp" >/dev/null 2>&1 || { echo "rpi-eeprom-config --apply failed"; rm -f "$tmp"; exit 1; }
        rm -f "$tmp"
        echo "POWER_OFF_ON_HALT=1 staged; reboot to apply" ;;
    *)
        echo "usage: $0 status|enable" >&2; exit 2 ;;
esac
