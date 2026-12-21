#!/usr/bin/env bash
# 设备(Orin/BYD)CAN 回放台架: replay_data.py 回放采集的 npz(假 panda) + manager。
# 与 PC 版 replay_lexus.sh 的区别:
#   - 环境来自 /applog/sunnypilot/deploy-env.sh, 数据在 /applog/sunnypilot/can_recordings
#   - 无 CH347/USB 相机逻辑: 相机帧来自 op-bridge.service(BYD GMSL), 原生 camerad BLOCK
#   - 指纹走 sunnypilot 机制: card.py 读 CarPlatformBundle 参数(不是 FINGERPRINT 环境变量)
#   - 当前 npz 录制不含 IMU, replay 不发 IMU 占位, 车机 byd_sensor_bridge 默认放行(是真数据);
#     以后录制若带 IMU(replay 会发零值占位), 用 BLOCK_BYD_IMU=1 屏蔽车机侧避免双发
# 用法: bash tools/bench/replay_device.sh                       # 默认录制目录, 循环回放
#       COLLECTED_DIR=/applog/sunnypilot/can_recordings/20260520_210614 bash tools/bench/replay_device.sh
#       PLATFORM=LEXUS_ES_TSS2 SPEED=2 NOLOOP=1 bash tools/bench/replay_device.sh
set -e

# 孤儿清扫: 见 launch_device.sh 同款注释。要点: manager 被 kill -9 后其 fork 子进程
# 存活占住 msgq publisher, 新 manager 第一次 pm.send('managerState') 抛
# MultiplePublishersError, 被 except Exception 吞掉 -> 静默 sys.exit(0)(设备 m.log 实证)。
sweep_orphans() {
  pkill -f 'openpilot[/.]|manager\.py|replay_data\.py' 2>/dev/null || true
  sleep 2
  pkill -9 -f 'openpilot[/.]|manager\.py|replay_data\.py' 2>/dev/null || true
  sleep 1
}

OP_DIR="$(cd "$(dirname "$(readlink -f "$0")")/../.." && pwd)"   # tools/bench/ -> 仓库根
COLLECTED_DIR="${COLLECTED_DIR:-/applog/sunnypilot/can_recordings/20260521_075751}"
PLATFORM="${PLATFORM:-LEXUS_ES_TSS2}"
SPEED="${SPEED:-1.0}"

if [ ! -d "$COLLECTED_DIR" ]; then
  echo "错误: 找不到采集目录: $COLLECTED_DIR"
  echo "可用: $(ls "$(dirname "$COLLECTED_DIR")" 2>/dev/null | tr '\n' ' ')"
  echo "指定: COLLECTED_DIR=/path/to/dir bash $0"
  exit 1
fi

# --- root(同 launch_device.sh: msgq 权限 + cambridge 属主) ---
if [ "$(id -u)" != "0" ]; then
  echo "[replay_device] 需要 root, 重新以 sudo 启动..."
  exec sudo -E env PATH="$PATH" HOME="$HOME" COLLECTED_DIR="$COLLECTED_DIR" \
    PLATFORM="$PLATFORM" SPEED="$SPEED" NOLOOP="${NOLOOP:-}" EXTRA_BLOCK="${EXTRA_BLOCK:-}" \
    BLOCK_BYD_IMU="${BLOCK_BYD_IMU:-}" VIDEO_LOG="${VIDEO_LOG:-0}" bash "$0"
fi

source /applog/sunnypilot/deploy-env.sh
cd "$OP_DIR"

# build 元数据(同 launch_device.sh: 设备无 .git, manager_init 必需 build.json)
if [ ! -f "$OP_DIR/build.json" ] && [ ! -d "$OP_DIR/.git" ]; then
  cat > "$OP_DIR/build.json" <<'JSON'
{"channel": "master", "openpilot": {"version": "sunnypilot-bench", "release_notes": "", "git_commit": "bench", "git_origin": "local", "git_commit_date": "unknown", "build_style": "user"}}
JSON
  echo "[replay_device] 生成默认 build.json"
fi

# 清残留: manager、回放、以及上一代 manager 遗留的托管子进程(见 sweep_orphans)
sweep_orphans

if ! systemctl is-active --quiet op-bridge.service; then
  echo "警告: op-bridge.service 未运行, 相机无帧。拉起中..."
  systemctl start op-bridge.service || true
fi

