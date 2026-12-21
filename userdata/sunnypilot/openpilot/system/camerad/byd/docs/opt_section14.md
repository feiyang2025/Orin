## §14 BYD OEM 相机接入 openpilot — 消费者身份/授权真相与一次停流事故（2026-12-01 23:00 ~ 2026-12-02 00:06）

### 14.1 环境与基线（本轮再次实测确认）

| 项 | 值 |
|---|---|
| 设备 | BYD Orin X 域控 p3663-0001，`192.168.124.6` |
| 内核 | `5.15.122-rt-tegra` aarch64，glibc 2.31 |
| 相机 | 2 路 OV08B40（MAX96717F + MAX96712_FOUR_INTR @0x29） |
| 链路 | link 0 = `LI-OV08B-VCSEL-GMSL2-120H` → sensor **id 2** FrontRight（广角，pipeline 8）<br>link 2 = `LI-OV08B-VCSEL-GMSL2-30H` → sensor **id 3** FrontNarrow（长焦，pipeline 10） |
| 生产者 | `com.byd.systemd.cameraAccess.service` → `camera-access-server cameraAccess_config_mr_x2.json` |
| 交叉编译 | `clang++-10 --sysroot=/userdata/toolchain`（唯一可用），产物 `ARM aarch64` |

**正常出帧基线**（`debug-help -f`，重启厂商栈后）：

```
cameraId/name      nvsiplRcv  nvstreamSnd  QueTimeout ICPFrameDrop
2/FrontRight       88235      88235        1453       43654
3/FrontNarrow      90262      90261        1386       41627
```

两路从 22:35 到 23:49 累计 8.8 万 / 9.0 万帧 ≈ 46 min @30fps，完全吻合。
**结论：相机硬件、ISP、nvstream 发布端一直是健康的。问题全在消费端。**

健康状态下 `QueTimeout` 与 `ICPFrameDrop` 应接近 0（重启后实测 `QueTimeout=1, ICPFrameDrop=0`）。

### 14.2 结论一：lifecycle 身份与 IPC 授权无关（已用对照实验排除）

`dimw::LifecycleClient` 注册链路本身完全可用（`lc_probe`，设备实测）：

```
registWithAction(RegistParam) -> 0 成功
getServiceRegistState(自己)   -> 1
heartBeat(...)                -> true
getServiceName(getpid())      -> 正确回读注册名
unregistProc                  -> 0，注册状态回到 0（无残留）
```

lifecyclemgr 现状：`com.byd.systemd.lifecycleMgr.service` active，PID 2564，
配置 `/dimw/config/lifecyclemgr/lifecyclemgr_config.xml`
（`SendTime 5000 / TimeOffset 500 / AbnormalMissCnt 3 / AbnormalAction 0`）。
`MoniterProcNames` 含 `com.byd.systemd.cameraAccess.service`(EnablePos 1)、`com.byd.systemd.imageCodec.service`(EnablePos 1)。

**注意：`getServiceStateByName` 只对白名单名字有效（自造名字返回 -1），查注册表要用 `getServiceRegistState`。**

但把它接到取流上，**没有任何作用**。干净矩阵（每组前重启生产者，基线 2/3 路均在涨）：

| 组合 | 冒充内容 | RegisterSource | 结果 |
|---|---|---|---|
| A | `ipc-inenc-wide` appType4 + lifecycle=`com.byd.systemd.imageCodec.service` | 0 OK | Attach 0, Start 0 → 5s 后 `connect failed 512` |
| E | `ipc-inenc-wide` appType4 **无身份** | 0 OK | **与 A 逐字相同** |
| 1 | `ipc-inenc-wide` appType4, appName=`CAMB-CON` | 0 OK | `connect failed 512` |
| 2 | `ipc-inenc-wide` appType4, appName=**完整抄 multicast** `mmt.maf.merge_sensor.service/mmt.maf.merge_system.service` | 0 OK | **与 1 逐字相同** |

**双向否定**：lifecycle 注册名无效；`AttachConsumer` 的 appName 字符串也无效。

旁证（更强）：
- BYD 官方 `run_multicast.sh` 里**完全没有** lifecycle 注册，服务单元也无 lifecycle 依赖；
- `multicast -c enc` 的日志是 `reg lifecycle consumer serviceName:` —— **空字符串**，它照样连上。

