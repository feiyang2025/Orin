#!/bin/sh
# 重启后重新挂载两个持久配置（由 cambridge-cfg.service 在 cameraAccess 之前调用）
P=/userdata/openpilot/cam
PLAT=/opt/camcfg/cameraAccess_platform_config.json
CFG=/dimw/config/cameraAccess/cameraAccess_config_mr_x2.json

log() { echo "[cambridge-cfg] $*"; }

if [ ! -f "$P/platform_config.json" ]; then log "MISSING $P/platform_config.json"; exit 1; fi
if [ ! -f "$P/cameraAccess_config_mr_x2.json" ]; then log "MISSING $P/cameraAccess_config_mr_x2.json"; exit 1; fi

mountpoint -q "$PLAT" && { umount "$PLAT" && log "old platform bind removed"; } || log "platform had no bind"
mount --bind "$P/platform_config.json" "$PLAT" && log "bind platform OK" || { log "bind platform FAIL"; exit 1; }

mountpoint -q "$CFG" && { umount "$CFG" && log "old config bind removed"; } || log "config had no bind"
mount --bind "$P/cameraAccess_config_mr_x2.json" "$CFG" && log "bind config OK" || { log "bind config FAIL"; exit 1; }

log "verify:"
python3 - <<'PY'
import json
a = json.load(open("/opt/camcfg/cameraAccess_platform_config.json"))
print("  platform X2-MR:", any(e.get("platformName") == "X2-MR" for e in a["platformConfig"]))
b = json.load(open("/dimw/config/cameraAccess/cameraAccess_config_mr_x2.json"))
print("  modules:", [(m["cameraID"], m["pipelineID"]) for bl in b["deviceBlocks"] for m in bl["cameraModules"]])
print("  nito:", b["IspNitoConfigPath"])
PY
log "all binds ready"
# imageCodec 配置 bind（追加以启用 sensor 2/3 的 yuv 输出）
IC=/dimw/config/imageCodec/cameraImageCodec_config_mr_x2.json
if [ -f "$P/cameraImageCodec_config_mr_x2.json" ]; then
  mountpoint -q "$IC" && umount "$IC"
  mount --bind "$P/cameraImageCodec_config_mr_x2.json" "$IC" && log "bind imageCodec OK" || log "bind imageCodec FAIL"
fi
# NITO 校准覆盖层 bind（幂等：若已挂载则跳过）
NITO_SRC=/userdata/openpilot/cam/nito_ov08b_bind
NITO_DST=/opt/isp/lc/OV08B
if mountpoint -q "$NITO_DST"; then
  log "nito bind already present, skip"
else
  if [ -d "$NITO_SRC" ]; then
    mount --bind "$NITO_SRC" "$NITO_DST" && log "bind nito OK" || log "bind nito FAIL"
  else
    log "WARN: $NITO_SRC not found, skip nito bind"
  fi
fi
