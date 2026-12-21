#!/bin/bash
# sync_trt_daemons.sh: keep only the currently selected model's TRT daemon
# enabled and running; disable+stop every other trt-daemon-* unit.
# Called by local_model_prepare.py after installing a model.
LAUNCH=/userdata/openpilot/launch_chffrplus.sh
if [ ! -f "$LAUNCH" ]; then
  echo "[sync-trt-daemons] no launch script, nothing to do"
  exit 0
fi
KEY=$(sed -n 's/^[[:space:]]*export LOCAL_GPU_MODEL=\([0-9A-Za-z_.-]*\).*/\1/p' "$LAUNCH" | head -1)
if [ "$KEY" = "0" ] || [ "$KEY" = "none" ]; then
  KEY=""
fi
echo "[sync-trt-daemons] selected model: ${KEY:-none}"
for unit in /etc/systemd/system/trt-daemon-*.service; do
  [ -e "$unit" ] || continue
  name=$(basename "$unit" .service)
  if [ -n "$KEY" ] && [ "$name" = "trt-daemon-$KEY" ]; then
    /bin/systemctl enable "$name" >/dev/null 2>&1
    /bin/systemctl restart "$name" >/dev/null 2>&1
    echo "[sync-trt-daemons] enabled+restarted $name"
  else
    /bin/systemctl disable "$name" >/dev/null 2>&1
    /bin/systemctl stop "$name" >/dev/null 2>&1
    echo "[sync-trt-daemons] disabled+stopped $name"
  fi
done
exit 0
