#!/bin/bash
# 启动 openpilot 完整系统 + 回放实际采集的 LEXUS ES TSS2 CAN 数据 + Python 双摄
# 用法: bash replay_lexus_py.sh

# 清理残留进程 (上一轮没退干净的)
# 注意: camerad 的 argv0 是 "./camerad", 不含 "openpilot.", 必须单独 pkill -x,
# 否则残留 camerad 独占 /dev/video* -> 新 replay 的 camerad VIDIOC_S_FMT=EBUSY
# -> "Failed to set format" -> modeld 收不到图像帧 -> plan/path 恒定不动。
pkill -f "manager\.py" 2>/dev/null || true
pkill -f "replay_data" 2>/dev/null || true
pkill -9 -x "camerad" 2>/dev/null || true
pkill -9 -f "openpilot\." 2>/dev/null || true
pkill -9 -x "ui" 2>/dev/null || true
sleep 2

# USB 设备权限和录像目录
sudo chmod -R 777 /dev/bus/usb/* 2>/dev/null
sudo mkdir -p /home/op/videos && sudo chmod 777 /home/op/videos

# ========== 配置 ==========
# 采集目录可能放在 ~/can_recordings, 也可能放在 old comma 的 realdata 下.
# 可用 COLLECTED_DIR=... bash replay_lexus.sh 覆盖.
DEFAULT_COLLECTED_DIR="/home/dengjian/can_recordings/20260521_075751"
if [ ! -d "$DEFAULT_COLLECTED_DIR" ]; then
  DEFAULT_COLLECTED_DIR="/home/dengjian/.commaspold/media/0/realdata/can_recordings/20260521_075751"
fi
COLLECTED_DIR="${COLLECTED_DIR:-$DEFAULT_COLLECTED_DIR}"

if [ ! -d "$COLLECTED_DIR" ]; then
  echo "错误: 找不到采集目录: $COLLECTED_DIR"
  echo "请用 COLLECTED_DIR=/path/to/recording bash \"$0\" 指定"
  exit 1
fi

OP_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
export PARAMS_ROOT="$OP_DIR/params"
export LOG_ROOT="$OP_DIR/.comma"
export BIG=1

cd "$OP_DIR" || exit 1
source .venv/bin/activate

if [ -n "$PYTHONPATH" ]; then
  export PYTHONPATH="$OP_DIR:$OP_DIR/msgq_repo:$PYTHONPATH"
else
  export PYTHONPATH="$OP_DIR:$OP_DIR/msgq_repo"
fi

# 回放发布器进程
REPLAY_PID=""
cleanup() {
  local exit_code=$?
  if [ -n "$REPLAY_PID" ] && kill -0 "$REPLAY_PID" 2>/dev/null; then
    echo "停止回放发布器..."
    kill "$REPLAY_PID" 2>/dev/null
    wait "$REPLAY_PID" 2>/dev/null
  fi
  echo "退出代码: $exit_code"
}
trap cleanup EXIT

# ========== 传感器检测 ==========
run_sensor_check() {
    echo ""
    echo "========== CH347 传感器检测和驱动修复 =========="
    echo "检测 CH347 传感器状态..."
    if [ -f "$OP_DIR/fix_ch347.py" ]; then
        echo "运行传感器检测和修复工具..."
        sudo python3 "$OP_DIR/fix_ch347.py"
        if [ $? -ne 0 ]; then
            echo "警告: 传感器检测失败，尝试继续启动..."
        fi
    else
        echo "警告: fix_ch347.py 不存在，跳过传感器检测..."
    fi
}

# ========== 摄像头检测 ==========
detect_cameras() {
    local camera_road="/dev/camera_road"
    local camera_wide="/dev/camera_wide"
    local front_road="/dev/front_road"
    local front_wide="/dev/front_wide"
    local back_road="/dev/back_road"
    local back_wide="/dev/back_wide"

    if [[ -L "$camera_road" ]] && [[ -L "$camera_wide" ]]; then
        echo "检测到摄像头组: camera_road + camera_wide (笔记本 Type-C Hub)"
        ROAD_DEV=$(readlink -f "$camera_road")
        WIDE_DEV=$(readlink -f "$camera_wide")
    elif [[ -L "$front_road" ]] && [[ -L "$front_wide" ]]; then
        echo "检测到前面摄像头组: front_road + front_wide"
        ROAD_DEV=$(readlink -f "$front_road")
        WIDE_DEV=$(readlink -f "$front_wide")
    elif [[ -L "$back_road" ]] && [[ -L "$back_wide" ]]; then
        echo "检测到后面摄像头组: back_road + back_wide"
        ROAD_DEV=$(readlink -f "$back_road")
        WIDE_DEV=$(readlink -f "$back_wide")
    else
        echo "未检测到摄像头符号链接"
        echo "将使用默认 video 索引 (ROAD_CAM=0)"
        export ROAD_CAM=0
      #  export WIDE_CAM=2
        return
    fi

    ROAD_CAM="${ROAD_DEV##*/video}"
    unset WIDE_CAM
    export ROAD_CAM 
    echo "ROAD_CAM=${ROAD_CAM} (设备: ${ROAD_DEV})"
  #  echo "WIDE_CAM=${WIDE_CAM} (设备: ${WIDE_DEV})"
}

# ========== 环境变量 ==========
setup_env() {
    unset USE_USBCAM
    export USE_CPP_CAMERA=1

    # 视频日志(fcamera.hevc / qcamera.ts)默认关闭: 一段录像就有 1 GB 以上,
    # 回放和调 CAN 只需要 rlog/qlog。要留录像时用 VIDEO_LOG=1 bash replay_lexus.sh。
    export VIDEO_LOG="${VIDEO_LOG:-0}"
    export NO_DM=1
    export USE_QT_UI=1
    export IMU_LOGGING_ENABLED=0
    export ROAD_CAM="$ROAD_CAM"
    # 像素格式: auto = 优先 YUYV, 帧率不足自动回退 MJPEG; 可改为 mjpeg 强制 MJPEG
    export CAM_PIX_FMT=mjpeg
    if [ -n "$WIDE_CAM" ]; then
        export WIDE_CAM="$WIDE_CAM"
    fi
    export ROAD_CAM_FRAMERATE=20
    export FINGERPRINT="LEXUS_ES_TSS2"
    export SKIP_FW_QUERY=1
    export NOBOARD=1
    export BLOCK="${BLOCK},pandad"
}

# ========== 主流程 ==========
echo "========== 传感器检测 =========="
run_sensor_check

echo ""
echo "========== 摄像头检测 =========="
detect_cameras

echo ""
echo "========== 环境设置 =========="
setup_env

echo ""
echo "========== 启动 CAN 数据回放: $COLLECTED_DIR =========="
export FAKE_PANDA_SAFETY_MODEL="toyota"
python3 "$OP_DIR/openpilot/tools/sim/replay_data.py" --data-dir "$COLLECTED_DIR" &
REPLAY_PID=$!
sleep 2

# 预置车辆指纹
python3 -c "
from openpilot.common.params import Params
import json
p = Params()
bundle = {'platform': 'LEXUS_ES_TSS2'}
p.put('CarPlatformBundle', bundle)
print('[replay_lexus] Set fingerprint: LEXUS_ES_TSS2')
"

echo ""
echo "========== 启动 openpilot =========="
openpilot/system/manager/manager.py
