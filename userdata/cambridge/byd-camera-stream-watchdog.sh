#!/bin/bash
set -u

LOG=/userdata/cambridge/opbridge.log
STAMP=/run/byd-camera-stream-watchdog.last

while sleep 10; do
  [ -e "$LOG" ] || continue
  now=$(date +%s)
  mtime=$(stat -c %Y "$LOG" 2>/dev/null || echo "$now")
  age=$((now - mtime))
  [ "$age" -gt 20 ] || continue

  last=$(cat "$STAMP" 2>/dev/null || echo 0)
  [ $((now - last)) -ge 120 ] || continue
  echo "$now" > "$STAMP"
  logger -t byd-camera-stream-watchdog "opbridge log stale ${age}s; restarting imageCodec then op-bridge"
  systemctl restart com.byd.systemd.imageCodec.service
  sleep 5
  systemctl restart op-bridge.service
  sleep 2
  logger -t byd-camera-stream-watchdog "restarting modeld to reconnect VisionIPC"
  pkill -TERM -f 'openpilot\.selfdrive\.modeld\.modeld' 2>/dev/null || true
done
