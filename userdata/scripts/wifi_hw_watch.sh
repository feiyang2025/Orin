#!/bin/bash
# WD3/3: hardware + supervisor watchdog.
# - resurrects WD1/WD2 if they are killed
# - checks USB WiFi presence, resets USB or runs full loader if needed
LOG=/applog/log/wifi/wifi_hw_watch.log
ALERT=/applog/log/wifi/wifi_alerts.log
exec >>"$LOG" 2>&1
alert() { echo "$(date '+%F %T') [WD3] $*" >> "$ALERT" 2>/dev/null; }
echo "========== WD3 start $(date) pid=$$ =========="

USB_ID=368b:8d81
USB_DEV=/sys/bus/usb/devices/1-1.2
EJECT=/userdata/tools/eject/usr/bin/eject

while true; do
    # Supervisor: bring back the other two watchdogs immediately
    for u in wifi-proc-watch.service wifi-link-watch.service; do
        if ! systemctl is-active --quiet "$u" 2>/dev/null; then
            echo "$(date) $u is not active -> starting"
            alert "$u is not active, restarting"
            systemctl start "$u" 2>/dev/null
        fi
    done

    # Hardware presence
    if ! lsusb 2>/dev/null | grep -qi "$USB_ID"; then
        echo "$(date) USB WiFi ($USB_ID) missing"
        alert "USB WiFi $USB_ID missing"
        if lsusb 2>/dev/null | grep -qi 'a69c:'; then
            echo "$(date) card in MSC mode -> eject"
            [ -e /dev/aicudisk ] && "$EJECT" /dev/aicudisk >/dev/null 2>&1
            [ -e /dev/sda ] && "$EJECT" /dev/sda >/dev/null 2>&1
        fi
        if [ -f "$USB_DEV/authorized" ]; then
            echo "$(date) USB authorized reset"
            echo 0 > "$USB_DEV/authorized" 2>/dev/null
            sleep 1
            echo 1 > "$USB_DEV/authorized" 2>/dev/null
        fi
        sleep 2
        echo "$(date) hardware recovery -> full loader"
        alert "running full loader after USB recovery"
        systemd-run --wait --collect --property=KillMode=none --setenv=WIFI_RECOVERY_ONLY=1 /bin/bash /userdata/scripts/aic_wifi_load.sh || alert "WiFi loader failed"
    fi

    # Interface presence
    IFACE=$(ls /sys/class/net/ 2>/dev/null | grep -E '^(wlx|wlan)' | head -1)
    if [ -z "$IFACE" ]; then
        echo "$(date) no wlan interface -> full loader"
        alert "no wlan interface, running full loader"
        systemd-run --wait --collect --property=KillMode=none --setenv=WIFI_RECOVERY_ONLY=1 /bin/bash /userdata/scripts/aic_wifi_load.sh || alert "WiFi loader failed"
    fi

    sleep 10
done
