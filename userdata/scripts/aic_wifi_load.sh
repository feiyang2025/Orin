#!/bin/bash
# AIC8800D80 USB WiFi auto loader - v6 (unified lock, clean force-reset re-enumeration, no power saving)
source /userdata/scripts/wifi_common.sh

FWDIR=/userdata/fwlib
MODDIR=/userdata/ax900_driver/modules
EJECT=/userdata/tools/eject/usr/bin/eject
LOG=/userdata/aic_wifi_load.log
FORCE_RESET=0
[ "${1:-}" = "--force-reset" ] && FORCE_RESET=1

exec >>"$LOG" 2>&1
echo "========== $(date) aic_wifi_load v6 start (pid=$$ force=$FORCE_RESET) =========="

# Single unified lock shared with WD1/WD2/WD3
exec 9>"$WIFI_LOCK"
if ! flock -w 90 9; then
    echo "another instance held $WIFI_LOCK for 90s, giving up"
    exit 0
fi

wait_poll() {
    local _t=0
    while [ $_t -lt $(( $2 * 10 )) ]; do
        if eval "$1" >/dev/null 2>&1; then
            echo "  [ok] $3 after $(( _t / 10 )).$(( _t % 10 ))s"
            return 0
        fi
        sleep 0.1
        _t=$(( _t + 1 ))
    done
    echo "  [timeout] $3 (${2}s) - continue anyway"
    return 1
}

# Idempotent skip unless --force-reset
if [ "$FORCE_RESET" -eq 0 ]; then
    IFACE_NOW=$(find_wifi_iface)
    if [ -n "$IFACE_NOW" ]; then
        IP_NOW=$(ip -4 -o addr show dev "$IFACE_NOW" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)
        GW_NOW=$(get_wifi_gw "$IFACE_NOW")
        WPA_CNT=$(pgrep -x wpa_supplicant 2>/dev/null | wc -l)
        DH_CNT=$(pgrep -x dhclient 2>/dev/null | wc -l)
        if [ -n "$IP_NOW" ] && [ -n "$GW_NOW" ] && [ "$WPA_CNT" -eq 1 ] && [ "$DH_CNT" -eq 1 ] && ping -I "$IFACE_NOW" -c 1 -W 2 "$GW_NOW" >/dev/null 2>&1; then
            disable_usb_power_save "$IFACE_NOW"
            pin_usb_irq
            ensure_wifi_routes "$IFACE_NOW" "$GW_NOW"
            echo "already healthy on $IFACE_NOW ($IP_NOW gw=$GW_NOW), skip"
            exec 9>&-
            echo "========== done ($(date)) =========="
            exit 0
        fi
    fi
fi

# openpilot boot (parallel, close FD 9!)
if [ "${WIFI_RECOVERY_ONLY:-0}" != 1 ] && [ -x /userdata/scripts/op_boot.sh ]; then
    systemd-run --unit=openpilot-boot --collect --no-block \
        --property=KillMode=none --property=Type=oneshot \
        /bin/bash /userdata/scripts/op_boot.sh </dev/null >/dev/null 9>&- 2>&1 \
        && echo "openpilot boot scheduled (parallel)"
fi