for pair in "msgq_repo/msgq msgq" "opendbc_repo/opendbc opendbc" \
            "rednose_repo/rednose rednose" "teleoprtc_repo/teleoprtc teleoprtc" \
            "tinygrad_repo/tinygrad tinygrad"; do
  set -- $pair
  [ -e "$1" ] && ln -sfn "$1" "$2"
done
export PYTHONPATH="$OP_DIR"
export DISPLAY="${DISPLAY:-:99}"
export PYTHONUNBUFFERED=1   # 台架排查: 否则 manager 的每行进程状态被块缓冲吞掉

# 台架屏蔽: pandad(被 fake panda 替代) camerad(opbridge 供帧) updated(设备无 .git)
# byd_sensor_bridge 默认放行: 当前录制(npz)不含 IMU, replay 不发占位 IMU,
# 车机 IMU 反而是真数据; 若以后录制带 IMU(replay 会发零值占位), 用
# BLOCK_BYD_IMU=1 屏蔽车机侧避免双发。
BLOCK_LIST="pandad,camerad,updated"
if [ "${BLOCK_BYD_IMU:-0}" = "1" ]; then
  BLOCK_LIST="$BLOCK_LIST,byd_sensor_bridge"
fi
export BLOCK="${BLOCK_LIST}${EXTRA_BLOCK:+,$EXTRA_BLOCK}"
export VIDEO_LOG="${VIDEO_LOG:-0}"
export NO_DM="${NO_DM:-1}"
# fake panda 属性(replay_data.py 读取): 黑 panda + toyota 安全, 点火 ON
export FAKE_PANDA_TYPE="${FAKE_PANDA_TYPE:-blackPanda}"
export FAKE_PANDA_SAFETY_MODEL="${FAKE_PANDA_SAFETY_MODEL:-toyota}"
export FAKE_PANDA_IGNITION="${FAKE_PANDA_IGNITION:-1}"

# 指纹: sunnypilot card.py 从 CarPlatformBundle(JSON)读固定平台, 不走车厂 FW 匹配
python3 - "$PLATFORM" <<'PY'
import sys

from openpilot.common.params import Params
platform = sys.argv[1]
# CarPlatformBundle 是 JSON 类型参数: 直接传 dict(params 层序列化), put(str) 会 TypeError
Params().put("CarPlatformBundle", {"platform": platform, "disable_cmd": False})
Params().put_bool("ObdMultiplexingEnabled", False)
print(f"[replay_device] CarPlatformBundle -> {platform}")
PY

REPLAY_PID=""
cleanup() {
  # 退出时带走 replay 与 manager 及其全部子进程(孤儿会让下一轮秒退)
  [ -n "$REPLAY_PID" ] && kill "$REPLAY_PID" 2>/dev/null || true
  sweep_orphans
  echo "[replay_device] 已停止 replay 与 manager"
}
trap cleanup EXIT INT TERM

REPLAY_ARGS=(--data-dir "$COLLECTED_DIR" --speed "$SPEED")
[ "${NOLOOP:-0}" = "1" ] || REPLAY_ARGS+=(--loop)

echo "[replay_device] 回放: $COLLECTED_DIR speed=$SPEED platform=$PLATFORM BLOCK=$BLOCK"
python3 openpilot/tools/sim/replay_data.py "${REPLAY_ARGS[@]}" &
REPLAY_PID=$!
sleep 2
if ! kill -0 "$REPLAY_PID" 2>/dev/null; then
  echo "错误: replay_data.py 启动即退出, 检查数据目录格式"
  exit 1
fi

echo "[replay_device] 启动 manager(前台)。观察数据可另开 ssh:"
echo "  source /applog/sunnypilot/deploy-env.sh && python3 - <<'EOF'"
echo "  import time"
echo "  from openpilot.cereal import messaging"
echo "  sm = messaging.SubMaster(['carState','carParams','controlsState','deviceState'])"
echo "  while True:"
echo "      sm.update(1000)"
echo "      print({k: sm.updated[k] for k in sm.updated}); time.sleep(1)"
echo "  EOF"
# 不能用 exec: 会替换掉 shell, trap EXIT 失效, replay_data 成孤儿
# 跳过 FW/VIN 查询：台架 BLOCK 了 pandad，无人 ack OBD multiplexing → card.py 死锁
export SKIP_FW_QUERY="${SKIP_FW_QUERY:-1}"
python3 openpilot/system/manager/manager.py
