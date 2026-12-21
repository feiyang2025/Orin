#!/bin/bash
# 设备版 replay: 启动 openpilot 完整系统 + 回放实际采集的 LEXUS ES TSS2 CAN 数据。
# 与 PC 版 replay_lexus_py.sh 的差别只有 4 处:
#   1. 虚拟环境: source .venv/bin/activate (软链到 /applog/sunnypilot/.venv)
#   2. 相机: BYD GMSL 由 op-bridge.service 写入 VisionIPC("camerad"),
#      无 CH347/USB 相机逻辑; 原生 camerad 用 BLOCK 屏蔽
#   3. param/日志位置: PARAMS_ROOT=/applog/sunnypilot/params, LOG_ROOT=/applog/sunnypilot/realdata
#   4. 采集目录: COLLECTED_DIR 默认 /applog/sunnypilot/can_recordings/20260521_075751
# 用法: bash replay_lexus_py.sh
#       COLLECTED_DIR=/applog/sunnypilot/can_recordings/20260520_210614 bash replay_lexus_py.sh
#       PLATFORM=LEXUS_ES_TSS2 SPEED=2.0 bash replay_lexus_py.sh   # SPEED 默认 1.0, 播完即停加 NOLOOP=1

# ===== 环境位置 (设备) =====
export PARAMS_ROOT="${PARAMS_ROOT:-/applog/sunnypilot/params}"
export LOG_ROOT="${LOG_ROOT:-/applog/sunnypilot/realdata}"
export TMPDIR="${TMPDIR:-/applog/sunnypilot/tmp}"
# byd_map_bridge 需要的 OEM MFR 库路径: glibc 启动时缓存 LD_LIBRARY_PATH, 而桥在
# manager 托管(fork)下不能自行 re-exec(会再拉起一个 manager), 必须 manager 环境先带齐
export LD_LIBRARY_PATH="/app/algorithm/deploy/common/lib:/app/algorithm/deploy/modules/map_provider/lib:/dimw/lib:/dimw/lib/obs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
# ===== GPU 后端 (tinygrad) =====
# Orin/L4T: Device.DEFAULT 找不到 libcuda 就按 ALL_DEVICES 顺序落到 CL
# (L4T 自带 NVIDIA OpenCL ICD, 台架上并不工作)。本设备镜像 libcuda 在 /usr/lib
# (ldconfig 可见), nvrtc 在 /usr/local/cuda/lib64(tinygrad 的搜索清单不含它,
# 缺了编译期报 failed to load library nvrtc)。Tegra 判定必须带 device-tree:
# 本镜像 /etc/nv_tegra_release 被裁了, 只有 compatible=nvidia,tegra234。
if [ -d /usr/lib/aarch64-linux-gnu/tegra ]; then
  export LD_LIBRARY_PATH="/usr/lib/aarch64-linux-gnu/tegra${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
if [ -d /usr/local/cuda/lib64 ]; then
  export LD_LIBRARY_PATH="/usr/local/cuda/lib64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
if [ -e /etc/nv_tegra_release ] || grep -qa nvidia,tegra /proc/device-tree/compatible 2>/dev/null; then
  export DEV="${DEV:-CUDA}"
fi
# tinygrad_tn 的 nvrtc 找库正则不接受两段点版本号(libnvrtc.so.11.4.532), 用官方
# 后门 NVRTC_PATH 直指文件; CPU 兜底 kernel 编译要 clang/gcc(设备在 toolchain shim 目录)
if [ -z "${NVRTC_PATH:-}" ]; then
  for _d in /usr/local/cuda/targets/aarch64-linux/lib /usr/local/cuda/lib64 /usr/lib/aarch64-linux-gnu/tegra; do
    _f=$(ls "$_d"/libnvrtc.so.[0-9]* 2>/dev/null | sort -V | tail -1)
    [ -n "$_f" ] && export NVRTC_PATH="$_f" && break
  done
fi
[ -x /userdata/toolchain/bin/clang ] && export PATH="/userdata/toolchain/bin:$PATH"
# hardwared 启动调 git(get_short_branch); 设备 git 是 /applog/sunnypilot/bin 里的 shim, 缺了它 hardwared 崩
export PATH="/applog/sunnypilot/bin:$PATH"
export GIT_EXEC_PATH="${GIT_EXEC_PATH:-/userdata/toolchain/usr/lib/git-core}"

# 采集目录在 /applog/sunnypilot/can_recordings, 用 COLLECTED_DIR=... 覆盖。
COLLECTED_DIR="${COLLECTED_DIR:-/applog/sunnypilot/can_recordings/20260521_075751}"
PLATFORM="${PLATFORM:-LEXUS_ES_TSS2}"
SPEED="${SPEED:-1.0}"

if [ ! -d "$COLLECTED_DIR" ]; then
  echo "错误: 找不到采集目录: $COLLECTED_DIR"
  echo "可用: $(ls "$(dirname "$COLLECTED_DIR")" 2>/dev/null | tr '\n' ' ')"
  echo "请用 COLLECTED_DIR=/path/to/recording bash \"$0\" 指定"
  exit 1
