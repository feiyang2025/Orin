#!/bin/sh
# Bounded recovery for the BYD camera providers and their openpilot bridge.
# carrot_webrtcd remains owned by openpilot manager on port 5001.
set -eu
CA=com.byd.systemd.cameraAccess.service
IC=com.byd.systemd.imageCodec.service
BR=op-bridge.service
ENC=carrot-vision-encoderd.service
LOG=/userdata/cambridge/opbridge.log
STATE=/run/carrot-camera-pipeline-recovery
log() { logger -t carrot-camera-pipeline-ensure -- "$*"; }
active() { systemctl is-active --quiet "$1"; }
active "$CA" && active "$IC" || exit 0
if ! active "$BR"; then
  log "starting $BR after BYD camera services became active"
  systemctl start "$BR" || exit 1
fi
if active "$BR" && ! active "$ENC"; then
  log "starting $ENC after bridge became active"
  systemctl start "$ENC" || exit 1
fi
active "$BR" && active "$ENC" || exit 0
now=$(date +%s)
mtime=0
if [ -f "$LOG" ]; then mtime=$(stat -c %Y "$LOG" 2>/dev/null || echo 0); fi
age=$((now - mtime))
if [ "$mtime" -gt 0 ] && [ "$age" -le 15 ]; then rm -f "$STATE"; exit 0; fi
window=$now
attempts=0
last=0
if [ -r "$STATE" ]; then
  read -r window attempts last < "$STATE" || true
  case "$window:$attempts:$last" in *[!0-9:]*|::*|*:) window=$now; attempts=0; last=0 ;; esac
fi
if [ $((now - window)) -ge 600 ]; then window=$now; attempts=0; last=0; fi
[ "$last" -gt 0 ] && [ $((now - last)) -lt 90 ] && exit 0
[ "$attempts" -lt 3 ] || exit 0
attempts=$((attempts + 1))
printf '%s %s %s\n' "$window" "$attempts" "$now" > "$STATE"
case "$attempts" in
  1)
    log "no fresh camera frames for ${age}s; recovery 1/3: restarting bridge and encoder"
    systemctl restart "$BR" || true
    systemctl restart "$ENC" || true
    ;;
  2)
    log "no fresh camera frames for ${age}s; recovery 2/3: restarting imageCodec, bridge, and encoder"
    systemctl restart "$IC" || true
    systemctl restart "$BR" || true
    systemctl restart "$ENC" || true
    ;;
  3)
    log "no fresh camera frames for ${age}s; recovery 3/3: restarting cameraAccess and imageCodec"
    systemctl restart "$CA" || true
    systemctl restart "$IC" || true
    ;;
esac
