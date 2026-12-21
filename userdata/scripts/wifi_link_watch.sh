#!/bin/bash
# WD2/3: link-health watchdog. Checks IPv4 and gateway reachability; avoids false-positive resets.
# Optimized 2026-12-20: ICMP loss alone no longer trips escalation; "has IPv4 + authenticated"
# is treated as healthy. Ping widened to 4 packets / 3s, full-loader threshold raised 5 -> 12.
LOG=/applog/log/wifi/wifi_link_watch.log
ALERT=/applog/log/wifi/wifi_alerts.log
exec >>"$LOG" 2>&1
alert() { echo "$(date '+%F %T') [WD2] $*" >> "$ALERT" 2>/dev/null; }
echo "========== WD2 start $(date) pid=$$ (optimized 20261220) =========="
FAIL=0

while true; do
    IFACE=$(ls /sys/class/net/ 2>/dev/null | grep -E '^(wlx|wlan)' | head -1)
    if [ -n "$IFACE" ]; then
        # If loader is actively running, wait until it finishes
        if ! flock -n /run/wifi_ops.lock true 2>/dev/null; then
            sleep 5
            continue
        fi

        STATE=$(wpa_cli -i "$IFACE" status 2>/dev/null | grep '^wpa_state=' | cut -d= -f2)
        IP=$(ip -4 -o addr show dev "$IFACE" 2>/dev/null | awk '{print $4}' | cut -d/ -f1)
        GW=$(ip route show dev "$IFACE" 2>/dev/null | awk '/^default/{print $3;exit}')

        PING_OK=0
        if [ -n "$GW" ] && [ -n "$IP" ]; then
            ping -I "$IFACE" -c 4 -W 3 "$GW" >/dev/null 2>&1 && PING_OK=1
        fi

        # Health policy:
        #   - no IPv4                -> unhealthy (real loss of address)
        #   - authenticated / scanning with IPv4 -> healthy even if ICMP packets were lost
        #   - otherwise, a working ping also counts as healthy
        # SCANNING is normal wpa_supplicant background scanning, not a fault.
        if [ -z "$IP" ]; then
            HEALTHY=0
        elif [ "$STATE" = "COMPLETED" ] || [ "$STATE" = "SCANNING" ]; then
            HEALTHY=1
        elif [ "$PING_OK" -eq 1 ]; then
            HEALTHY=1
        else
            HEALTHY=0
        fi

        if [ "$HEALTHY" -eq 1 ]; then
            if [ "$FAIL" -ne 0 ]; then
                echo "$(date) RECOVERED state=${STATE:-n/a} ip=${IP:-n/a} ping=$PING_OK"
                alert "link recovered ip=${IP:-n/a} state=${STATE:-n/a}"
            fi
            FAIL=0
        else
            FAIL=$((FAIL+1))
            echo "$(date) UNHEALTHY state=${STATE:-none} ip=${IP:-none} gw=${GW:-none} ping=$PING_OK fail=$FAIL"
            alert "link unhealthy state=${STATE:-none} ip=${IP:-none} gw=${GW:-none} ping=$PING_OK fail=$FAIL"
            if [ "$FAIL" -eq 4 ]; then
                echo "$(date) step1: reassociate + DHCP (on CPU 7)"
                wpa_cli -i "$IFACE" reassociate 2>/dev/null || true
                sleep 3
                pkill -f "dhclient.*$IFACE" 2>/dev/null || true
                sleep 1
                taskset -c 7 dhclient -nw "$IFACE" 2>/dev/null || true
            elif [ "$FAIL" -ge 12 ]; then
                echo "$(date) step2: full loader (threshold raised 5->12)"
                alert "escalating to full loader"
                systemd-run --wait --collect --property=KillMode=none --setenv=WIFI_RECOVERY_ONLY=1 /bin/bash /userdata/scripts/aic_wifi_load.sh || alert "WiFi loader failed"
                FAIL=0
            fi
        fi
    fi
    sleep 5
done