⇒ lifecycle 是心跳存活监控，**不是 IPC 授权闸门**。此前"必须注册身份才被授权"的判断是错的，已作废。

### 14.3 结论二：CommonAPI/SOME-IP 环境也无关

`multicast` 的服务单元注入了 `COMMONAPI_CONFIG` / `COMMONAPI_SOMEIP_CONFIG` / `VSOMEIP_CONFIGURATION`，
曾假设这是 attach 请求能到达生产者的必要条件。实测（matrix4）：

| 组合 | 环境 | root | 结果 |
|---|---|---|---|
| A | 三件套全设 | 是 | `connect failed 512` |
| B | 三件套全设 | 否 | `connect failed 512` |

与不设环境时**完全一致**。假设否定。

### 14.4 结论三：错误码的真实语义（关键）

`journalctl` 里 `nvsciipc` 自己把话说明白了：

```
endpoint is already occupied by pid 398936
nvsciipc_ipc_open_endpoint: init resources is failed 0x000202
nvsciipc_ipc_close_endpoint_internal: shm header is NOT cleared (epName) ipc-cuda-wide
nvsciipc_ipc_close_endpoint_internal: pid is changed (head pid, curr pid) 398936 421296
error: NvSciIpcOpenEndpoint: ret 0x000202
```

| 错误码 | 真实含义 | 触发条件 |
|---|---|---|
| `0x202` (514) | **端点已被某个进程占用**，且该进程的 shm header 没清干净 | 上一个消费者崩溃未正常 close |
| `0x1100` (4352) | `nvsciipc_os_shm_open` 失败（ENOENT），端点 shm 对象不存在 | shm 对象被删除后 |
| `512` | 消费者侧 `NvSciIpcWaitForConnect` 5 秒超时：对端 src 从未出现 | 生产者没为这个通道 `OpenEndpoint` |

`512` 是**必然结果而非权限问题**：生产者启动时只无条件连接 `-early` 通道：

```
[00:03:23] (1)Channel connect begin, sensor id: camera-access-2
[00:03:23] Ipc channel: ipc-access-wide-early   is connected.
[00:03:23] Ipc channel: ipc-access-narrow-early is connected.
```

其余通道（`cuda`/`enc`/`inenc`/`ltr`）是**按需 attach**：生产者收到 attach 后才会
`Attach consumer success, ipcChannelName: ipc-access-wide-cuda, isAttached: 1`。
我们打 `ipc-access-wide-inenc` 时生产者从未连接它 → 5s 超时 → 512。

### 14.5 结论四：appType ↔ consumerType ↔ 通道 映射（实测）

| `AppType` | 值 | `CIpcConsumerChannel` 打印的 consumerType | multicast 对应 |
|---|---|---|---|
| `IPC_CUDA_CONSUMER` | 2 | 0 | `-c cuda` |
| `IPC_ENC_CONSUMER` | 3 | 1 | `-c enc` |
| `IPC_IN_ENC_CONSUMER` | 4 | 2 | `-c cpu`（但通道名用 `ipc-cpu-*`） |
| `IPC_COM_CONSUMER` | 5 | — | 未试 |

生产者侧 `CIpcProducerChannel.hpp:57` 记录：
`ID: 2, IpcChannelName: ipc-access-wide-inenc, consumerName: ipc-inenc-wide, consumerType: 2`
⇒ **inenc 通道期望的正是 appType 4 / consumerType 2**，我们的配对没错。

CUDA 上下文已实测可建（`libcuda.so.1`、`/dev/nvidia0`、driver 12.1、1 device、
`cuDevicePrimaryCtxRetain` + `cuCtxSetCurrent` 全成功），但 `CFactory::CreateConsumer` 仍失败
⇒ **缺的不是 CUDA 上下文本身**，是更内层的前提（未查明）。

### 14.6 结论五：`cameraAccess_config_mr_x2.json` 决定的通道白名单

宽路 `ipcNames` 只有 4 个：`ipc-access-wide-{enc,cuda,inenc,ltr}`
窄路只有 2 个：`ipc-access-narrow-{enc,cuda}`

⇒ **`-cpu` / `-vic` / `-raw` / `-ym` / `-ird` / `-des` 这些通道对第三方消费者不可用**，
因为生产者根本没为它们建通道（`multicast -c cpu` 因此必然无效）。

