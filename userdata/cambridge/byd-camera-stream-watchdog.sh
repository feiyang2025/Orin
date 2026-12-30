#!/bin/bash
set -u

LOG=/userdata/cambridge/opbridge.log
HB=/run/opbridge_heartbeat
PARAMS=/applog/sunnypilot/params/d
STAMP=/run/byd-camera-stream-watchdog.uptime

uptime_seconds() {
  local seconds rest
  read -r seconds rest < /proc/uptime || return 1
  printf '%s\n' "${seconds%%.*}"
}

stream_progress() {
  # Prefer atomic frame-count heartbeat from opbridge (immune to logrotate/truncation).
  if [[ -r "$HB" ]]; then
    local cw cn ts
    if read -r cw cn ts < "$HB" && [[ "$cw" =~ ^[0-9]+$ && "$cn" =~ ^[0-9]+$ ]]; then
      printf 'hb:%s:%s\n' "$cw" "$cn"
      return 0
    fi
  fi
  # Fallback before first heartbeat: opbridge appends and flushes frame counters.
  stat -c 'log:%d:%i:%s' -- "$LOG" 2>/dev/null
}

can_restart_camera() {
  # Never detach live VisionIPC clients on road. The manager owns modeld.
  [[ -r "$PARAMS/IsOffroad" && -r "$PARAMS/IsEngaged" ]] || return 1
  [[ $(<"$PARAMS/IsOffroad") == 1 && $(<"$PARAMS/IsEngaged") == 0 ]] || return 1
  pgrep -f '[o]penpilot\.selfdrive\.modeld\.' >/dev/null
  [[ $? == 1 ]]
}

watch_bridge() {
  local previous now changed current age last=0 warned=0
  previous=$(stream_progress) || previous=""
  changed=$(uptime_seconds) || return 1
  if [[ -r "$STAMP" ]]; then
    read -r last < "$STAMP" || last=0
    [[ $last =~ ^[0-9]+$ ]] && (( last <= changed )) || last=0
  fi

  while sleep 10; do
    now=$(uptime_seconds) || continue
    current=$(stream_progress) || { previous=""; continue; }
    if [[ "$current" != "$previous" ]]; then
      previous=$current
      changed=$now
      warned=0
      continue
    fi
    age=$((now - changed))
    (( age > 20 )) || continue
    if (( ! warned )); then
      logger -t byd-camera-stream-watchdog "no opbridge stream progress for ${age}s (${current}); recovery requires offroad and disengaged"
      warned=1
    fi
    (( last == 0 || now - last >= 120 )) || continue
    can_restart_camera || continue
    [[ $(stream_progress) == "$current" ]] || continue
    last=$now
    printf '%s\n' "$last" > "$STAMP"
    if ! systemctl is-active --quiet com.byd.systemd.cameraAccess.service; then
      logger -t byd-camera-stream-watchdog "offroad: cameraAccess inactive/failed; resetting and restarting cameraAccess"
      systemctl reset-failed com.byd.systemd.cameraAccess.service 2>/dev/null || true
      systemctl restart com.byd.systemd.cameraAccess.service || continue
      sleep 3
      can_restart_camera || continue
    fi
    logger -t byd-camera-stream-watchdog "offroad: restarting imageCodec after ${age}s without opbridge progress"
    systemctl restart com.byd.systemd.imageCodec.service || continue
    sleep 5
    can_restart_camera || continue
    systemctl restart op-bridge.service
  done
}

watch_bridge
