#!/usr/bin/env bash
# 设备(Orin/BYD)常规台架启动: deploy-env + opbridge 相机 + manager(前台)。
# 与 PC 版 launch_pc.sh 的区别:
#   - 环境来自 /applog/sunnypilot/deploy-env.sh(venv/PARAMS_ROOT/LOG_ROOT/TMPDIR 都在 /applog)
#   - 相机是 BYD GMSL: 帧流由 op-bridge.service(VisionIpcServer("camerad")) 提供,
#     原生 camerad 会重复建同名 VisionIpc, 默认 BLOCK 掉(chffrplus 的相机链路在本机不存在)
#   - 台架无 panda(CAN 控制走 MFR/NOA 对接), 默认 BLOCK pandad; 接了 CH347 也请走 replay
#   常规:  bash tools/bench/launch_device.sh
#   追加屏蔽: EXTRA_BLOCK=foo bash tools/bench/launch_device.sh
set -e

# 孤儿清扫(关键!): 上一代 manager 若被 kill -9 / ssh 掉线打断, 它 fork 出的子进程
# (byd_sensor_bridge / logmessaged / ui ...)会存活并继续占住 msgq publisher。
# 新 manager 主循环第一次 pm.send('managerState') 就会抛
# msgq._ipc.MultiplePublishersError(Address already in use), 而该异常被
# manager.py 的 `except Exception` 吞掉后 main() 正常返回 -> sys.exit(0),
# 表现为"manager 三四十秒静默秒退、无任何报错"(设备 m.log 实证)。
# 模式 openpilot[/.] 同时覆盖 python 模块名(openpilot.xxx)与路径(openpilot/xxx)。
sweep_orphans() {
  pkill -f 'openpilot[/.]|manager\.py|replay_data\.py' 2>/dev/null || true
  sleep 2
  pkill -9 -f 'openpilot[/.]|manager\.py|replay_data\.py' 2>/dev/null || true
  sleep 1
}

OP_DIR="$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)"   # tools/bench/ -> 仓库根

# --- root: msgq shm 权限与 /userdata/cambridge/sensors 属主决定 manager 必须 root ---
if [ "$(id -u)" != "0" ]; then
  echo "[launch_device] 需要 root(msgq/cambridge), 重新以 sudo 启动..."
  exec sudo -E env PATH="$PATH" HOME="$HOME" bash "$0" "$@"
fi

source /applog/sunnypilot/deploy-env.sh
cd "$OP_DIR"

# build 元数据: manager_init 需要 BASEDIR/build.json 或 BASEDIR/.git;
# 设备是文件级部署(无 .git), 台架构建也不产 build.json, 这里生成一次默认值。
if [ ! -f "$OP_DIR/build.json" ] && [ ! -d "$OP_DIR/.git" ]; then
  cat > "$OP_DIR/build.json" <<'JSON'
{"channel": "master", "openpilot": {"version": "sunnypilot-bench", "release_notes": "", "git_commit": "bench", "git_origin": "local", "git_commit_date": "unknown", "build_style": "user"}}
JSON
  echo "[launch_device] 生成默认 build.json"
fi

# manager 单例(两个 manager = 两份日志刷爆 /applog + managerState 双 publisher 秒退)
if pgrep -f "system/manager/manager.py" > /dev/null; then
  echo "错误: manager 已在跑: $(pgrep -af 'system/manager/manager.py' | tr '\n' ' ')"
  echo "先停掉: pkill -f 'system/manager/manager.py'"
  exit 1
fi

# 清掉上一轮残留的托管子进程/回放进程(见 sweep_orphans 注释)
sweep_orphans
trap sweep_orphans EXIT

# 相机帧流: opbridge(systemd)。没起来就没有图像帧, modeld 空转。
if ! systemctl is-active --quiet op-bridge.service; then
  echo "警告: op-bridge.service 未运行, 相机无帧。拉起中..."
  systemctl start op-bridge.service || true
fi

# 子模块软链(chffrplus 同款, 幂等): PYTHONPATH 顶层导入名
for pair in "msgq_repo/msgq msgq" "opendbc_repo/opendbc opendbc" \
            "rednose_repo/rednose rednose" "teleoprtc_repo/teleoprtc teleoprtc" \
            "tinygrad_repo/tinygrad tinygrad"; do
  set -- $pair
  [ -e "$1" ] && ln -sfn "$1" "$2"
done
export PYTHONPATH="$OP_DIR"

# raylib UI 经 ssh+sudo 时需要显式 DISPLAY
export DISPLAY="${DISPLAY:-:99}"

# 台架默认屏蔽: pandad(无硬件) camerad(opbridge 供帧, 见文件头)
#               updated(设备无 .git, updated.py set_params 必抛 UnknownKeyName)
export BLOCK="pandad,camerad,updated${EXTRA_BLOCK:+,$EXTRA_BLOCK}"
export VIDEO_LOG="${VIDEO_LOG:-0}"     # fcamera.hevc 一分钟 1G+, /applog 只剩几 G
export NO_DM="${NO_DM:-1}"

echo "[launch_device] OP_DIR=$OP_DIR BLOCK=$BLOCK DISPLAY=$DISPLAY"
echo "[launch_device] PARAMS_ROOT=$PARAMS_ROOT LOG_ROOT=$LOG_ROOT"
exec python3 openpilot/system/manager/manager.py
