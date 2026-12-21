## §15 重启后相机停流根因与持久化修复（2026-12-02 10:34 ~ 11:12）

### 15.1 现象

断电重启后 `com.byd.systemd.cameraAccess.service` 无法稳定运行：
每 ~10–15 秒在 active/failed 之间翻转，`camera_console.log` 反复
`shm_objects_init` → `Error: Sending messages failed: Remote I/O error`（×8）→
`all applications stoped` 退出。两路相机零帧。
`debug-help` 报 `cameraAccess not alive`。

硬件层始终正常：`SensorExistMask -A- 05`，`link0 lock success`、`link2 lock success`。

### 15.2 根因（三项配置随重启回滚）

§14.10 的机制（`/dev/vblkdev34` bind mount 到只读配置路径）**不是开机持久的**。
昨晚所有对配置的修改都随断电丢失：

| 项 | 回滚后（原厂值） | 修复值 |
|---|---|---|
| `/opt/camcfg/cameraAccess_platform_config.json` | 18 个条目，**无 X2-MR** | 补 `X2-MR` 条目（clone 自 X2-SR） |
| `cameraAccess_config_mr_x2.json` `IspNitoConfigPath` | `/opt/nvidia/nvmedia/nit/x2_mr/`（只有 bl/byd，本机 EEPROM 报 `lc`，找不到 NITO） | `/opt/isp/`（`lc/OV08B/LC863B/LI-OV08B-VCSEL-GMSL2-120H.nito` 等在） |
| `cameraAccess_config_mr_x2.json` 模块列表 | 13 路全量（`cameraFrontRight` pipelineID=**11**） | 裁成 2 路：`cameraFrontRight` pipelineID=**8**、`cameraFrontNarrow` pipelineID=**10**，enableFlag=true |

13 路全量配置会让 cameraAccess 去初始化 11 个不存在的相机，
日志对应 `Pipeline stop failed for pipeline: 3` / `Device block stop failed`。
pipelineID 与 link 的对应关系沿用 §12 的实测结论 `linkindex = pipelineID - 8`。

### 15.3 排除项

- **自装 `camera-watch.service` 不是根因**：停掉它后 cameraAccess 依旧 failed
  （单变量实验 `watch_test.sh`，90 秒观察 + 日志行数不再增长）。
  但它此前确实承担了"反复 restart cameraAccess"的角色，systemd 单元里 `Restart` 是注释掉的。
  修复验证期间保持停止，最终状态：**inactive**。
  如需恢复：`sudo systemctl start camera-watch.service`。
- **签名/身份/授权与本次停流无关**。用户停掉 BYD 其它服务（如 `mmt.maf.merge_sensor`）
  不影响取流链路，`cameraAccess` 本身是生产者，必须运行。

### 15.4 修复内容（全部可回滚）

持久副本（`/userdata/openpilot/cam/`，ext4 持久分区）：

```
platform_config.json                平台配置（含 X2-MR 条目）
cameraAccess_config_mr_x2.json      2 路裁剪相机配置（IspNitoConfigPath=/opt/isp/）
```

两个 bind mount（BYD 同款机制）：

```
/dev/vblkdev34 /opt/camcfg/cameraAccess_platform_config.json            ext4 rw
/dev/vblkdev34 /dimw/config/cameraAccess/cameraAccess_config_mr_x2.json ext4 rw
```

持久化单元 `/etc/systemd/system/cambridge-cfg.service`（enabled）：
`Type=oneshot`，`Before=com.byd.systemd.cameraAccess.service`，
`ExecStart=/bin/sh /userdata/cambridge/bind_cfgs.sh`，
重启后自动在 cameraAccess 之前完成两个 bind。

**回滚**：
```sh
sudo systemctl disable --now cambridge-cfg.service
sudo rm /etc/systemd/system/cambridge-cfg.service /userdata/cambridge/bind_cfgs.sh
sudo systemctl daemon-reload
sudo umount /opt/camcfg/cameraAccess_platform_config.json
sudo umount /dimw/config/cameraAccess/cameraAccess_config_mr_x2.json
sudo systemctl restart com.byd.systemd.cameraAccess.service
```

### 15.5 验证结果（修复后 75 秒观察）

```
挂后校验:  platform X2-MR: True
           modules: [('cameraFrontRight', 8), ('cameraFrontNarrow', 10)]
           nito: /opt/isp/
cameraAccess: active=active，camera-access-server PID 49882 持续运行
帧计数（每 15s 采样）:
  2/FrontRight   782 → 1402 → 2022 → 2642 → 3262   （每 15s 约 +620）
  3/FrontNarrow  782 → 1402 → 2022 → 2642 → 3262   （两路同步）
  QueTimeout=1  ICPFrameDrop=0
生产者日志: [2026-12-02 11:09:46.811]: Sensor (front-wide) first frame post.
            Load root platform config success, name: X2-MR
```

两路相机恢复出帧、零丢帧、服务稳定。

### 15.6 工程注意事项

1. **嵌套 heredoc + `sudo sh -c` 会静默失败**（`fix2cam.sh` 教训）：
   root 操作写成独立脚本文件上传后 `sudo sh /path/script.sh` 执行，不要内联嵌套。
2. Windows 上传的脚本带 CRLF/BOM，`sudo: ...: command not found` 时先
   `sed -i 's/\r$//'` + `sed -i '1s/^\xef\xbb\xbf//'`。
3. 主机侧网络：设备对外走自己的无线卡 `192.168.124.6/24`（网关 192.168.124.1），
   **主机必须连到 `192.168.124.1` 这个 AP（SSID `Python`）**，
   主机在 `CU_HHpj_5G` 网段时无法访问设备。
4. 下次重启后验证清单：
   `systemctl is-active cambridge-cfg.service` → 应 active（exited）；
   `debug-help -f` 里 sensor 2/3 的 rcv 在涨、QueTimeout≈0。
