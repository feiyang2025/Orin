
---

## §16 全链路打通：cameraAccess → imageCodec → DDS(YUV) → 订阅者（2026-12-02）

### 16.1 里程碑
**第一次从 BYD 原厂链路拿到相机帧（原始 NV12 1920x1080，wide+narrow 双路）**。
完整链路：

```
OV08B40 相机 → GMSL2 → cameraAccess(SIPL+ISP, 3840x2160@30)
  → nvstream(ipc-access-*-inenc) → image-codec-server(下采样+格式转换)
  → DDS(lightdds/iceoryx 共享内存, topic: /dios/dimw/mediaProcess/imageCodec/cameraFrontWide|Narrow, type: DiData::YuvMsg)
  → 任意订阅者(官方验证工具 /dimw/test/imagecodec/imageSubTest -y)
```

### 16.2 配置改动（均持久化，bind mount 机制，umount 可回滚）

| 文件 | 持久副本 | 改动 |
|---|---|---|
| `/opt/camcfg/cameraAccess_platform_config.json` | `/userdata/openpilot/cam/platform_config.json` | 补 X2-MR 平台条目（§15） |
| `/dimw/config/cameraAccess/cameraAccess_config_mr_x2.json` | `/userdata/openpilot/cam/cameraAccess_config_mr_x2.json` | 2 路裁剪 + NITO 路径（§15）+ **narrow 增加 `ipc-access-narrow-inenc` ipcName**（§16 新增） |
| `/dimw/config/imageCodec/cameraImageCodec_config_mr_x2.json` | `/userdata/openpilot/cam/cameraImageCodec_config_mr_x2.json` | **sensorId 2/3 enableFlag=true，encodeFormat=yuv，10fps，every_hundred，didds**（§16 新增） |

`bind_cfgs.sh` 已追加上述 imageCodec bind；`cambridge-cfg.service` 开机自动挂载全部三个 bind。

### 16.3 本轮新知识（关键机制）

1. **early 通道是内部通道**：生产者启动时无条件连接 `ipc-access-*-early`（consumerType 3, enableLateAttach=0），紧随其后是 `Multicast block is setup complete` —— early 是生产者内部多播块私有，外部打开报 0x202。**不可用**。
2. **lifecycle 冒充/appName 冒充/SOME-IP 环境对 IPC 授权零影响**（§14 已证，本轮维持）。
3. **imageCodec 是被设计好的合法消费者**：生产者对 inenc 通道预建 consumer 块（consumerType 2, enableLateAttach=1），image-codec-server 一启动生产者即 `Attach consumer success ... isAttached: 1`，appName=`com.byd.systemd.imageCodec.service`。
4. **DDS 发布按需开泵**：imageCodec 收到订阅者（reader 匹配 writer）才 "open the subscriber session" 开始推流；订阅者全部退出则 close。 **订阅必须匹配类型**：h265/jpeg 通道是 `DiData::ImageMsg`，yuv 通道是 `DiData::YuvMsg`，类型不匹配永远收不到（imageSubTest -j 用 ImageMsg，-y 用 YuvMsg）。
5. **PumpFrameType**：DISABLE=0 / PUMP_FRAME_EVERY_HUNDRED_MS=1 / PUMP_FRAME_EVERY_FIFTY_MS=2（100ms/50ms 定时泵，不是每 N 帧）。yuv 模式要求 outputProtocol 必须为 didds。
6. **encodeFormat 支持值**：h264/h265/jpeg/yuv（原厂配置 7×h265、5×jpeg、1×yuv）。
7. **debug-help 需要 boost**：`LD_LIBRARY_PATH=/dimw/lib:/usr/lib` 才能跑（libboost_program_options.so.1.73.0 在 /dimw/lib）。
8. **camera-watch.service 已彻底 disable**（它每 5s 写 I2C bus0/2 与 cameraAccess 冲突；mfrlaunch 曾在 11:29 拉起它）。若需恢复：`sudo systemctl start camera-watch.service`。
9. **NV12 帧格式**：YuvMsg dataSize=3110400 = 1920×1080×1.5（NV12，无额外 padding）；ImageMsg(h265) 1080p 每帧 6~9KB（低码率）。