# 1) bind mount firmware dir into /lib/firmware
if ! mountpoint -q /lib/firmware 2>/dev/null; then
    mkdir -p "$FWDIR/aic8800D80"
    cp -f /userdata/ax900_driver/firmware/aic8800D80/* "$FWDIR/aic8800D80/" 2>/dev/null
    cp -f /userdata/ax900_driver/firmware/aic8800D80/* "$FWDIR/" 2>/dev/null
    mount --bind "$FWDIR" /lib/firmware 2>/dev/null && echo "bind mount OK" || echo "bind mount FAIL"
else
    echo "bind mount already active"
fi
echo "" > /sys/module/firmware_class/parameters/path 2>/dev/null || true

# Optional hard hardware reset if requested by watchdogs
if [ "$FORCE_RESET" -eq 1 ]; then
    echo "performing forced driver/USB reset..."
    kill_wpa_all
    kill_dhclient_all
    CUR_IF=$(find_wifi_iface)
    [ -n "$CUR_IF" ] && ip link set dev "$CUR_IF" down 2>/dev/null || true
    if lsmod | grep -q '^aic8800_fdrv'; then
        rmmod aic8800_fdrv 2>/dev/null || true
        sleep 0.5
    fi
    if lsmod | grep -q '^aic_load_fw'; then
        rmmod aic_load_fw 2>/dev/null || true
        sleep 0.2
    fi
    UDEV=$(find_usb_dev)
    if [ -n "$UDEV" ]; then
        usb_reset_dev "$UDEV" && echo "USB reset issued on $UDEV"
    else
        usb_hub_reset && echo "USB hub reset issued (dongle was missing)"
    fi
    wait_poll "lsusb | grep -qiE 'a69c:5721|a69c:8d80|368b:8d81'" 6 "usb re-enumerate"
fi

# 2) if card is in MSC mode a69c:5721, wait for SCSI block node then eject -> wait for a69c:8d80 or 368b:8d81
if lsusb 2>/dev/null | grep -qi 'a69c:5721'; then
    echo "card in MSC mode, waiting for disk node & ejecting..."
    wait_poll "[ -e /dev/aicudisk ] || [ -e /dev/sda ]" 5 "scsi disk node" || true
    [ -e /dev/aicudisk ] && "$EJECT" /dev/aicudisk >/dev/null 2>&1 || true
    [ -e /dev/sda ] && "$EJECT" /dev/sda >/dev/null 2>&1 || true
    if ! wait_poll "lsusb | grep -qiE 'a69c:8d80|368b:8d81'" 5 "usb mode switch"; then
        [ -e /dev/aicudisk ] && "$EJECT" /dev/aicudisk >/dev/null 2>&1 || true
        [ -e /dev/sda ] && "$EJECT" /dev/sda >/dev/null 2>&1 || true
        wait_poll "lsusb | grep -qiE 'a69c:8d80|368b:8d81'" 5 "usb mode switch retry"
    fi
    lsusb | grep -iE 'a69c|368b'
fi

# 3) firmware loader (flashes a69c:8d80 -> 368b:8d81)
if lsusb 2>/dev/null | grep -qi 'a69c:8d80'; then
    if lsmod | grep -q '^aic_load_fw'; then
        rmmod aic_load_fw 2>/dev/null || true
        sleep 0.2
    fi
    insmod "$MODDIR/aic_load_fw.ko"
    echo "insmod aic_load_fw rc=$?"
    wait_poll "lsusb | grep -qi '368b:8d81'" 10 "firmware flash"
elif ! lsmod | grep -q '^aic_load_fw' && [ -z "$(find_wifi_iface)" ]; then
    insmod "$MODDIR/aic_load_fw.ko"
    echo "insmod aic_load_fw rc=$?"
    wait_poll "lsusb | grep -qi '368b:8d81'" 10 "firmware flash"
fi

# 4) cfg80211 core
if ! lsmod | grep -q '^cfg80211'; then
    modprobe cfg80211 2>/dev/null
    echo "modprobe cfg80211 rc=$?"
fi

# 5) main driver with all power saving disabled & CN regulatory domain
if ! lsmod | grep -q '^aic8800_fdrv'; then
    insmod "$MODDIR/aic8800_fdrv.ko" ps_on=N dpsm=N ap_uapsd_on=N uapsd_timeout=0
    echo "insmod aic8800_fdrv rc=$?"
fi

# 6) wait for predictable udev interface name wlx* (up to 5s), then fallback to wlan*
IFACE=""
for i in $(seq 1 25); do
    IFACE=$(ls /sys/class/net/ 2>/dev/null | grep -E '^wlx' | head -1)
    [ -n "$IFACE" ] && break
    sleep 0.2
done
if [ -z "$IFACE" ]; then
    for i in $(seq 1 50); do
        IFACE=$(find_wifi_iface)
        [ -n "$IFACE" ] && break
        sleep 0.2
    done
fi
echo "IFACE=$IFACE"

if [ -n "$IFACE" ]; then
    disable_usb_power_save "$IFACE"
    pin_usb_irq
    sysctl -w "net.ipv6.conf.$IFACE.disable_ipv6=1" >/dev/null 2>&1 || true
    ip link set dev "$IFACE" mtu 1492 up 2>/dev/null || true

    # 7) start single wpa_supplicant on CPU 7 (closing FD 9!)
    start_wpa_single "$IFACE"
    RC=$?
    echo "wpa_supplicant rc=$RC"
    if [ "$RC" != "0" ]; then
        sleep 1
        ip link set dev "$IFACE" down 2>/dev/null || true
        sleep 0.3
        start_wpa_single "$IFACE"
        echo "wpa_supplicant retry rc=$?"
    fi

    wait_poll "wpa_cli -i $IFACE status 2>/dev/null | grep -q 'wpa_state=COMPLETED'" 20 "wpa association"
    wpa_cli -i "$IFACE" status 2>/dev/null | grep wpa_state

    # 8) start single dhclient on CPU 7 (closing FD 9!)
    start_dhclient_single "$IFACE"
    wait_poll "ip -4 addr show dev $IFACE 2>/dev/null | grep -q 'inet '" 15 "dhcp lease"
    ip -br addr show "$IFACE"

    # 9) route & services (close FD 9 before restarting services!)
    GW=$(get_wifi_gw "$IFACE")
    echo "wlan gateway=$GW"
    if [ -n "$GW" ]; then
        ensure_wifi_routes "$IFACE" "$GW"
        echo "default route now:"; ip route | grep default
        systemctl restart avahi.service </dev/null 9>&- 2>/dev/null || true
        systemctl restart frpc.service </dev/null 9>&- 2>/dev/null && echo "frpc restarted after route ready"
    fi
fi

exec 9>&-
echo "========== done ($(date)) =========="
