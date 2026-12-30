# BYD Orin · sunnypilot / openpilot

2026-12-21 控制域源码快照，目录沿用设备上的相对路径。此仓库不包含完整设备镜像。

| 路径 | 内容 |
| --- | --- |
| `userdata/sunnypilot/` | 启动脚本、openpilot、BYD 适配、推理服务与依赖源码 |
| `userdata/sunnypilot/openpilot/sunnypilot/es200_display/` | 7000 / 7001 共享投屏、Canvas、CUDA、VIC、IEP |
| `etc/systemd/system/` | 服务、定时器和覆盖配置 |
| `userdata/cambridge/` | 相机与传感器桥接 |
| `userdata/tegra_proxy/` | 代理程序，证书和私钥由设备单独配置 |
| `userdata/scripts/` | 启动、监测和 Wi-Fi 恢复脚本 |

## 本次版本

BigVIEW TensorRT 路径增加双相机 DMA 和 Warp 到 FP16 共享输入直写。启动 modeld 前可分别设置 `ORIN_CAMERA_DMA=0`、`ORIN_WARP_DIRECT=0` 关闭。其他模型保持原路径。另含导航输入保护、投屏按需退出、Canvas 共享内存与 Wi-Fi 锁修复。

Orin 隔离台架完成 100 帧同帧输入比对、64 帧递归输出比对和双路短测。正式冷启动与道路表现待验证。未启用 NOA。部署前应核对硬件、运行环境、标定和实际服务配置。

## 依赖和校验

- 从仓库根目录运行 `sha256sum -c RELEASE.sha256` 核对本次修复文件。
- 大型权重、ONNX 和 TensorRT 引擎需在设备侧单独提供。已有本地文件的摘要见 `MODEL_ASSETS.sha256`。该清单不保证覆盖设备所有运行依赖。
- 保留部分 ARM64 组件与 Warp 资源。虚拟环境、工具链、系统库、其他编译产物及第三方运行服务需另行准备。原有子项目按本地源码快照纳入，未绑定旧 LFS 服务器。
- 不含行程、用户参数、设备密钥和调试私钥。公开版 hwmon 只使用系统账号验证，已移除固定凭据回退。
- 各子项目保留各自的许可和说明，参见 `userdata/sunnypilot/` 下的 LICENSE、LICENSE.md 和 README.md。

## 2026-12-30 更新

- **BigVIEW 混合精度优化（`big_fp16_opt.plan`）**：
  - 定位并修复 `map_encoder` 尾部 `stages.3.blocks.{0,1}` FP16 溢出（`conv2d_56=73,420`、`add_47=69,700`）：使用 `rescale_map_tail.py` 做 `2^-5` 精确幂次缩放并同步缩放 `layer_norm_56/57` 的 `eps`。
  - 锁定 `map_encoder`、`vision.stages.3 + head` 及全部 120 个 LayerNorm 为 FP32（`--obey`），其余保持 FP16 cuBLAS/CASK。
  - 引擎体积 `1584.0 MB → 1039.9 MB`（`-34.4%`），激活显存 `226.8 MB → 125.5 MB`（`-44.7%`），CUDA Graph 中位数 `24.897 ms → 18.537 ms`（`+25.5%`），`modeld` 端到端 `p50` `27.63 ms → 21.26 ms` / `max` `38.24 ms → 28.15 ms`，三场景 A/B 门禁 `PASS`（`min_cos >= 0.999998`，`0 NaN/Inf`）。
  - 复现脚本位于 `userdata/sunnypilot/tmpwork/trt_opt_scripts/`（不含 `.plan` / `.onnx` / `timing.cache`）。
- **Web UI 模型页 `FP16 / FP32` 一键切换**：
  - 在 `carrot_web`「模型」页的 BigVIEW 卡片新增 `FP16 混合` / `FP32 原始` 按钮，动态更新实时生效引擎标题。
  - 联动 `trt_shm_daemon.py`、`trt_runner.py`、`warp_bridge.py`（`expected_plan_for()`），双向切换约 3s 且均保持 `dma=True direct=True` 零拷贝。
- **全链路工程优化**：8 缓冲 `opbridge`、TRT 守护与红绿灯/障碍物检测修复、导航输入保护、日志轮转（`byd-log-maintenance.{service,timer}` + `/etc/logrotate.d/byd-openpilot`）与看门狗收敛。
- **隐私与密钥排除**：严格排除 `userdata/rtk_client/`、`userdata/rtk_kit/`、`userdata/carrot-byd-road-refresh/`、`userdata/frp/`、`amap_config.json`、`start_vnc.sh`、私钥与模型权重；保留仓库公开脱敏版 `hwmon.py`。