### 16.4 验证记录（2026-12-02 12:00-12:13）

- debug-help：`2/FrontRight 13365→13791`、`3/FrontNarrow 13365→13791`，QueTimeout=1，ICPFrameDrop=0
- imageSubTest -j（h265 期间）：narrow 收到 29 帧 ImageMsg（宽1920 高1088，实为 H265 ES，文件头 00 00 00 01 40 01）
- imageSubTest -y（yuv 期间）：**双路实时 NV12 帧**，dataSize=3110400，落盘 884MB/30s（≈9.5fps×3.1MB，符合 10fps 配置）→ 已删除
- 本地抽帧转换 NV12→PNG：wide=工作台场景清晰可辨，narrow=暗场景平滑渐变，无花屏/撕裂/坏线
- multicast（mfrlaunch 管理，cuda+enc）：重启后 fps=15.0 双路 —— 生产者发布正常

### 16.5 事故与修复记录

- **cameraAccess 崩溃循环（10:32-11:38）**：根因 = §15 三项配置随重启回滚 + 反复崩溃后 GMSL 链路 I2C 状态劣化（Port D 后挂器件 Remote I/O error）。修复 = 配置持久化 + MAX20087 供电轨断电复位（i2cset 0x00 → 0x1f, bus0+bus2 0x28 reg0x01）+ 干净单实例重启。
- **一次误删风险**：imageSubTest 落盘 2×884MB yuv，占满 /userdata 余量 —— 已删除并清理 jpegtest 目录，空间恢复 3.7G。
- **教训**：`timeout -s KILL` 杀 imageSubTest 会留下 iceoryx 僵尸 runtime 与写一半的 0 字节文件；取"最后一个文件"做样本会踩空。

### 16.6 下一步（openpilot 接入路线）

1. **写 VisionIPC 桥**（自研 C++，clang++-10 --sysroot=/userdata/toolchain）：
   - 订阅端：liblightddscom/liblightddscxx（`/dimw/lib`，头文件 `/dimw/include/ddscxx`），参照 imageSubTest 的 JpegSubscriber::yuv_sub_call_back 模式订阅两个 YuvMsg topic；
   - 发布端：`libvisionipc.a`/`libmsgq.a` 建 VisionIpcServer，流类型用 roadCameraState（wide）+ driverCameraState（narrow）或自定义 stream；
   - 帧率：先把 imageCodec outputFrameRate 提到 20-30（enablePumpFrame=every_fifty → 20Hz），注意 iceoryx mempool 容量（/dimw/config/iceoryx_X2.toml）。
2. **webui 5080 验证**：桥跑起来后，7000 端口 Web UI 的「摄像头调试」页（内嵌 5080 /camera viewer）应直接显示画面 —— 作为可视化验收。
3. **内参注入**：wide fx=1858.84 / narrow fx=7397.24（Pinhole k1-k3，3840×2160 基准；输出 1920×1080 时焦距减半）。
4. **开机编排**：cambridge-cfg.service（binds）→ cameraAccess → imageCodec → op-bridge（新 systemd 单元，After=imageCodec）。

### 16.7 相关工具位置（设备）

| 路径 | 用途 |
|---|---|
| `/dimw/test/imagecodec/imageSubTest` | 官方订阅验证（-j jpeg/h265, -y yuv, -v h265文件, -m 亮度） |
| `/userdata/cambridge/opsubtest` | imageSubTest 换名副本（避免 iceoryx runtime 重名） |
| `/oslog/dimw/file/imagecodec/dilog_ENC.log` | imageCodec 编码/订阅会话日志 |
| `/oslog/dimw/distack/dds/lightdds-image-codec-server.log` | DDS 发布者/匹配日志 |
| `/oslog/dimw/file/nvstream/dilog_came.log` | 生产者 nvstream 日志（attach 记录） |
