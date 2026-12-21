#!/bin/bash
# 重建 §15/§16 相机配置持久副本(/userdata/openpilot/cam, 2026-12-13 事故中丢失), 规格严格按
# opt_section15/16.md。幂等: 每次都从 OEM 原件重新生成。
set -u
mkdir -p /userdata/openpilot/cam
export TMPDIR=/applog/sunnypilot/tmp

/applog/sunnypilot/.venv/bin/python3 - <<'PY'
import copy, json

# 1) platform_config.json: clone X2-SR entries as X2-MR
pc = json.load(open("/opt/camcfg/cameraAccess_platform_config.json"))
if not any(e.get("platformName") == "X2-MR" for e in pc["platformConfig"]):
    for e in [x for x in pc["platformConfig"] if x.get("platformName") == "X2-SR"]:
        n = copy.deepcopy(e)
        n["platformName"] = "X2-MR"
        pc["platformConfig"].append(n)
json.dump(pc, open("/userdata/openpilot/cam/platform_config.json", "w"), ensure_ascii=False, indent=2)
print("platform_config.json: entries =", len(pc["platformConfig"]))

# 2) cameraAccess_config_mr_x2.json: 2 路裁剪 + pipelineID 8/10 + narrow inenc + nito 路径
ca = json.load(open("/dimw/config/cameraAccess/cameraAccess_config_mr_x2.json"))
ca["IspNitoConfigPath"] = "/opt/isp/"
KEEP = {"cameraFrontRight": 8, "cameraFrontNarrow": 10}
kept = []
for bl in ca.get("deviceBlocks", []):
    mods = []
    for m in bl.get("cameraModules", []):
        cid = m.get("cameraID")
        if cid in KEEP:
            m["pipelineID"] = KEEP[cid]
            m["enableFlag"] = True
            if cid == "cameraFrontNarrow" and "ipc-access-narrow-inenc" not in m.get("ipcNames", []):
                m["ipcNames"] = m.get("ipcNames", []) + ["ipc-access-narrow-inenc"]
            mods.append(m)
    bl["cameraModules"] = mods
    kept.extend(mods)
assert len(kept) == 2, "expect exactly 2 modules, got %d" % len(kept)
json.dump(ca, open("/userdata/openpilot/cam/cameraAccess_config_mr_x2.json", "w"), ensure_ascii=False, indent=2)
print("cameraAccess cfg: modules =", [(m["cameraID"], m["pipelineID"]) for m in kept], "nito =", ca["IspNitoConfigPath"])

# 3) cameraImageCodec_config_mr_x2.json: sensor 2/3 yuv 通道启用
ic = json.load(open("/dimw/config/imageCodec/cameraImageCodec_config_mr_x2.json"))
n = 0
for cfg in ic["ImageCodecConfig"]:
    if cfg.get("sensorId") in (2, 3):
        for ch in cfg.get("codecChannelList", []):
            ch["enableFlag"] = True
            ch["encodeFormat"] = "yuv"
            ch["outputFrameRate"] = 10
            ch["enablePumpFrame"] = "every_hundred"
            n += 1
assert n == 2, "expect 2 channels, got %d" % n
json.dump(ic, open("/userdata/openpilot/cam/cameraImageCodec_config_mr_x2.json", "w"), ensure_ascii=False, indent=2)
print("imageCodec cfg: yuv channels enabled =", n)
print("CFG_BUILD_OK")
PY
[ $? -eq 0 ] || { echo "CFG_BUILD_FAIL"; exit 1; }

# bind 挂载(bind_cfgs.sh 自带校验输出)
sh /userdata/cambridge/bind_cfgs.sh || { echo "BIND_FAIL"; exit 1; }

# 确认三个 bind 都挂上了
mount | grep -E "camcfg/cameraAccess_platform_config.json|cameraAccess_config_mr_x2.json|cameraImageCodec_config_mr_x2.json" | sed 's/ on / -> /'
echo REBUILD_DONE
