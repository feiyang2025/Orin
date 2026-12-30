#!/bin/bash
# Periodic maintenance for BYD Orin:
# 1) Rotate openpilot / opbridge / TRT / watchdog logs (copytruncate, max 10M)
# 2) Purge stale unreferenced /dev/shm/mfr_ipc_* files (checked against BOTH /proc/*/fd and /proc/*/maps)
# 3) Cap swaglog.* files to latest 30
set -u

if [ -x /usr/bin/logrotate ] && [ -f /etc/logrotate.d/byd-openpilot ]; then
  /usr/bin/logrotate -s /run/logrotate-byd.status /etc/logrotate.d/byd-openpilot || true
fi

/usr/bin/python3 - <<'PY'
import glob, os, time

now = time.time()

# 1. Clean stale /dev/shm/mfr_ipc_* files not open in ANY process fd or maps and older than 60s
active = set()
for pid in os.listdir("/proc"):
  if not pid.isdigit():
    continue
  try:
    for fd in os.listdir(f"/proc/{pid}/fd"):
      t = os.readlink(f"/proc/{pid}/fd/{fd}")
      if "/dev/shm/mfr_ipc_" in t:
        active.add(os.path.basename(t.split()[0]))
  except OSError:
    pass
  try:
    with open(f"/proc/{pid}/maps", "r", errors="ignore") as f:
      for line in f:
        if "/dev/shm/mfr_ipc_" in line:
          for tok in line.split():
            if "/dev/shm/mfr_ipc_" in tok:
              active.add(os.path.basename(tok))
  except OSError:
    pass

removed_shm = 0
for path in glob.glob("/dev/shm/mfr_ipc_*"):
  name = os.path.basename(path)
  if name in active:
    continue
  try:
    st = os.stat(path)
    if (now - st.st_mtime) < 60.0:
      continue
    os.unlink(path)
    removed_shm += 1
  except OSError:
    pass

# 2. Cap swaglog.* retention to newest 30 files
removed_swag = 0
for log_dir in ("/applog/sunnypilot/comma_log", "/home/nvidia/.comma/log"):
  if not os.path.isdir(log_dir):
    continue
  files = sorted(glob.glob(os.path.join(log_dir, "swaglog.*")), reverse=True)
  for old in files[30:]:
    try:
      os.unlink(old)
      removed_swag += 1
    except OSError:
      pass

print(f"[byd-maintenance] active_mfr_shm={len(active)} purged_mfr_shm={removed_shm} pruned_swaglog={removed_swag}", flush=True)
PY
