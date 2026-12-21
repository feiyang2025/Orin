
--

## §17 相机 → openpilot 全链路落地（2026-12-02 12:42-13:45�

### 17.1 里程�
**双路相机 20fps 实时进入 openpilot VisionIPC**，webui/WebRTC 全链路可看画面�
完整链路：相机 → cameraAccess(4K@30) → nvstream(inenc) → imageCodec(yuv 1920×1080) → DDS(YuvMsg/iceoryx) → opbridge(自研，iceoryx 订阅+20fps 节流) → VisionIpcServer("camerad") → ui/webui/webrtcd�

### 17.2 实现要�

1. **绕过 lightdds 类型层**：DiData::YuvMsg 无头文件/IDL，XCDR blob 无法手写。改为**直接用 iceoryx v2 API 订阅**（`{"DDS_DI","DiData::YuvMsg","<topic>"}`），chunk 载荷即序列化数据，手工解析�
2. **YuvMsg 线格式**（chunk_dump 逆向）：[0]u32 sensorId、[8]u64 frameCount、[16/24/32/40]u64 Tsof/Teof/TSC/Texp、[48]f32 曝光[4]、[64]f32 增益[4]、[80]u64 sensorStatus、[88]u32 height、[92]u32 width、[96]u32 data_size、[100]NV12(3110400B)。chunk 其余为池填充零（池 13.6MB×15）�
3. **泵触发器**：imageCodec DDS 按需开泵 → 常驻 `opsubtest -y -s`（官方 imageSubTest 静默模式）保持订阅会话。⚠ `-s` 只静默控制台不禁止落盘 → 触发器 cwd 必须是 64MB tmpfs（曾写满 /userdata 4.7GB）�
4. **20fps**：yuv 通路无视 outputFrameRate/enablePumpFrame（恒 30fps），节流在桥内做（50ms 窗口丢帧）�
5. **桥 = opbridge.cpp**（/userdata/cambridge）：clang++-10 编译，链接 iceoryx_posh/hoofs/platform + msgq_repo 的 libvisionipc.a/libmsgq.a（新 cxx11 ABI，勿加 -D_GLIBCXX_USE_CXX11_ABI=0）+ cloudlog 桩 + -lrt�
6. **webrtcd**：carrot_webrtcd.py 手工拉起（patch Params 路径，见 §17.3），5001 端口�

### 17.3 改动清�

- `/userdata/openpilot/cam/cameraImageCodec_config_mr_x2.json`：sensorId 2/3 enableFlag=true、yuv、didds（bind mount 持久化 ✓�
- `/userdata/openpilot/cam/cameraAccess_config_mr_x2.json`：narrow 加 ipc-access-narrow-inenc（bind ✓�
- `/userdata/cambridge/bind_cfgs.sh`：追加 imageCodec bind（cambridge-cfg.service 开机执行�
- 新增 systemd：**op-bridge.service**（After=imageCodec，Restart=always，启动 tmpfs+触发器+桥）、**carrot-webrtcd.service**（After=op-bridge，5001�
- 补丁：`carrot_webrtcd.py` L44 `Params("/userdata/openpilot/team/params")`（备份 .bak_cambridge；根分区 RO 无 /data�
- cameraAccess 二次停流修复：camera-watch disable + MAX20087 轨断电复位（0x00→0x1f, bus0+bus2 reg0x01�

### 17.4 验�

- VisionIpcClient(openpilot python)：ROAD/DRIVER 双路 connect ✓、width=1920 stride=1920、收帧稳�
- 帧率：桥限速后 wide **20.0fps**（100 帧/10s�
- 抽帧转 PNG：wide=工作台场景真实清晰，无花屏/撕�
- 端口 5001 监听 �

### 17.5 已知问题与备�

- **iceoryx 大池 13.6MB×15**：所有相机类 DDS 共享；消费者必须及时释放 chunk（桥拷贝即释放）。若后续加消费者，注意池耗尽�
- **journal 312MB**（根分区 95% 满）：可用 `journalctl --vacuum-size=64M` 清理�
- ui/modeld 若在桥启动前已启动，需重启对应进程才能连上 "camerad"（VisionIpcClient 启动时连接）�
- 触发器若退出，泵关闭、桥空转——op-bridge.service 的 Restart 会连触发器一起重建�
- 回滚桥不影响原厂相机：`systemctl disable --now op-bridge carrot-webrtcd`�

### 17.6 下一步（可选�

- 内参注入：wide fx=1858.84 / narrow fx=7397.24（4K 基准，1080p 输出减半），写入 VisionIpcBufExtra 或 modeld �
- openpilot 完整启动（camerad 已被桥替代，modeld 可直接消费 ROAD 流�
- 多相机扩展：照 §16/§17 模式加 sensorId 4-1