`/etc/nvsciipc.cfg` 的 INTER_PROCESS 配对（437 行起）确认消费者侧名字：
`ipc-access-wide-cuda ↔ ipc-cuda-wide`、`↔ ipc-enc-wide`、`↔ ipc-inenc-wide`、`↔ ipc-ltr-wide`、
`ipc-access-wide-early ↔ ipc-early-wide`、`ipc-access-narrow-* ↔ ipc-*-narrow`。

### 14.7 ⚠ 事故记录：删除 `/dev/shm/ipc-access-*` 导致原厂相机停流

**经过**：为清除 `0x202` 的脏 header，执行了
`systemctl stop cameraAccess` → 删除 `/dev/shm/{sem.}ipc-access-{wide,narrow}*`（72 个对象）→ `start`。

**后果**：生产者无法重建这些对象，启动即报

```
nvsciipc_ipc_init_resources: nvsciipc_os_shm_open is failed No such file or directory
nvsciipc_ipc_open_endpoint: init resources is failed 0x001100
error: NvSciIpcOpenEndpoint: endpoint ipc-access-wide-early (0x1100)
IpcProdChan2: CFactory::Create ipc src Block: ipc-access-wide-early failed, status: 10
```

帧计数从 `rcv=3160` 掉到 `rcv=0`，随后 `camera-access-server` 反复
`double free or corruption (fasttop)` 崩溃，`cameraAccess=failed`，
`debug-help` 报 `cameraAccess not alive`。**两路相机完全停流。**

**为什么补不回来**：

- 这些对象由**开机流程**创建，不是 cameraAccess 创建：
  `/etc/systemd/scripts/nv_nvsciipc_init.sh` → `/usr/bin/nvsciipc_init`，
  服务 `nv_nvsciipc_init.service`（`Type=oneshot`，开机 20:37:22 跑过一次即 dead）。
  启动日志：`init_os_populate_endpoint_db: endpoint entry count 955`。
- 手工重跑该脚本（rc=0）与 `systemctl start nv_nvsciipc_init.service`（failed）**都无法重建**。
- 端点库在 `nvsciipc` 内核模块内（`lsmod` 显示 `nvsciipc` refcount 85，被大量进程占用），
  模块不可卸载重载。

**恢复方式：断电重启。** `/dev/shm` 是 tmpfs，重启后由开机流程重建，BYD 栈自动恢复，无需额外操作。

**教训（写进规则）**：
> `/dev/shm/ipc-access-*` 与 `sem.ipc-access-*` **属于开机级共享资源，禁止删除**。
> 遇到 `0x202` 只能靠等待持有者正常退出，或重启整机；不能删对象、
> 也不能靠重启单个服务解决。

### 14.8 `/dev/shm` 泄漏规模（重启后会归零，但会重新累积）

| 前缀 | 数量 |
|---|---|
| `mfr_ipc_*` | 2560（mfrlaunch 反复拉起失败留下） |
| `ipc-access-*` | 217（13 路 × 11 通道，实际只有 6 个在用） |
| `sem.ipc-access-*` | 217 |
| `msgq_*` | 43 |
| `sem.*` | 425 |
| 其它（`Camera*_SHM_*` 等） | 305 |
| **合计 / 占用** | **3569 ~ 4014 条 / ~500 MB** |
| 孤儿（无任何活进程持有） | 2321 |

说明：每崩溃一个消费者就泄漏一份 header，最终使新消费者永久被判 `0x202`。
**长期的工程隐患，不是本次才出现的。**

### 14.9 可用的官方工具与其限制

`/dimw/test/cameraAccess/multicast`（BYD 提供）：

```
-c 'type'          : 'enc' | 'cuda' | 'cpu'
-f / --filedump    : 每个消费者落盘（生成 multicast_<type><sensorId>.yuv）
-k N               : 每 N 帧处理一次 [1,5]
-r <seconds>       : 本构建 getopt 未实现（传了报 invalid option）
-m 'masks'         : 位序 reserve/narrow/wide/rear | sideleftrear/siderightrear/...
-v 0..4            : verbosity
```

实测行为：

- 以 **nvidia** 运行：能 `CudaConsumer2/3 is connected to the stream!` /
  `EncConsumer2/3 is connected to the stream!`，生产者记 `Attach consumer success, isAttached: 1`；
  随后因 `/etc/dbus-1/system.d/` 只授权 root，抛
  `sdbus::Error [AccessDenied] Failed to request bus name` → `Aborted (core dumped)`，未落盘。
