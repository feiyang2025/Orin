#!/bin/bash
# 设备版 launch_pc.sh: Orin/BYD 车机上直接启动 openpilot manager（支持手动运行与 systemd 开机自启）。
# 与 PC 版 launch_pc.sh 的差别只有 3 处:
#   1. 虚拟环境: /userdata/sunnypilot/.venv -> /applog/sunnypilot/.venv (软链, 直接 activate)
#   2. 相机: BYD GMSL 由 op-bridge.service 写入 VisionIPC("camerad"),
#      没有 USB/CH347; 原生 camerad 会重复建 VisionIpcServer, 用 BLOCK 屏蔽
#   3. param/日志位置: PARAMS_ROOT=/applog/sunnypilot/params, LOG_ROOT=/applog/sunnypilot/realdata
# 用法: bash launch_pc.sh
#       EXTRA_BLOCK=foo bash launch_pc.sh   # 追加屏蔽进程
#       FORCE_PANDA=1 bash launch_pc.sh     # 强制启用 pandad

# ===== 环境位置 (设备) =====
# systemd 以 root 启动时 HOME=/root 位于只读根分区 /, 必须重定向到可写路径
export HOME="${HOME:-/home/nvidia}"
[ "$HOME" = "/root" ] && export HOME="/home/nvidia"
export PARAMS_ROOT="${PARAMS_ROOT:-/applog/sunnypilot/params}"
export LOG_ROOT="${LOG_ROOT:-/applog/sunnypilot/realdata}"
export TMPDIR="${TMPDIR:-/applog/sunnypilot/tmp}"
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-/applog/sunnypilot/cache}"
export COMMA_CACHE="${COMMA_CACHE:-/applog/sunnypilot/comma_cache/}"
export HCQ_RUNTIME_DEV="${HCQ_RUNTIME_DEV:-CPU:CLANG}"
export LLVM_PATH="${LLVM_PATH:-/userdata/toolchain/usr/lib/aarch64-linux-gnu/libLLVM-10.so}"
mkdir -p "$TMPDIR" "$XDG_CACHE_HOME" "$COMMA_CACHE" "$PARAMS_ROOT" "$LOG_ROOT" 2>/dev/null || true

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

OP_DIR=$(dirname "$(readlink -f "$0")")
cd "$OP_DIR"

# manager/桥需 root: byd 桥写 /userdata/cambridge/sensors(root 属主), msgq shm 权限
if [ "$(id -u)" != "0" ]; then
    echo "[launch] 需要 root, 重新以 sudo 启动..."
    # LD_LIBRARY_PATH 必须显式传: sudo 默认清洗 LD_* 变量
    exec sudo -E env PATH="$PATH" HOME="$HOME" LD_LIBRARY_PATH="$LD_LIBRARY_PATH" \
      GIT_EXEC_PATH="$GIT_EXEC_PATH" bash "$0" "$@"
fi

# manager 自己不会拦第二个实例, 起两个就是两份日志(每个 loggerd 都写一条完整路线),
# 磁盘涨得飞快。这里先挡住, 确认要重来一遍就自己 pkill。
if pgrep -f "system/manager/manager.py" > /dev/null; then
    echo "错误: 已经有一个 openpilot manager 在跑了 (pid: $(pgrep -f 'system/manager/manager.py' | tr '\n' ' '))"
    echo "先停掉它: pkill -f 'system/manager/manager.py'"
    exit 1
fi

# Under systemd, KillMode=control-group already owns the previous manager and its children.
# Do not signal the separate web UI or display services during a model recovery.
if [ -z "${INVOCATION_ID:-}" ]; then
  # 上一代 manager 被 kill -9 后, 它 fork 的子进程(byd_sensor_bridge 等)会存活并占住
  # msgq publisher; 新 manager 第一次 pm.send('managerState') 抛 MultiplePublishersError,
  # 被 manager 的 except Exception 吞掉后 sys.exit(0), 表现为无报错的静默秒退。
  # 所以清扫要连托管子进程一起杀干净。
  pkill -f 'openpilot[/.]|manager\.py' 2>/dev/null || true
  sleep 2
  pkill -9 -f 'openpilot[/.]|manager\.py' 2>/dev/null || true
  trap 'pkill -9 -f "openpilot[/.]|manager\.py" 2>/dev/null' EXIT
fi

# 相机: BYD GMSL 帧流(op-bridge.service), 没起来 modeld 就没有图像帧
if ! systemctl is-active --quiet op-bridge.service; then
    echo "警告: op-bridge.service 未运行, 相机无帧。拉起中..."
    systemctl start op-bridge.service || true
    sleep 2
fi

# TensorRT 守护进程 (BigVIEW 主模型 + obs/tl 辅模型): 若已安装但未启动则自动拉起
for _trt_unit in trt-daemon-bigview.service trt-daemon-obs.service trt-daemon-tl.service; do
    if systemctl list-unit-files "$_trt_unit" >/dev/null 2>&1; then
        if ! systemctl is-active --quiet "$_trt_unit"; then
            echo "[launch] $_trt_unit 未运行, 拉起中..."
            systemctl start "$_trt_unit" || true
            sleep 1
        fi
    fi