fi

OP_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"

# manager/桥需 root: byd 桥写 /userdata/cambridge/sensors(root 属主), msgq shm 权限
if [ "$(id -u)" != "0" ]; then
  echo "[replay] 需要 root, 重新以 sudo 启动..."
  # LD_LIBRARY_PATH 必须显式传: sudo 默认清洗 LD_* 变量
  exec sudo -E env PATH="$PATH" HOME="$HOME" LD_LIBRARY_PATH="$LD_LIBRARY_PATH" GIT_EXEC_PATH="$GIT_EXEC_PATH" \
    PARAMS_ROOT="$PARAMS_ROOT" LOG_ROOT="$LOG_ROOT" TMPDIR="$TMPDIR" \
    COLLECTED_DIR="$COLLECTED_DIR" PLATFORM="$PLATFORM" SPEED="$SPEED" \
    NOLOOP="${NOLOOP:-}" EXTRA_BLOCK="${EXTRA_BLOCK:-}" TRT_MODEL_META="${TRT_MODEL_META:-}" bash "$0"
fi

# 清理残留进程
# 上一代 manager 被 kill -9 后, 它 fork 的子进程(byd_sensor_bridge 等)会存活并占住
# msgq publisher; 新 manager 第一次 pm.send('managerState') 抛 MultiplePublishersError,
# 被 manager 的 except Exception 吞掉后 sys.exit(0), 表现为无报错的静默秒退。
# 所以要连托管子进程一起清(--loop 的回放进程也在此列)。
pkill -f 'openpilot[/.]|manager\.py|replay_data\.py' 2>/dev/null || true
sleep 2
pkill -9 -f 'openpilot[/.]|manager\.py|replay_data\.py' 2>/dev/null || true
sleep 1

cd "$OP_DIR" || exit 1
source .venv/bin/activate

if [ -n "$PYTHONPATH" ]; then
  export PYTHONPATH="$OP_DIR:$OP_DIR/msgq_repo:$PYTHONPATH"
else
  export PYTHONPATH="$OP_DIR:$OP_DIR/msgq_repo"
fi

# manager_init 需要 build.json 或 .git; 设备是文件级部署(无 .git), 生成一次默认值
if [ ! -f "$OP_DIR/build.json" ] && [ ! -d "$OP_DIR/.git" ]; then
  cat > "$OP_DIR/build.json" <<'JSON'
{"channel": "master", "openpilot": {"version": "sunnypilot-bench", "release_notes": "", "git_commit": "bench", "git_origin": "local", "git_commit_date": "unknown", "build_style": "user"}}
JSON
  echo "[replay] 生成默认 build.json"
fi

# 相机: BYD GMSL 帧流(op-bridge.service)
if ! systemctl is-active --quiet op-bridge.service; then
  echo "警告: op-bridge.service 未运行, 相机无帧。拉起中..."
  systemctl start op-bridge.service || true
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
  # manager 与其托管子进程一并带走, 不留孤儿占 msgq publisher(见上面清理注释)
  pkill -f "system/manager/manager.py" 2>/dev/null || true
  sleep 1
  pkill -9 -f 'openpilot[/.]|manager\.py|replay_data\.py' 2>/dev/null || true
  echo "退出代码: $exit_code"
}
trap cleanup EXIT INT TERM

setup_env() {
    # 台架屏蔽: pandad 由 fake panda(回放)替代; camerad 帧由 opbridge 供(见文件头);
    # updated 设备无 .git 必抛 UnknownKeyName(UpdaterTargetBranch);
    # webrtcd 的 libdatachannel 未装进 venv, 起一次崩一次
    # carrotWeb/byd_sensor_bridge 由 manager 进程表负责, 不做独立 systemd 服务(已 disable), 无需屏蔽
    export BLOCK="pandad,camerad,updated,webrtcd,micd,soundd${EXTRA_BLOCK:+,$EXTRA_BLOCK}"

    # fake panda 属性(replay_data.py 读取): 黑 panda + toyota 安全, 点火 ON
    export FAKE_PANDA_TYPE="blackPanda"
    export FAKE_PANDA_SAFETY_MODEL="toyota"
    export FAKE_PANDA_IGNITION="1"

    export NO_DM="${NO_DM:-1}"
    export BIG=1
    export PYTHONUNBUFFERED=1
    export DISPLAY="${DISPLAY:-:99}"

    # 无头模式: 协议/训练/sunnylink consent 由 manager_init 代答成"已同意/已完成"
    # (见 openpilot/sunnypilot/system/headless.py)
    export HEADLESS="${HEADLESS:-1}"

    # 视频日志默认关闭(1G+/分钟); 需要录像: VIDEO_LOG=1 bash replay_lexus_py.sh
    export VIDEO_LOG="${VIDEO_LOG:-0}"
}

# ========== 主流程 ==========
echo "========== 环境设置 =========="
setup_env