- 以 **root** 运行：能过 D-Bus，但被 `0x202`/`0x1100` 挡住或被杀，未见落盘。
  （`/etc` 只读，无法给 nvidia 加 D-Bus 策略。）

`/dimw/test/cameraAccess/` 其它有用资料：
`consumerConfig_X2.json`（各 sensor 的消费者分辨率/帧率，sensor 2/3 为 3840x2160@**20**）、
`cameraAccess.xml`（`debug-help` 的测试步骤）、`run_multicast.sh`、`debug-help` 的 `--life/--nvstream/--stream` 开关。

### 14.10 `/dimw` 的配置可写机制（建议后续用这条，而不是删 shm）

`/dimw` 整体只读（`touch` 报 `Read-only file system`），但 BYD 自己用**文件级 bind mount** 让单个配置可写：

```
/dev/vblkdev34 on /dimw/config/cameraAccess/cameraAccess_config_mr_x2.json type ext4 (rw,relatime,...)
（对应 systemd 单元 dimw-config-cameraAccess-cameraAccess_config_mr_x2.json.mount）
/dev/vblkdev34 on /opt/camcfg/cameraAccess_platform_config.json type ...
```

⇒ 要改 `cameraImageCodec_config_mr_x2.json`（13 个 sensor 的 `enableFlag` 全为 `false`，
这就是 `imageCodec` 报 `get image codec config is empty` / `result=-95` 而死的原因），
正确做法是：

```sh
cp /dimw/config/imageCodec/cameraImageCodec_config_mr_x2.json /userdata/cambridge/codec_mr_x2.json
# 编辑：把 sensorId 2/3 的 enableFlag 改 true
sudo mount --bind /userdata/cambridge/codec_mr_x2.json \
     /dimw/config/imageCodec/cameraImageCodec_config_mr_x2.json
sudo systemctl restart com.byd.systemd.imageCodec.service
# 回滚：
sudo umount /dimw/config/imageCodec/cameraImageCodec_config_mr_x2.json
```

**此前"`/dimw` 只读所以改不了 imageCodec 配置"的判断是错的**，byđ 自身给了合法机制。

### 14.11 下一步（重启后按此顺序）

1. 断电重启，确认 `debug-help -f` 里 sensor 2/3 的 `rcv` 在涨、`QueTimeout` 接近 0。
2. **不要删任何 `/dev/shm` 对象。**
3. 优先走 bind-mount 打开 `imageCodec` 的 sensor 2/3（14.10），
   让 BYD 自己的 `imageCodec` 去消费 `ipc-inenc-wide` —— 它天生就是合法消费者，
   且链路终点是 DDS topic `/dios/dimw/mediaProcess/imageCodec/cameraFrontWide|Narrow`，
   比逆向自研消费者短得多。
4. 若 imageCodec 成功，再决定是从其 DDS 输出取帧，还是照它的调用序列实现自研消费者。
5. 每次实验后**只**重启 `com.byd.systemd.cameraAccess.service` 清理 attach，
   不碰 shm、不碰 `/dimw` 原文件、不碰 WiFi。

### 14.12 本轮产物（设备 `/userdata/cambridge/`）

| 文件 | 说明 |
|---|---|
| `probe_frames.cpp` / `probe_frames` | 自研消费者探针 v3：支持 sensorId/ipcName/appType/lateAttach/ConsumerConfig/AttachConsumer/appName/lifecycle/CUDA 上下文，12 个参数全可配 |
| `lc_probe.cpp` / `lc_probe` | lifecycle 注册独立验证（注册/心跳/查询/注销全链路） |
| `build_probe.sh` / `build_lc.sh` | 定版编译命令 |
| `shim/` | `NvSIPLCamera.hpp` / `NvSIPLClient.hpp` / `nvscistream.h` 补桩（SIPL 头文件被裁，仅用 `SensorInfo.id`） |
| `matrix2.sh` / `matrix3.sh` / `matrix4.sh` / `direct_mc*.sh` | 各轮实验脚本与日志 |
| `shm_census.*` / `ipc_dirty.*` / `who_killed.*` | `/dev/shm` 与错误码取证 |
| `clean_ipc.sh` | **⚠ 造成 14.7 事故的脚本，禁止再执行** |