done
# Type=simple can be active before TensorRT has loaded its engine. Pass the
# path to manager now, so future modeld children can discover late readiness.
if systemctl is-active --quiet trt-daemon-bigview.service || [ -f /dev/shm/op_trt_big_meta.json ]; then
    export TRT_MODEL_META="${TRT_MODEL_META:-/dev/shm/op_trt_big_meta.json}"
    echo "[launch] TensorRT 候选路径 TRT_MODEL_META=$TRT_MODEL_META"
fi

# manager_init 需要 build.json 或 .git; 设备是文件级部署(无 .git), 生成一次默认值
if [ ! -f "$OP_DIR/build.json" ] && [ ! -d "$OP_DIR/.git" ]; then
    cat > "$OP_DIR/build.json" <<'JSON'
{"channel": "master", "openpilot": {"version": "sunnypilot-bench", "release_notes": "", "git_commit": "bench", "git_origin": "local", "git_commit_date": "unknown", "build_style": "user"}}
JSON
    echo "[launch] 生成默认 build.json"
fi

# Read Linux USB descriptors only. Do not open or reset the Panda here.
panda_usb_present() {
    local dev vid pid authorized
    for dev in /sys/bus/usb/devices/*; do
        [[ -r "$dev/idVendor" && -r "$dev/idProduct" ]] || continue
        read -r vid 2>/dev/null < "$dev/idVendor" || continue
        read -r pid 2>/dev/null < "$dev/idProduct" || continue
        case "${vid,,}:${pid,,}" in
            bbaa:ddcc|3801:ddcc|bbaa:ddee|3801:ddee|0483:df11)
                read -r authorized 2>/dev/null < "$dev/authorized" || continue
                [[ "$authorized" == 1 ]] && return 0
                ;;
        esac
    done
    return 1
}

setup_env() {
    # The hub can enumerate Panda after launch_pc.sh starts. Retry only at startup.
    local _panda_block="" poll=0
    if [ "${FORCE_PANDA:-0}" = "1" ]; then
        echo "[launch] FORCE_PANDA=1，沿用原有 pandad 启动设置"
    else
        until panda_usb_present; do
            if (( poll >= 40 )); then
                _panda_block="pandad,"
                echo "[launch] 等待 10 秒未检测到 USB Panda，本次屏蔽 pandad"
                break
            fi
            if (( poll == 0 )); then
                echo "[launch] 等待 USB Panda 枚举，最多 10 秒"
            fi
            sleep 0.25
            (( ++poll ))
        done
        if [[ -z "$_panda_block" ]]; then
            echo "[launch] 检测到 USB Panda，启用 pandad（重试 ${poll} 次）"
        fi
    fi

    # 屏蔽项: camerad 帧由 opbridge 供(见文件头);
    # updated 设备无 .git 必抛 UnknownKeyName(UpdaterTargetBranch);
    # webrtcd 的 libdatachannel 未装进 venv, 起一次崩一次; micd/soundd: 设备无 PortAudio
    export BLOCK="${_panda_block}camerad,updated,webrtcd,micd,soundd${EXTRA_BLOCK:+,$EXTRA_BLOCK}"

    if systemctl is-active --quiet carrot-webui.service; then
        export BLOCK="$BLOCK,carrotWeb"
    fi

    # 视频日志(fcamera.hevc)默认关闭: 开一分钟就能写出 1 GB 以上, /applog 空间有限。
    export VIDEO_LOG="${VIDEO_LOG:-0}"

    export NO_DM="${NO_DM:-1}"
    export BIG=1
    export PYTHONUNBUFFERED=1

    # 无头模式: 协议/训练/sunnylink consent 由 manager_init 代答成"已同意/已完成"
    # (见 openpilot/sunnypilot/system/headless.py), 不然 hardwared 一直 Startup blocked,
    # started 永远 False, card/controlsd 不启动 -> 没有 carParams/carState
    export HEADLESS="${HEADLESS:-1}"

    # raylib UI 经 ssh+sudo 或 systemd 启动时需要显式 DISPLAY (:99 无头渲染)
    export DISPLAY="${DISPLAY:-:99}"
}

echo "========== 启动准备 =========="
setup_env
source .venv/bin/activate

# 模型后端检查: 随文件部署整树 rsync 过来的 pkl/warp 可能是别的机器(CL/AMD)编的旧产物,
# 在 Orin 上加载就是"warp 还在用旧 CL"。ensure_stock_models 检测产物内嵌设备,
# 不匹配自动重编(需要 NVRTC_PATH/clang, 见文件头), 并打印本机后端作为 DEV。
echo "========== 模型后端检查/准备 =========="
MODEL_DEV=$(python3 -m openpilot.selfdrive.modeld.ensure_stock_models --camera 1920x1080 | tail -1)
export DEV="${MODEL_DEV:-${DEV:-CUDA}}"
echo "[launch] 模型后端: DEV=$DEV"

echo ""
echo "========== 启动 openpilot (BYD GMSL 相机 via opbridge) =========="
echo "PARAMS_ROOT=$PARAMS_ROOT LOG_ROOT=$LOG_ROOT BLOCK=$BLOCK DISPLAY=$DISPLAY HEADLESS=$HEADLESS"
python3 openpilot/system/manager/manager.py