# ========== 指纹与模型参数 ==========
# 指纹走 sunnypilot 机制: card.py 读 CarPlatformBundle(JSON 参数, put 必须传 dict)。
echo "========== 预置车辆参数 =========="
python3 -c "
from openpilot.common.params import Params
import os
p = Params()
# 协议/训练不需要在这里置位: HEADLESS=1 时 manager_init 会代答 (sunnypilot/system/headless.py)
bundle = {'platform': '$PLATFORM', 'disable_cmd': False}
p.put('CarPlatformBundle', bundle)
# 默认 stock runner + 扁平小模型(BigVIEW tinygrad 版太慢)。设 TRT_MODEL_META 时改走
# BigVIEW + /dev/shm TRT daemon(modeld 的 trt_runner_for 接管, 实测 24.9ms):
if os.environ.get('TRT_MODEL_META'):
    p.put('ModelRunnerOverride', 1)  # custom.ModelManagerSP.Runner.tinygrad
    p.put('PcModelName', 'BigVIEW')
else:
    p.put('ModelRunnerOverride', 2)  # custom.ModelManagerSP.Runner.stock
    p.put('PcModelName', '')         # 空名字 -> modeld 使用 driving_tinygrad.pkl
p.remove('ModelRunnerTypeCache')
# CarParams 会被 bundle 变更清缓存流程删掉(脚本每次都写 CarPlatformBundle), 而台架把 updated 和
# card.py(pandad 被 fake panda 替代)都断了, 没人重写 CarParams -> modeld 永远卡在
# params.get('CarParams', block=True)(py-spy 实锤: modeld.py:407)。
# card.py 写的 CarParamsPersistent/PrevRoute 就是同一份 cp_bytes, 直接复制回来即可。
if not p.get('CarParams'):
    cp = p.get('CarParamsPersistent') or p.get('CarParamsPrevRoute')
    if cp:
        p.put('CarParams', cp)
        print('[replay] CarParams seeded from CarParamsPersistent', flush=True)
    else:
        print('[replay] WARNING: no CarParams/Persistent anywhere, modeld will block', flush=True)
# 调试时让相机和 webrtcd 在 offroad 也能起来。IsLiveStreaming 不会像
# IsDriverViewEnabled 那样阻止 onroad，适合配合台架看视频流。
p.put_bool('IsDriverViewEnabled', False)
p.put_bool('CarrotVisionEnabled', True)
if os.getenv('ENABLE_LIVESTREAM', '1') == '1':
    p.put_bool('IsLiveStreaming', True)
print('[replay] Set fingerprint: $PLATFORM', flush=True)
"
FP_RC=$?
[ "$FP_RC" -eq 0 ] || echo "[replay] FINGERPRINT BLOCK FAILED rc=$FP_RC"

# ========== 模型后端检查/准备 ==========
# 随文件部署整树 rsync 过来的 pkl/warp 可能是别的机器(CL/AMD)编的旧产物,
# 在 Orin 上加载就是"warp 还在用旧 CL"。ensure_stock_models 检测产物内嵌设备,
# 不匹配自动重编(需要 NVRTC_PATH/clang, 见文件头), 并打印本机后端作为 DEV。
MODEL_DEV=$(python3 -m openpilot.selfdrive.modeld.ensure_stock_models --camera 1920x1080 | tail -1)
export DEV="${MODEL_DEV:-${DEV:-CUDA}}"
echo "[replay] 模型后端: DEV=$DEV"

# ========== 启动 CAN 数据回放 ==========
REPLAY_ARGS="--data-dir $COLLECTED_DIR --speed $SPEED"
if [ "${NOLOOP:-0}" != "1" ]; then
  REPLAY_ARGS="$REPLAY_ARGS --loop"
fi
echo ""
echo "========== 启动 CAN 数据回放: $COLLECTED_DIR (speed=$SPEED) =========="
python3 "$OP_DIR/openpilot/tools/sim/replay_data.py" $REPLAY_ARGS &
REPLAY_PID=$!
sleep 2
if ! kill -0 "$REPLAY_PID" 2>/dev/null; then
  echo "错误: replay_data.py 启动即退出, 检查数据目录格式"
  exit 1
fi

echo ""
echo "========== 启动 openpilot =========="
# manager 启动时会清掉所有 CLEAR_ON_MANAGER_START 标志的参数(common/params.cc clearAll +
# params_keys.h: CarParams/CarParamsCache/CarParamsSP/CarParamsSPCache...)。正常车上由 card.py
# 在 onroad 转换时用真 panda 重新指纹写回; 台架没有 panda, 这些 key 永远空,
# modeld/controlsd/selfdrived/radard/plannerd 全部静默卡在 params.get(block=True)。
# 台架解法: 后台哨兵从 PERSISTENT 版本补种(block=True 的 get 每 100ms 轮询文件, 落盘即醒)。
(
  for i in $(seq 1 8); do
    sleep 5
    python3 -c "
from openpilot.common.params import Params
p = Params()
for k, src in (('CarParams', 'CarParamsPersistent'), ('CarParamsSP', 'CarParamsSPPersistent')):
    if not p.get(k):
        v = p.get(src)
        if v:
            p.put(k, v)
            print('[replay] re-seeded', k, 'from', src, flush=True)
" 2>/dev/null
  done
) &
python3 openpilot/system/manager/manager.py
