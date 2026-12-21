#!/bin/bash
# openpilot autostart (idempotent, single-instance guarded)
# triggers: 1) /etc/systemd/system/openpilot-boot.service  (primary, independent of WiFi)
#           2) /userdata/scripts/aic_wifi_load.sh         (secondary, kept as fallback)
LOG=/userdata/openpilot/team/logs/op_boot.log
mkdir -p /userdata/openpilot/team/logs 2>/dev/null; chown root:root /userdata/openpilot/team/logs 2>/dev/null || true
exec >>"$LOG" 2>&1

# 0) single-instance guard (atomic mkdir, no flock dependency).
#    Two triggers may fire within seconds; without this they pkill each other.
LOCKDIR=/run/op_boot.lock.d
if ! mkdir "$LOCKDIR" 2>/dev/null; then
  echo "$(date '+%F %T') another op_boot instance running, skip"
  exit 0
fi
trap 'rmdir "$LOCKDIR" 2>/dev/null' EXIT INT TERM

echo "==================== $(date '+%F %T') op_boot start ===================="

# 1) already running -> skip (test processes, not port: a stale socket may exist)
ps -ef 2>/dev/null | grep -q "[m]anager\.py" && { echo "manager.py alive, skip"; exit 0; }
ps -ef 2>/dev/null | grep -q "[l]aunch_chffrplus" && { echo "launcher alive, skip"; exit 0; }

# 2) wait for /userdata only (no network needed), max 120s
n=0
while [ $n -lt 60 ]; do
  if [ -d /userdata/data ]; then
    echo "environment ready after $((n*2))s"
    n=999
  else
    n=$((n+1))
    sleep 2
  fi
done

# 3) fix log dir ownership (root:root breaks bootlog assertion)
chown -R root:root /userdata/data/media /userdata/data/carrot 2>/dev/null

# 4) warn if clock is invalid (RTC reset -> 1970 -> ssl errors)
YEAR=$(date +%Y 2>/dev/null)
if [ -n "$YEAR" ] && [ "$YEAR" -lt 2024 ] 2>/dev/null; then
  echo "WARN: system clock invalid: $(date)"
fi

# 4.5) async ntp sync: wait for default route, then start timesyncd + one-shot ntpdate
(
  for _i in $(seq 1 60); do
    ip route show default 2>/dev/null | grep -q default && break
    sleep 2
  done
  systemctl start systemd-timesyncd >/dev/null 2>&1
  sleep 1
  ntpdate -u ntp.aliyun.com >/dev/null 2>&1
  echo "ntp sync attempted at $(date '+%F %T')"
) &

# 5) launch
# data symlink guard: ensure /data exists on the real root for processes
# that run outside the openpilot mount namespace (op-bridge, loggerd tools)
[ -e /data ] || { mount -o remount,rw /dev/vblkdev0 / 2>/dev/null && ln -sfn /userdata/data /data && mount -o remount,ro /dev/vblkdev0 /; } || echo "[op_boot] /data unavailable on ro rootfs; openpilot namespace maps /data -> /userdata/openpilot/data" >&2
# msgq shm ownership guard: unified root identity needs owner==root
chown root:root /dev/shm/msgq_* 2>/dev/null || true
echo "launching openpilot..."
/userdata/openpilot/op_start.sh

# 6) wait for manager.py up to 600s (first boot may rebuild)
k=0
while [ $k -lt 300 ]; do
  if ps -ef 2>/dev/null | grep -q "[m]anager\.py"; then
    echo "openpilot started OK after $((k*2))s"
    exit 0
  fi
  k=$((k+1))
  sleep 2
done

echo "openpilot NOT running after 600s, check /userdata/openpilot/team/logs/op.log"
echo "==================== $(date '+%F %T') op_boot end ===================="
