#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Orin 域控综合测控中心 v3  (standalone HTTPS :8080)

在 v2(4-tab 精简版) 基础上扩展：
  - 登录认证：系统账号校验(PAM/shadow crypt) + HMAC 签名会话令牌
  - 文件管理：分区 / 目录逐级下钻 / 递归大小 / 大文件 TOP / 清理规划 / 预览 / 下载（只读）
  - 控制域  ：白名单命令 + 快捷脚本，禁止自由输入，全量审计日志
  - 运维     ：根分区告警、日志查看

数据源：tegrastats / GNSS 客户端 / IMU 客户端 / df / wpa_cli / procfs
单文件，仅标准库。
"""
import http.server
import ssl
import subprocess
import threading
import re
import time
import shutil
import json
import os
import base64
import hashlib
import hmac
import secrets
import urllib.parse
import socket

CERT = "/userdata/tegra_proxy/cert.pem"
KEY = "/userdata/tegra_proxy/key.pem"
AUDIT_LOG = "/userdata/tegra_proxy/hwmon_audit.log"
SESSION_KEY = "/userdata/tegra_proxy/session.key"
PORT = 8080
IFACE = "wlx002e2da18e22"

GNSS_CMD = ["bash", "/dimw/test/GnssAccess/run_client.sh"]
IMU_CMD = ["env", "LD_LIBRARY_PATH=/dimw/lib",
           "/dimw/test/ImuAccess/demotest/TestImuAccessClient", "-a"]

QUALITY = {0: "无效", 1: "GPS", 2: "差分 GPS", 3: "RTK 固定", 4: "RTK 浮动", 5: "推算"}

# ============================ 内存 / 温度保护线常量 ============================
# /proc/meminfo 路径（只读）。用于取 MemAvailable / Cached 两个绝对值，
# 单位 kB，换算 GB 时除以 1024^2。
MEMINFO_PATH = "/proc/meminfo"
# 产品级软件温度保护线（°C）。注意与视觉过热阈值（80°C，前端 tc()）是两套语义：
#   - 70°C = 产品保护线，只用于文案提示
#   - 80°C = 视觉"过热红"，只用于配色
# enforced=False 表示内核未配置 trip_point（本机实测为空），
# 因此前端文案必须写明"仅提示，非内核关机阈值"。
THERMAL_GUARD = {
    "threshold": 70,
    "enforced": False,
    "note": "软件策略，内核未配置 trip_point",
}

# 文件管理允许浏览的根（只读，全部为业务/系统数据目录）
# 注意：/rw_overlay_etc 绝对不可加入——其中 etc/shadow 含密码哈希
ROOTS = ["/", "/userdata", "/applog", "/oslog", "/bakdata", "/mapdata",
         "/app", "/appdata", "/otadata", "/otabase", "/osdata",
         "/rw_overlay", "/dimw", "/opt", "/tmp", "/usr/local"]
# 仅展示占用、不提供「进入」的根（含敏感内容，只读统计安全）
NOBROWSE = set([])
# 文件管理 chip 里优先展示的业务分区（按重要性排序）
ROOT_PRIMARY = ["/userdata", "/applog", "/mapdata", "/otadata", "/oslog",
                "/app", "/appdata", "/osdata", "/bakdata", "/otabase",
                "/dimw", "/opt", "/usr/local", "/tmp", "/", "/rw_overlay"]
# 绝不暴露的目录：虚拟文件系统（浏览会卡死）与私钥/凭据目录
_DENY_DIRS = ("/proc", "/sys", "/dev", "/run", "/boot", "/root",
              "/var/lib", "/rw_overlay_etc")
# 绝不暴露的文件：密码哈希、私钥、凭据
_DENY_FILE = re.compile(
    r"(?:^|/)(shadow|gshadow|shadow-|\.ssh|id_rsa|id_dsa|id_ecdsa|id_ed25519"
    r"|authorized_keys|known_hosts|\.netrc|\.pgpass|\.my\.cnf|htpasswd)"
    r"(?:$|/)", re.I)
# 按扩展名兜底的私钥/证书类（只拦 .key/.pem 这类明显凭据）
_DENY_EXT = re.compile(r"\.(pem|key|p12|pfx|jks|keystore)$", re.I)
# 文本预览上限
PREVIEW_TEXT_MAX = 200 * 1024
PREVIEW_IMG_MAX = 6 * 1024 * 1024
DOWNLOAD_MAX = 512 * 1024 * 1024

SESSION_TTL = 12 * 3600

_lock = threading.Lock()
_state = {"parsed": {}, "raw": "", "ts": 0}
_sensor = {"gnss": {}, "imu": {}, "gnss_ts": 0, "imu_ts": 0}
_sys = {"disk": [], "wifi": {}, "load": ["-", "-", "-"],
        "loc": {"running": False, "pid": 0, "nodes": [], "rtk_daemon": False},
        "disk_sum": {"total": 0, "used": 0, "count": 0}}


# ============================ 认证 ============================
def _load_secret():
    try:
        with open(SESSION_KEY, "rb") as f:
            b = f.read()
            if len(b) >= 32:
                return b
    except Exception:
        pass
    b = secrets.token_bytes(32)
    try:
        with open(SESSION_KEY, "wb") as f:
            f.write(b)
        os.chmod(SESSION_KEY, 0o600)
    except Exception:
        pass
    return b


SECRET = _load_secret()


def _shadow_hash(user):
    """直接读 /etc/shadow（本进程以 root 运行）。"""
    try:
        with open("/etc/shadow", "r", errors="replace") as f:
            for line in f:
                p = line.rstrip("\n").split(":")
                if len(p) > 1 and p[0] == user:
                    return p[1]
    except Exception:
        pass
    return None


def verify_login(user, password):
    """用系统账号 + crypt 校验。shadow 不可读时回退到固定凭据。"""
    if not user or not password or len(user) > 64 or len(password) > 128:
        return False
    h = _shadow_hash(user)
    if h and h not in ("!", "*", "!!", ""):
        try:
            import crypt
            calc = crypt.crypt(password, h)
            if calc and hmac.compare_digest(calc, h):
                return True
        except Exception:
            pass
        return False
    # No static login fallback in the published configuration.
    return False


def sign_token(user):
    exp = int(time.time()) + SESSION_TTL
    payload = "%s|%d" % (user, exp)
    sig = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()[:40]
    return base64.urlsafe_b64encode(("%s|%s" % (payload, sig)).encode()).decode()


def verify_token(tok):
    """返回 user 或 None。"""
    if not tok:
        return None
    try:
        raw = base64.urlsafe_b64decode(tok.encode()).decode()
        user, exp, sig = raw.split("|")
        payload = "%s|%s" % (user, exp)
        want = hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()[:40]
        if not hmac.compare_digest(sig, want):
            return None
        if int(exp) < time.time():
            return None
        return user
    except Exception:
        return None


def audit(user, action, detail, rc=None, ms=None):
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "user": user,
           "action": action, "detail": detail}
    if rc is not None:
        rec["rc"] = rc
    if ms is not None:
        rec["ms"] = ms
    try:
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def read_audit(n=30):
    try:
        with open(AUDIT_LOG, "r", errors="replace") as f:
            lines = f.readlines()[-n:]
        out = []
        for l in reversed(lines):
            try:
                out.append(json.loads(l))
            except Exception:
                pass
        return out
    except Exception:
        return []


# ============================ 采集：tegrastats ============================
def parse(line):
    d = {}
    m = re.search(r"RAM\s+(\d+)/(\d+)MB", line)
    if m:
        d["ram_used"], d["ram_total"] = int(m.group(1)), int(m.group(2))
    m = re.search(r"CPU\s+\[([^\]]+)\]", line)
    if m:
        cores = []
        for part in m.group(1).split(","):
            mm = re.match(r"\s*(\d+)%@(\d+)", part)
            if mm:
                cores.append((int(mm.group(1)), int(mm.group(2))))
        d["cpu"] = cores
    m = re.search(r"GR3D_FREQ\s+(\d+)%", line)
    if m:
        d["gpu"] = int(m.group(1))
    temps = {}
    for name, val in re.findall(r"([A-Za-z0-9_]+)@([0-9.]+)C", line):
        try:
            temps[name] = float(val)
        except ValueError:
            pass
    d["temps"] = temps
    return d


def collector():
    while True:
        try:
            p = subprocess.Popen(
                ["tegrastats", "--interval", "1000"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
            )
            for line in p.stdout:
                if "RAM" in line and "CPU" in line:
                    with _lock:
                        _state["raw"] = line.strip()
                        _state["ts"] = time.time()
                        _state["parsed"] = parse(line)
        except Exception:
            pass
        time.sleep(2)


# ============================ 采集：GNSS ============================
def _s32(v):
    return v - 2 ** 32 if v >= 2 ** 31 else v


def parse_gnss_line(line):
    # 先处理「带十进制括号」的字段：usWeek / uiTow 的十六进制中间带空格，
    # 形如  usWeek:0x09 91 (2449)   uiTow:0x17 37 11 00 (389484800)
    # 通用正则只吃得到 0x09 → 9，会得出「GPS 第 9 周」这种明显错误的值。
    # 因此这两项优先取括号里的十进制数（接收机已经算好，比我们拼十六进制可靠）。
    mdec = re.search(r"pReceiverInfo->(\w+):0x[0-9a-fA-F ]+\((\d+)\)", line)
    if mdec:
        k, dec = mdec.group(1), int(mdec.group(2))
        with _lock:
            g = _sensor.setdefault("gnss", {})
            if k == "usWeek":
                g["week"] = dec
            elif k == "uiTow":
                g["tow"] = round(dec / 1000.0, 3)
        return
    m = re.search(r"pReceiverInfo->(\w+):0x([0-9a-fA-F]+)", line)
    if not m:
        # 接收机时间行格式不同：Year_Month_Day_Hour_Min_mSec:20261217 12:11:6.800
        mt = re.search(r"pReceiverInfo->Year_Month_Day_Hour_Min_mSec:\s*(\S+\s+\S+)", line)
        if mt:
            with _lock:
                _sensor.setdefault("gnss", {})["rx_time"] = mt.group(1).strip()
        return
    k, v = m.group(1), int(m.group(2), 16)
    with _lock:
        g = _sensor.setdefault("gnss", {})
        if k == "llLon":
            g["lon"] = round(v / (2 ** 32), 6)
        elif k == "llLat":
            g["lat"] = round(v / (2 ** 32), 6)
        elif k == "ucSatNum":
            g["sats"] = v
        elif k == "ucQuality":
            g["quality"] = v
        elif k == "iSpeed":
            g["speed"] = round(v / 100.0, 2)
        elif k == "usHDOP":
            g["hdop"] = round(v / 100.0, 2)
        elif k == "usPDOP":
            g["pdop"] = round(v / 100.0, 2)
        elif k == "iHae":
            g["alt"] = round(_s32(v) / 100.0, 1)
        elif k == "usHeading":
            g["heading"] = None if v == 0xFFFF else round(v / 100.0, 1)
        # ---- RTK / 差分定位字段（真机实测确认存在，此前一直没读）----
        # ucDiffAge: 差分改正数龄期，单位秒。0xff(255) = 无差分数据（未接入基站/CORS）
        elif k == "ucDiffAge":
            g["diff_age"] = None if v == 0xFF else v
        # usStationID: 差分基站 ID。0xffff = 未连接任何基站
        elif k == "usStationID":
            g["station_id"] = None if v == 0xFFFF else v
        # 三维定位精度，单位 0.01m（实测 uiEACC=0xe8 → 232 → 2.32m）
        elif k == "uiEACC":
            g["eacc"] = round(v / 100.0, 2)
        elif k == "uiNACC":
            g["nacc"] = round(v / 100.0, 2)
        elif k == "uiUACC":
            g["uacc"] = round(v / 100.0, 2)
        # 速度精度，单位 0.01m/s
        elif k == "uiVelEAcc":
            g["vacc_e"] = round(v / 100.0, 2)
        elif k == "uiVelNAcc":
            g["vacc_n"] = round(v / 100.0, 2)
        elif k == "uiVelUAcc":
            g["vacc_u"] = round(v / 100.0, 2)
        # 几何精度因子，单位 0.01
        elif k == "usGDOP":
            g["gdop"] = round(v / 100.0, 2)
        elif k == "usVDOP":
            g["vdop"] = round(v / 100.0, 2)
        elif k == "usTDOP":
            g["tdop"] = round(v / 100.0, 2)
        # GPS 周数与周内秒在上面用十进制括号分支处理（十六进制带空格，通用正则不可靠）
        # 三轴速度分量，单位 0.01m/s（E/N/U = 东/北/天）
        elif k == "iVel_E":
            g["vel_e"] = round(_s32(v) / 100.0, 2)
        elif k == "iVel_N":
            g["vel_n"] = round(_s32(v) / 100.0, 2)
        elif k == "iVel_U":
            g["vel_u"] = round(_s32(v) / 100.0, 2)
        if "lon" in g and "lat" in g:
            _sensor["gnss_ts"] = time.time()


def gnss_worker():
    while True:
        try:
            p = subprocess.Popen(
                GNSS_CMD, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
            )
            for line in p.stdout:
                parse_gnss_line(line)
        except Exception:
            pass
        time.sleep(3)


# ============================ 采集：IMU ============================
def parse_imu_line(line):
    m = re.search(r"imu_info->(\w+)\s*=\s*([-+0-9.eE]+)", line)
    if not m:
        return
    k, raw = m.group(1), m.group(2)
    keys = {"gyro_x", "gyro_y", "gyro_z", "accel_x", "accel_y", "accel_z", "temperature"}
    if k not in keys:
        return
    try:
        v = round(float(raw), 4)
    except ValueError:
        return
    with _lock:
        imu = _sensor.setdefault("imu", {})
        imu[k] = v
        if "accel_z" in imu and "gyro_z" in imu:
            _sensor["imu_ts"] = time.time()


def imu_worker():
    while True:
        try:
            p = subprocess.Popen(
                IMU_CMD, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
            )
            for line in p.stdout:
                parse_imu_line(line)
        except Exception:
            pass
        time.sleep(3)


# 分区中文名 / 用途说明（挂载点 -> (名称, 用途)）
PART_INFO = {
    "/":              ("系统根分区", "系统本体 + /usr + /dimw 等，只读挂载"),
    "/userdata":      ("用户数据区", "应用程序、模型、个人文件"),
    "/mapdata":       ("高精地图区", "APA 泊车地图与算法数据"),
    "/otadata":       ("OTA 升级区", "升级包留存与回滚备份"),
    "/applog":        ("应用日志区", "算法与应用运行日志"),
    "/oslog":         ("系统日志区", "系统日志与崩溃转储"),
    "/app":           ("应用程序区", "程序二进制与算法包"),
    "/appdata":       ("应用配置区", "车辆配置、标定参数"),
    "/osdata":        ("系统配置区", "系统级配置与版本信息"),
    "/bakdata":       ("备份数据区", "出厂备份与配置备份"),
    "/otabase":       ("OTA 基础区", "升级系统基础数据"),
    "/rw_overlay":    ("可写层", "系统可写叠加层（home/var）"),
    "/rw_overlay_etc": ("可写层(etc)", "系统配置可写层，含敏感文件"),
    "/dimw":          ("原厂组件区", "比亚迪 DimW 中间件与工具"),
    "/opt":           ("第三方组件区", "NVIDIA/Mellanox 驱动组件"),
    "/tmp":           ("临时文件区", "运行时临时文件，重启清空"),
}


def part_name(mount):
    return PART_INFO.get(mount, (mount, ""))


# 分区性质：决定该不该在顶部弹告警。
#   cleanable —— 有明确清理路径，用户能自己腾出空间 → 该报，且必须附清理建议
#   fixed     —— 原厂只读算法包/驱动，占用是设计如此，用户不能动 → 不报（报了只是制造焦虑）
#   system    —— 系统本体与预留块，删了系统就坏 → 不报
#   data      —— 用户数据，满了影响业务但清理需谨慎 → 按阈值报
PART_NATURE = {
    "/":              "system",
    "/app":           "fixed",     # 原厂算法包 deploy 2.1G，AppVersion 4.9.5，不可删
    "/opt":           "fixed",     # NVIDIA/Mellanox 驱动组件
    "/dimw":          "fixed",     # 原厂 DimW 中间件
    "/osdata":        "system",
    "/otabase":       "system",
    "/bakdata":       "fixed",     # 出厂备份，删了没法回滚
    "/rw_overlay":    "cleanable", # apt 缓存 84M + nvlog 66M + ~/.cache 34M
    "/applog":        "cleanable",
    "/oslog":         "cleanable",
    "/userdata":      "data",
    "/mapdata":       "data",
    "/appdata":       "data",
    "/otadata":       "data",
    "/rw_overlay_etc": "system",
    "/tmp":           "cleanable",
}

# 每个分区「满了能怎么办」：只在 cleanable / data 上给出，fixed / system 留空
PART_ADVICE = {
    "/rw_overlay": "可清：/var/cache/apt 约 84MB、nvlog 两份启动日志各 33MB、~/.cache 约 34MB",
    "/applog":     "可清：算法运行日志，按时间保留近期即可",
    "/oslog":      "可清：系统日志与崩溃转储，按时间保留近期即可",
    "/userdata":   "可清：sunnypilot 5.1G、algorithm 5.3G、toolchain 383M，确认无在用任务后清理",
    "/mapdata":    "谨慎：高精地图数据，删了会影响 APA 泊车",
    "/otadata":    "谨慎：OTA 升级包留存，删除后无法回滚上一版",
    "/appdata":    "谨慎：车辆配置与标定参数，删除会导致标定丢失",
    "/tmp":        "可清：临时文件，重启自动清空",
}


# ============================ 采集：磁盘 / wifi / load ============================
PART_RE = re.compile(r"^/dev/vblkdev\d+$")
# 只为真正的块设备分区统计（overlay/tmpfs 会重复计数，必须排除）
_FS_SKIP = {"tmpfs", "devtmpfs", "devpts", "proc", "sysfs", "cgroup", "cgroup2",
            "overlay", "none", "squashfs", "ramfs", "debugfs", "tracefs",
            "securityfs", "pstore", "bpf", "configfs", "fusectl", "mqueue",
            "hugetlbfs", "autofs", "binfmt_misc", "efivarfs", "nsfs"}
# 这些挂载点属于系统运行时，不算"用户可管理的分区"
_MOUNT_SKIP_PREFIX = ("/dev", "/sys", "/proc", "/run", "/dtc")


def discover_mounts():
    """返回全部真实块设备分区挂载点（每个设备只取最短挂载点）。"""
    seen = {}
    try:
        with open("/proc/mounts") as f:
            lines = f.readlines()
    except Exception:
        return []
    for line in lines:
        cols = line.split()
        if len(cols) < 3:
            continue
        src, mount, fstype = cols[0], cols[1], cols[2]
        if fstype in _FS_SKIP:
            continue
        if mount.startswith(_MOUNT_SKIP_PREFIX):
            continue
        # 只认 /dev/ 下的块设备（含 vblkdev / mmcblk / sdX 等），排除 overlay 合成层
        if not src.startswith("/dev/"):
            continue
        if src not in seen or len(mount) < len(seen[src]):
            seen[src] = mount
    return sorted(seen.values())


def _overlay_mounts():
    """返回当前所有 overlay 挂载点集合，用于避免 du -x 在 overlayfs 上漏算上层文件。"""
    res = set()
    try:
        with open("/proc/mounts", "r", errors="replace") as f:
            for line in f:
                p = line.split()
                if len(p) >= 3 and p[2] == "overlay":
                    res.add(p[1])
    except Exception:
        pass
    return res


def read_real_mounts():
    """解析 df 的真实容量（含 / 根分区），用于总量核算。
    返回 [{mount,size,used,avail,pct}]，单位字节。"""
    rows = []
    try:
        r = subprocess.run(["df", "-B1", "-x", "tmpfs", "-x", "overlay",
                            "-x", "devtmpfs", "-x", "squashfs", "-x", "none"],
                           capture_output=True, text=True, timeout=12, errors="replace")
        for line in (r.stdout or "").splitlines()[1:]:
            p = line.split()
            if len(p) < 6:
                continue
            src, size, used, avail, pct, mount = p[0], p[1], p[2], p[3], p[4], p[5]
            if not src.startswith("/dev/"):
                continue
            if mount.startswith(_MOUNT_SKIP_PREFIX):
                continue
            try:
                rows.append({"mount": mount, "size": int(size), "used": int(used),
                             "avail": int(avail),
                             "pct": int(str(pct).rstrip("%")) if str(pct).rstrip("%").isdigit() else 0})
            except ValueError:
                continue
    except Exception:
        pass
    rows.sort(key=lambda x: -x["size"])
    return rows


def fmt_gb(nbytes):
    gb = nbytes / (1024 ** 3)
    if gb >= 1:
        return round(gb, 1), "GB"
    return round(nbytes / (1024 ** 2)), "MB"


def read_wifi():
    r = {"ssid": "-", "ip": "-", "state": "-", "rssi": "-", "prio": "-"}
    try:
        out = subprocess.run(["/usr/sbin/wpa_cli", "-i", IFACE, "status"],
                             capture_output=True, text=True, timeout=3).stdout
        kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
        r["ssid"] = kv.get("ssid", "-")
        r["ip"] = kv.get("ip_address", "-")
        r["state"] = kv.get("wpa_state", "-")
    except Exception:
        pass
    try:
        out = subprocess.run(["/usr/sbin/wpa_cli", "-i", IFACE, "signal_poll"],
                             capture_output=True, text=True, timeout=3).stdout
        kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
        if "RSSI" in kv:
            r["rssi"] = kv["RSSI"]
    except Exception:
        pass
    try:
        out = subprocess.run(["/usr/sbin/wpa_cli", "-i", IFACE, "list_networks"],
                             capture_output=True, text=True, timeout=3).stdout
        for l in out.splitlines():
            if "6666" in l:
                r["prio"] = "禁用" if "DISABLED" in l else "启用(优先)"
    except Exception:
        pass
    return r


def read_loc_proc():
    """探测高精定位融合（localization）模块是否在运行。

    只读探测，绝不启动它 —— 该节点订阅 40+ topic（激光点云、前视相机、
    高精地图 horizon、底盘报文），本机缺多项输入且无差分源，强行拉起会
    初始化失败并和 sunnypilot 抢内存。面板只如实反映「跑没跑」。

    返回 {running, pid, nodes:[], rtk_daemon}：
      running    —— 是否找到 localization 节点进程
      nodes      —— 匹配到的进程名（mfrlaunch 的配置路径 + 其它定位进程）
      rtk_daemon —— rtk_someipd 守护进程是否在跑（差分链路的服务端）
    """
    nodes = []
    pid = 0
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % name, "rb") as f:
                    cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
            except Exception:
                continue
            # 只认「模块路径里带 localization」的进程，避免误匹配 localization 字样的库名
            if "/modules/localization/" in cmd and "mfrlaunch" in cmd:
                nodes.append(cmd.strip()[:120])
                pid = int(name)
    except Exception:
        pass
    rtk = False
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open("/proc/%s/comm" % name) as f:
                    if f.read().strip() == "rtk_someipd":
                        rtk = True
                        break
            except Exception:
                continue
    except Exception:
        pass
    return {"running": bool(nodes), "pid": pid,
            "nodes": nodes, "rtk_daemon": rtk}


def sys_worker():
    while True:
        disk = []
        total_bytes = used_bytes = 0
        for mount in discover_mounts():
            try:
                u = shutil.disk_usage(mount)
                total, unit = fmt_gb(u.total)
                div = 1024 ** 3 if unit == "GB" else 1024 ** 2
                used = round(u.used / div, 1) if unit == "GB" else round(u.used / div)
                free = round(u.free / div, 1) if unit == "GB" else round(u.free / div)
                # ext4/xfs 默认给 root 预留 5% 空间，df 的 Avail 不含它。
                # 这就是"已用 + 可用 ≠ 总量"的原因，必须单独列出来，否则用户会以为算错了。
                reserved_b = max(0, u.total - u.used - u.free)
                reserved = round(reserved_b / div, 1) if unit == "GB" else round(reserved_b / div)
                total_bytes += u.total
                used_bytes += u.used
                nm, purpose = part_name(mount)
                # 使用率口径与 df 的 Use% 一致：used / (used + avail)，
                # 不用 used/total，否则预留块会稀释百分比、和 df 对不上
                denom = u.used + u.free
                disk.append({
                    "mount": mount, "total": total, "used": used, "free": free,
                    "reserved": reserved, "unit": unit,
                    "pct": round(u.used * 100 / denom) if denom else 0,
                    "raw_total": u.total, "raw_used": u.used,
                    "name": nm, "purpose": purpose,
                    "nature": PART_NATURE.get(mount, "data"),
                    "advice": PART_ADVICE.get(mount, ""),
                })
            except Exception:
                pass
        disk.sort(key=lambda x: x["pct"], reverse=True)
        try:
            load = open("/proc/loadavg").read().split()[:3]
        except Exception:
            load = ["-", "-", "-"]
        wifi = read_wifi()
        loc = read_loc_proc()
        with _lock:
            _sys["disk"] = disk
            _sys["wifi"] = wifi
            _sys["load"] = load
            _sys["loc"] = loc
            _sys["disk_sum"] = {"total": total_bytes, "used": used_bytes,
                                "count": len(disk)}
        time.sleep(5)


# ============================ metrics ============================
def read_meminfo():
    """读取 /proc/meminfo 的 MemAvailable 与 Cached，返回 GB（1 位小数）。

    单位口径：/proc/meminfo 的值以 kB 为单位，换算 GB 需除以 1024^2
    （1 GB = 1048576 kB）。

    Returns:
        dict: {"avail": float|None, "cached": float|None}
            字段缺失或读取失败时为 None，绝不返回 0 冒充有效值
            （0 会被 UI 显示成 "0.0 GB"，与"读不到"语义完全不同）。
    """
    try:
        avail = None
        cached = None
        with open(MEMINFO_PATH, "r", errors="replace") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    avail = int(line.split()[1]) / 1048576.0
                elif line.startswith("Cached:"):
                    cached = int(line.split()[1]) / 1048576.0
                if avail is not None and cached is not None:
                    break
        return {
            "avail": round(avail, 1) if avail is not None else None,
            "cached": round(cached, 1) if cached is not None else None,
        }
    except Exception:
        # 任何异常（文件不存在 / 权限 / 格式变化 / 非数字）都退化为 None，
        # 保证 /api/metrics 永远不会因 meminfo 而 500。
        return {"avail": None, "cached": None}


def build_metrics():
    with _lock:
        d = dict(_state["parsed"])
        ts = _state["ts"]
        gnss = dict(_sensor["gnss"])
        imu = dict(_sensor["imu"])
        gnss_ts = _sensor["gnss_ts"]
        imu_ts = _sensor["imu_ts"]
        disk = [dict(x) for x in _sys["disk"]]
        wifi = dict(_sys["wifi"])
        load = list(_sys["load"])
        loc = dict(_sys["loc"])
    cores = d.get("cpu", [])
    temps = d.get("temps", {})
    ram_used = d.get("ram_used", 0)
    ram_total = d.get("ram_total", 1) or 1
    if cores:
        cpu_avg = round(sum(c[0] for c in cores) / len(cores))
        cpu_max = max(c[0] for c in cores)
    else:
        cpu_avg = cpu_max = 0
    if "quality" in gnss:
        gnss["quality_txt"] = QUALITY.get(gnss["quality"], str(gnss["quality"]))
    # 差分链路状态：把「无差分」这种否定信息明确说出来，
    # 而不是让前端去猜 diff_age 为 None 到底代表什么。
    if "diff_age" in gnss or "station_id" in gnss:
        da = gnss.get("diff_age")
        if da is None:
            gnss["rtk_state"] = "none"
            gnss["rtk_state_txt"] = "未接入差分源"
            gnss["rtk_hint"] = "接收机未收到改正数：无基站/CORS 数据链路"
        elif da <= 5:
            gnss["rtk_state"] = "ok"
            gnss["rtk_state_txt"] = "差分有效 · 龄期 %ds" % da
            gnss["rtk_hint"] = "改正数在有效期内"
        elif da <= 30:
            gnss["rtk_state"] = "lag"
            gnss["rtk_state_txt"] = "差分滞后 · 龄期 %ds" % da
            gnss["rtk_hint"] = "改正数更新变慢，定位会漂移"
        else:
            gnss["rtk_state"] = "stale"
            gnss["rtk_state_txt"] = "差分失效 · 龄期 %ds" % da
            gnss["rtk_hint"] = "改正数已过期，当前退化为单点解"
    alerts = []
    for x in disk:
        # 只对用户「有办法处理」的分区告警。
        # fixed（原厂算法包/驱动/备份）与 system（系统本体、预留块）占了也不报：
        # 用户删不了、删了会坏，顶部天天红字只是制造焦虑，属于无效信息。
        if x.get("nature") not in ("cleanable", "data"):
            continue
        lvl = "crit" if x["pct"] >= 90 else ("warn" if x["pct"] >= 75 else "")
        if not lvl:
            continue
        adv = x.get("advice") or ""
        alerts.append({
            "lvl": lvl,
            "mount": x["mount"],
            "name": x.get("name") or x["mount"],
            "pct": x["pct"],
            "msg": "%s 已用 %d%% · 剩余 %s %s" % (x["mount"], x["pct"], x["free"], x["unit"]),
            "advice": adv,
        })
    # 严重在前，同级按使用率降序，让最该处理的排最上
    alerts.sort(key=lambda a: (0 if a["lvl"] == "crit" else 1, -next(
        (d["pct"] for d in disk if d["mount"] == a["mount"]), 0)))
    # 挂载点白名单标记：哪些能点进文件管理
    browsable = set(ROOTS) - NOBROWSE
    for x in disk:
        x["browsable"] = x["mount"] in browsable
        x.pop("raw_total", None)
        x.pop("raw_used", None)
    # 整机容量汇总
    ds = dict(_sys.get("disk_sum") or {})
    dsum = {}
    if ds and ds.get("total"):
        t = ds["total"] / (1024 ** 3)
        u = ds["used"] / (1024 ** 3)
        dsum = {"total": round(t, 1), "used": round(u, 1),
                "free": round(t - u, 1),
                "pct": round(u * 100 / t) if t else 0,
                "count": ds.get("count", len(disk)),
                "unit": "GB"}
    # MemAvailable / Cached 是绝对值（GB），与 ram.pct 的口径无关：
    #   ram.used / ram.total / ram.pct 全部来自 tegrastats（MiB），一个字不改，
    #   以保证概览环形、横条与趋势图同源。
    mem = read_meminfo()
    return {
        "ts": ts,
        "age": int(time.time() - ts) if ts else -1,
        "ram": {"used": ram_used, "total": ram_total,
                "pct": round(ram_used * 100 / ram_total),
                "avail": mem["avail"], "cached": mem["cached"]},
        "cpu": {"avg": cpu_avg, "max": cpu_max,
                "cores": [[c[0], c[1]] for c in cores]},
        "gpu": d.get("gpu", 0),
        "temps": {k: round(v, 1) for k, v in temps.items()},
        "load": load,
        "disk": disk,
        "disk_sum": dsum,
        "alerts": alerts,
        "wifi": wifi,
        "gnss": gnss,
        "loc": loc,
        "gnss_age": int(time.time() - gnss_ts) if gnss_ts else -1,
        "imu": imu,
        "imu_age": int(time.time() - imu_ts) if imu_ts else -1,
        # 浅拷贝：调用方修改返回值不应污染模块级常量
        "thermal_guard": dict(THERMAL_GUARD),
    }


# ============================ 文件管理（只读）============================
classify_rules = [
    (r"/scons_cache/", "safe", "编译缓存", "可安全清理"),
    (r"/_apt/(cache|lists|archives)/", "safe", "APT 缓存", "可安全清理"),
    (r"/cache/pip/", "safe", "pip 缓存", "可安全清理"),
    (r"/userdata/tmp/", "safe", "临时目录", "确认无在用任务后清理"),
    (r"/\.data/", "safe", "运行缓存", "多为编译缓存，可确认后清理"),
    (r"/applog/openpilot-deps/", "warn", "依赖环境", "venv 勿动，scons_cache 可清"),
    (r"/_apt/", "safe", "APT 缓存", "可安全清理"),
    (r"/applog/log/", "warn", "日志目录", "确认无需追溯后清理"),
    (r"/userdata/backup/", "warn", "备份目录", "确认已有异地备份后清理"),
    (r"\.tar\.gz$", "warn", "日志归档", "确认无需追溯后清理"),
    (r"\.log(\.\d+)?$", "warn", "日志文件", "确认无需排障后清理"),
    (r"/\.git/", "locked", "Git 仓库", "勿动·版本历史"),
    (r"/jet-models/", "locked", "模型引擎", "勿动·AI 模型"),
    (r"\.plan$", "locked", "TRT 模型", "勿动·AI 模型文件"),
    (r"\.engine$", "locked", "TRT 引擎", "勿动·编译产物"),
    (r"\.onnx$", "locked", "ONNX 模型", "勿动·模型文件"),
    (r"\.pkl", "locked", "模型权重", "勿动·模型文件"),
    (r"\.mfbag$", "locked", "采集数据", "勿动·原厂采集"),
    (r"/\.venv/", "locked", "Python 环境", "勿动·运行环境"),
    (r"/applog/openpilot-deps/venv/", "locked", "Python 环境", "勿动·运行环境"),
    (r"/userdata/home/", "warn", "用户数据", "人工确认后清理"),
    (r"/userdata/sunnypilot/", "warn", "openpilot 分支", "代码+模型，确认在用版本后清理"),
    (r"/userdata/carrot-byd", "warn", "carrot 分支", "代码仓，确认后清理"),
    (r"/userdata/algorithm/", "locked", "原厂 APA 数据", "勿动·原厂业务数据"),
    (r"/userdata/toolchain/", "locked", "编译器", "勿动·编译环境"),
    (r"/userdata/gitportable/", "locked", "Git 工具", "勿动·同步依赖"),
    (r"/userdata/dimw/", "locked", "原厂数据", "勿动·原厂"),
    (r"/userdata/cambridge/", "locked", "原厂数据", "勿动·原厂"),
    (r"/userdata/candata/", "locked", "原厂数据", "勿动·原厂"),
    # ---- 系统顶层目录（根分区下常见）----
    (r"^/usr(/|$)", "locked", "系统程序", "勿动·系统运行库"),
    (r"^/lib", "locked", "系统库", "勿动·系统运行库"),
    (r"^/bin(/|$)", "locked", "系统命令", "勿动·基础命令"),
    (r"^/sbin(/|$)", "locked", "系统命令", "勿动·基础命令"),
    (r"^/etc(/|$)", "locked", "系统配置", "勿动·系统配置文件"),
    (r"^/opt(/|$)", "locked", "第三方组件", "勿动·驱动与中间件"),
    (r"^/dimw(/|$)", "locked", "原厂组件", "勿动·比亚迪中间件"),
    (r"^/boot", "locked", "启动引导", "勿动·引导文件"),
    (r"^/var/lib", "locked", "系统状态", "勿动·包与状态数据"),
    (r"^/var(/|$)", "warn", "系统变量", "含日志，确认后清理旧日志"),
    (r"^/run(/|$)", "safe", "运行时数据", "重启自动重建，可忽略"),
    (r"^/tmp(/|$)", "safe", "临时文件", "重启清空，可清理"),
    (r"^/home", "warn", "用户目录", "人工确认后清理"),
    (r"^/root", "locked", "超级用户", "勿动"),
    (r"^/lost\+found", "locked", "文件系统恢复", "勿动·fsck 产物"),
    (r"^/proc|^/sys|^/dev", "locked", "虚拟文件系统", "勿动·内核接口"),
    (r"^/dtc(/|$)", "locked", "设备树", "勿动·硬件描述"),
    (r"^/media(/|$)|^/mnt(/|$)", "warn", "挂载点", "外部设备挂载目录"),
    (r"^/srv(/|$)", "warn", "服务数据", "服务运行数据"),
    (r"^/rw_overlay_etc", "locked", "可写层(etc)", "勿动·含系统敏感配置"),
    (r"^/rw_overlay(/|$)", "locked", "可写层", "勿动·系统叠加层"),
    # ---- 各数据分区根 ----
    (r"^/mapdata(/|$)", "locked", "高精地图", "勿动·APA 地图数据"),
    (r"^/otadata/update", "warn", "OTA 升级包", "确认可回滚后清理旧包"),
    (r"^/otadata(/|$)", "locked", "OTA 数据", "勿动·升级回滚依赖"),
    (r"^/otabase(/|$)", "locked", "OTA 基础", "勿动·升级系统数据"),
    (r"^/osdata(/|$)", "locked", "系统配置", "勿动·标定与版本"),
    (r"^/oslog/coredump", "safe", "崩溃转储", "确认无需分析后可清理"),
    (r"^/oslog(/|$)", "warn", "系统日志", "确认无需追溯后清理"),
    (r"^/appdata(/|$)", "locked", "应用配置", "勿动·车辆配置"),
    (r"^/bakdata(/|$)", "locked", "出厂备份", "勿动·恢复用"),
    (r"^/app/algorithm", "locked", "算法程序", "勿动·应用本体"),
    (r"^/app(/|$)", "locked", "应用程序", "勿动·程序二进制"),
    (r"^/applog/sunnypilot", "warn", "openpilot 日志", "确认后清理"),
    (r"^/applog/apt", "safe", "APT 缓存", "可安全清理"),
    (r"^/applog(/|$)", "warn", "应用日志", "确认无需追溯后清理"),
    (r"^/userdata(/|$)", "warn", "用户数据", "人工确认后清理"),
]


def classify(path):
    for pat, lvl, lab, note in classify_rules:
        if re.search(pat, path):
            return {"level": lvl, "label": lab, "note": note}
    return {"level": "unknown", "label": "未分类", "note": "需人工判断"}


def safe_path(path):
    """realpath 后必须落在 ROOTS 之内，且不在私密黑名单里，防目录穿越与凭据泄露。"""
    try:
        rp = os.path.realpath(path)
    except Exception:
        return None
    ok = False
    for r in ROOTS:
        if r == "/":
            if rp.startswith("/"):
                ok = True
                break
        elif rp == r or rp.startswith(r + "/"):
            ok = True
            break
    if not ok:
        return None
    # 虚拟文件系统与私钥目录一律拒绝
    for d in _DENY_DIRS:
        if rp == d or rp.startswith(d + "/"):
            return None
    if _DENY_FILE.search(rp) or _DENY_EXT.search(rp):
        return None
    return rp


def sh(cmd, timeout=8):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           timeout=timeout, errors="replace")
        return r.stdout
    except Exception:
        return ""


_DIR_CACHE = {}


def listdir(path):
    rp = safe_path(path)
    if not rp:
        return {"error": "路径不在允许范围", "items": []}
    if not os.path.isdir(rp):
        return {"error": "不是目录", "items": []}
    now = time.time()
    c = _DIR_CACHE.get(rp)
    if c and now - c[0] < 90:
        return c[1]
    try:
        entries = []
        for e in os.scandir(rp):
            try:
                # 目录列表阶段就过滤掉黑名单，避免出现在列表里点了才报错
                full = os.path.join(rp, e.name)
                if full in _DENY_DIRS or _DENY_FILE.search(full) or _DENY_EXT.search(full):
                    continue
                st = e.stat(follow_symlinks=False)
                entries.append((e.name, e.path, e.is_dir(follow_symlinks=False), st))
            except Exception:
                pass
    except Exception as ex:
        return {"error": str(ex), "items": []}
    sizes = {}
    # 独立挂载点的子目录直接用 disk_usage（du 扫整个分区会极慢，如 /mapdata 17G）
    mounts = set(discover_mounts())
    need_du = []
    for _, p, isd, _ in entries:
        if not isd:
            continue
        if p in mounts:
            try:
                sizes[p] = shutil.disk_usage(p).used
            except Exception:
                need_du.append(p)
        else:
            need_du.append(p)
    if need_du:
        ov_mounts = _overlay_mounts()
        need_du_ov = []
        need_du_norm = []
        for p in need_du:
            if any(p == om or p.startswith(om + "/") for om in ov_mounts):
                need_du_ov.append(p)
            else:
                need_du_norm.append(p)
        # 统一使用 --block-size=1（实际占用块，与 df/disk_usage 同口径，不再混用 -b 表观大小）。
        # OverlayFS 下目录与 upperdir 文件 st_dev 不同，不能带 -x，否则会跳过上层全部文件。
        for args, plist in (
            (["du", "-s", "--block-size=1", "-x", "--"], need_du_norm),
            (["du", "-s", "--block-size=1", "--"], need_du_ov),
        ):
            if not plist:
                continue
            try:
                for i in range(0, len(plist), 40):
                    batch = plist[i:i + 40]
                    r = subprocess.run(args + batch,
                                       capture_output=True, text=True, timeout=90, errors="replace")
                    for line in r.stdout.splitlines():
                        if "\t" in line:
                            sz, p = line.split("\t", 1)
                            try:
                                sizes[p] = int(sz)
                            except Exception:
                                pass
            except Exception:
                pass
    items = []
    for name, p, isdir, st in entries:
        if isdir:
            b = sizes.get(p, 0)
        else:
            b = st.st_size
        cl = classify(p + "/" if isdir else p)
        items.append({
            "name": name, "path": p, "isdir": isdir, "bytes": b,
            "mtime": int(st.st_mtime), "level": cl["level"],
            "label": cl["label"], "note": cl["note"],
        })
    items.sort(key=lambda x: (-x["bytes"], x["name"]))
    res = {"path": rp,
           "parent": (None if rp == "/" else os.path.dirname(rp)),
           "items": items[:500]}
    _DIR_CACHE[rp] = (now, res)
    return res


def scan_bigfiles(min_mb=20, topn=200):
    items = []
    minb = min_mb * 1048576
    roots = ("/userdata", "/applog", "/otadata", "/mapdata", "/oslog",
             "/app", "/appdata", "/osdata", "/bakdata", "/")
    for root in roots:
        got = False
        try:
            r = subprocess.run(
                ["find", root, "-xdev", "-type", "f", "-size", "+%dM" % min_mb,
                 "-printf", "%s\t%p\n"],
                capture_output=True, text=True, timeout=60, errors="replace")
            if r.stdout.strip():
                for line in r.stdout.splitlines():
                    if "\t" not in line:
                        continue
                    sz, p = line.split("\t", 1)
                    try:
                        b = int(sz)
                    except Exception:
                        continue
                    if b >= minb:
                        if any(p == d or p.startswith(d + "/") for d in _DENY_DIRS) or _DENY_FILE.search(p) or _DENY_EXT.search(p):
                            continue
                        cl = classify(p)
                        items.append({"path": p, "bytes": b, "level": cl["level"],
                                      "label": cl["label"], "note": cl["note"]})
                got = True
        except Exception:
            pass
        if not got:
            try:
                for dp, dns, fns in os.walk(root, topdown=True, followlinks=False):
                    for fn in fns:
                        p = os.path.join(dp, fn)
                        try:
                            b = os.stat(p).st_size
                            if b >= minb:
                                cl = classify(p)
                                items.append({"path": p, "bytes": b, "level": cl["level"],
                                              "label": cl["label"], "note": cl["note"]})
                        except Exception:
                            pass
            except Exception:
                pass
    items.sort(key=lambda x: -x["bytes"])
    return items[:topn]


def disk_alerts(disks):
    out = []
    for d in disks:
        pct = d.get("pct", 0)
        out.append({"mount": d.get("mount"), "pct": pct})
    out.sort(key=lambda x: -x["pct"])
    return out


def build_diagnosis():
    m = build_metrics()
    disks = m.get("disk", [])
    big = scan_bigfiles()
    L = ["## 域控空间诊断", "",
         "生成时间：" + time.strftime("%Y-%m-%d %H:%M:%S"), "",
         "### 一、分区使用总览", ""]
    for d in disks:
        L.append("- `%s` 总 %s%s / 已用 %s%s / 剩余 %s%s / **%d%%**" %
                 (d["mount"], d["total"], d["unit"], d["used"], d["unit"],
                  d["free"], d["unit"], d["pct"]))
    L += ["", "### 二、大文件 TOP 20（≥20MB）", ""]
    for it in big[:20]:
        L.append("- `%s` — %.1f MB — %s（%s）" %
                 (it["path"], it["bytes"] / 1048576.0, it["label"], it["note"]))
    safe_sum = sum(it["bytes"] for it in big if it["level"] == "safe")
    warn_sum = sum(it["bytes"] for it in big if it["level"] == "warn")
    L += ["",
          "### 三、可释放空间估算", "",
          "- 可安全清理（编译缓存/APT/pip）**%.1f MB**" % (safe_sum / 1048576.0),
          "- 需确认后清理（日志/备份/用户数据）**%.1f MB**" % (warn_sum / 1048576.0),
          "", "### 四、建议动作", ""]
    crit = [d for d in disks if d["pct"] >= 90]
    if crit:
        for d in crit:
            if d["mount"] == "/":
                L.append("1. `/` 已达 %d%%，剩余仅 %s%s —— 根分区主要为系统与原厂只读组件（日志在 `/applog`、`/oslog`，临时文件在 `/tmp`），切勿误删系统文件，仅排查是否有异常大文件直接写入 `/`。" %
                         (d["pct"], d["free"], d["unit"]))
            else:
                L.append("1. `%s` 已达 %d%%，剩余仅 %s%s —— 优先清理该分区内的日志与缓存。" %
                         (d["mount"], d["pct"], d["free"], d["unit"]))
    else:
        L.append("1. 当前无分区超过 90% 告警线，保持定期观察。")
    L.append("2. 清理前先确认对应任务不在运行；原厂数据目录（algorithm/dimw/cambridge/candata）一律不动。")
    return "\n".join(L), big, disks


# ============================ 控制域：白名单命令 ============================
CMD_SPECS = [
    # ---- 状态查看 ----
    {"g": "状态", "id": "uptime", "label": "运行时长", "cmd": "uptime"},
    {"g": "状态", "id": "mem", "label": "内存 / Swap", "cmd": "free -h"},
    {"g": "状态", "id": "load", "label": "负载 / 进程数",
     "cmd": "cat /proc/loadavg; echo; printf '进程总数: '; ps -eo stat --no-headers | wc -l"},
    {"g": "状态", "id": "df", "label": "磁盘分区", "cmd": "df -h"},
    {"g": "状态", "id": "topcpu", "label": "CPU TOP 15",
     "cmd": "ps -eo pcpu,pmem,rss,user,pid,comm --sort=-pcpu --no-headers | head -15"},
    {"g": "状态", "id": "tegrastats", "label": "tegrastats 两帧",
     "cmd": "timeout 3 tegrastats --interval 1000 | head -2", "timeout": 8},
    {"g": "状态", "id": "temps", "label": "温度传感器",
     "cmd": "for z in /sys/class/thermal/thermal_zone*; do echo $(basename $z) $(cat $z/type) $(cat $z/temp); done | head -30"},
    # ---- 服务管理 ----
    {"g": "服务", "id": "svc-self", "label": "面板服务状态",
     "cmd": "systemctl status hwmon-8080.service --no-pager -l | head -14"},
    {"g": "服务", "id": "svc-restart-self", "label": "重启面板服务", "danger": 1,
     "restart_self": 1, "cmd": "systemctl restart hwmon-8080.service"},
    {"g": "服务", "id": "svc-wifi", "label": "WiFi 守护进程",
     "cmd": "systemctl status avahi-mac-guard.service --no-pager -l | head -8; echo '--- 守护脚本进程 ---'; pgrep -af 'wifi_.*watch|aic_wifi' | head -12"},
    {"g": "服务", "id": "svc-byd", "label": "车端关键服务",
     "cmd": "for s in camerad gnss imu; do systemctl list-units --no-pager --no-legend 'com.byd.systemd.'$s* 2>/dev/null | head -3; done"},
    {"g": "服务", "id": "svc-docker", "label": "Docker 容器",
     "cmd": "docker ps --format '{{.Names}}\t{{.Status}}\t{{.Ports}}' 2>&1 | head -15"},
    # ---- 网络 ----
    {"g": "网络", "id": "net-addr", "label": "网卡 / IP",
     "cmd": "ip -4 -o addr show | awk '{print $2, $4}'"},
    {"g": "网络", "id": "net-route", "label": "路由表", "cmd": "ip route | head -20"},
    {"g": "网络", "id": "net-wpa", "label": "WiFi 连接状态",
     "cmd": "/usr/sbin/wpa_cli -i %s status 2>&1 | head -24" % IFACE},
    {"g": "网络", "id": "net-scan", "label": "扫描周边 WiFi", "timeout": 30,
     "cmd": "/usr/sbin/wpa_cli -i %s scan >/dev/null 2>&1; sleep 4; /usr/sbin/wpa_cli -i %s scan_results 2>&1 | head -25" % (IFACE, IFACE)},
    {"g": "网络", "id": "net-ping", "label": "网关连通性",
     "cmd": "GW=$(ip route | awk '/default/{print $3; exit}'); echo 网关=$GW; ping -c 3 -W 2 $GW 2>&1 | tail -4", "timeout": 20},
    {"g": "网络", "id": "net-frp", "label": "frp 隧道日志",
     "cmd": "tail -n 25 /userdata/frp/frpc.log"},
    # ---- 日志 ----
    {"g": "日志", "id": "log-self", "label": "面板日志（尾 50）",
     "cmd": "tail -n 50 /userdata/tegra_proxy/hwmon.log"},
    {"g": "日志", "id": "log-audit", "label": "操作审计（尾 40）",
     "cmd": "tail -n 40 %s" % AUDIT_LOG},
    {"g": "日志", "id": "log-wifi", "label": "WiFi 加载日志",
     "cmd": "tail -n 40 /userdata/aic_wifi_load.log"},
    {"g": "日志", "id": "log-journal", "label": "系统 journal（尾 30）",
     "cmd": "journalctl -n 30 --no-pager -o short 2>&1 | tail -30"},
    # ---- 快捷脚本 ----
    {"g": "脚本", "id": "sh-rescue", "label": "WiFi 急救", "timeout": 60,
     "cmd": "timeout 50 /bin/bash /userdata/scripts/wifi_rescue.sh 2>&1 | tail -30"},
    {"g": "脚本", "id": "sh-vnc", "label": "启动 VNC", "timeout": 45,
     "cmd": "timeout 40 /bin/bash /userdata/scripts/start_vnc.sh 2>&1 | tail -20"},
    {"g": "脚本", "id": "sh-opboot", "label": "启动 openpilot", "timeout": 45,
     "cmd": "timeout 40 /bin/bash /userdata/scripts/op_boot.sh 2>&1 | tail -20"},
    {"g": "脚本", "id": "sh-camera", "label": "摄像头守护执行一次", "danger": 1, "timeout": 45,
     "cmd": "timeout 40 /bin/bash /userdata/scripts/camera_watch.sh 2>&1 | tail -20"},
]

CMD_MAP = {c["id"]: c for c in CMD_SPECS}


# ============================ 分区占用构成 ============================
_MOUNT_CACHE = {}


def mount_breakdown(mount, topn=8):
    """该挂载点下顶层目录占用 TOP，**只统计真正落在本文件系统上的内容**。

    关键点：/ 下面挂着 /userdata、/mapdata 等独立分区，它们各有自己的器件，
    占用绝不能算进 / 的 5.8G 里。用 st_dev 区分是否同一文件系统，
    再用 du -sx 保证不跨文件系统重复统计。
    返回 dict：{"items": [...], "other_mp": [...], "shown_sum": bytes, "fs_used": bytes}
    """
    now = time.time()
    c = _MOUNT_CACHE.get(mount)
    if c and now - c[0] < (300 if mount == "/" else 90):
        return c[1]
    if not os.path.isdir(mount):
        return {"items": [], "other_mp": [], "shown_sum": 0, "fs_used": 0}
    rows = []
    other_mp = []
    fs_used = 0
    try:
        try:
            fs_used = shutil.disk_usage(mount).used
        except Exception:
            fs_used = 0
        try:
            root_dev = os.stat(mount).st_dev
        except Exception:
            root_dev = None
        # 真实块设备分区集合：只有这些才值得告诉用户"这是独立分区"
        real_mp = set(discover_mounts())
        # overlay 挂载会遮蔽底下的原生文件（如 /usr/share），du -x 走过去只看到
        # overlay 的那一份，底层原始文件仍占着根分区的块，就成了"看不见的占用"。
        # 这里记下所有 overlay upperdir 落在本分区的位置，稍后把差额补回对应顶层目录。
        shadowed = []
        try:
            with open("/proc/mounts", "r", errors="replace") as f:
                for line in f:
                    p = line.split()
                    if len(p) < 4 or p[2] != "overlay":
                        continue
                    mp = p[1]
                    if os.path.dirname(mp) != mount.rstrip("/") and mount != "/":
                        continue
                    shadowed.append(mp)
        except Exception:
            pass
        sub = []
        for x in os.listdir(mount):
            p = os.path.join(mount, x)
            if os.path.islink(p):
                continue
            try:
                st = os.stat(p)
            except Exception:
                continue
            # 不同 st_dev = 另一个文件系统，空间不属于本分区
            if root_dev is not None and st.st_dev != root_dev:
                # 只列真实分区（proc/sys/dev/run 等虚拟文件系统不列，否则满屏噪音）
                if p in real_mp:
                    other_mp.append(x)
                continue
            if os.path.isdir(p):
                sub.append(p)
            elif os.path.isfile(p):
                rows.append({"name": x, "bytes": st.st_blocks * 512})
        if sub:
            # -s 汇总，--block-size=1 按实际占用块（与 df 的 Used 同口径），-x 不跨文件系统
            r = subprocess.run(["du", "-s", "--block-size=1", "-x", "--"] + sub,
                               capture_output=True, text=True, timeout=90, errors="replace")
            for line in r.stdout.splitlines():
                if "\t" not in line:
                    continue
                sz, p = line.split("\t", 1)
                b = parse_du_size(sz.strip())
                if b is None:
                    continue
                rows.append({"name": os.path.basename(p.rstrip("/")), "bytes": b})
        rows.sort(key=lambda x: -x["bytes"])
    except Exception:
        pass
    top_items = rows[:topn]
    res = {"items": top_items, "other_mp": sorted(other_mp),
           "shown_sum": sum(x["bytes"] for x in top_items), "fs_used": fs_used}
    _MOUNT_CACHE[mount] = (now, res)
    return res


def parse_du_size(s):
    """`du -sh` / `-sb` 输出转字节。注意 -sb 已经是字节，-sh 带单位。"""
    m = re.match(r"([\d.]+)\s*([KMGTPE]?)", s.strip(), re.I)
    if not m:
        return None
    n = float(m.group(1))
    unit = m.group(2).upper()
    if not unit:
        return int(n)  # 无单位：du -sb 输出就是字节
    return int(n * {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3,
                    "T": 1024 ** 4, "E": 1024 ** 6, "P": 1024 ** 5}[unit])


# ============================ WiFi 扫描 / 连接 ============================
def _decode_ssid(s):
    """wpa_cli 输出里的 \\xNN 十六进制转 UTF-8。"""
    if not s:
        return s
    try:
        if "\\x" in s:
            b = bytearray()
            i = 0
            while i < len(s):
                if s[i] == "\\" and i + 3 < len(s) and s[i + 1] == "x":
                    try:
                        b.append(int(s[i + 2:i + 4], 16))
                        i += 4
                        continue
                    except ValueError:
                        pass
                b.extend(s[i].encode("utf-8"))
                i += 1
            return b.decode("utf-8", "replace")
    except Exception:
        pass
    return s


def _wpa(args, timeout=20):
    try:
        r = subprocess.run(["/usr/sbin/wpa_cli", "-i", IFACE] + args,
                           capture_output=True, text=True, timeout=timeout, errors="replace")
        return r.stdout or ""
    except Exception:
        return ""


def wifi_saved():
    out = _wpa(["list_networks"])
    rows = []
    for line in out.splitlines()[1:]:
        p = line.split("\t")
        if len(p) < 2:
            continue
        rows.append({"id": p[0], "ssid": _decode_ssid(p[1]),
                     "flags": p[3] if len(p) > 3 else ""})
    return rows


def wifi_status():
    out = _wpa(["status"])
    kv = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k] = v
    return {
        "ssid": _decode_ssid(kv.get("ssid", "-")), "ip": kv.get("ip_address", "-"),
        "state": kv.get("wpa_state", "-"), "id": kv.get("id", "-"),
        "freq": kv.get("freq", "-"), "bssid": kv.get("bssid", "-"),
    }


def wifi_rssi():
    out = _wpa(["signal_poll"])
    for line in out.splitlines():
        if line.startswith("RSSI="):
            return line.split("=", 1)[1].strip()
    return "-"


def guard_state():
    """6666 守护的实时判定：决定切网会不会被抢回。"""
    try:
        r = subprocess.run(["systemctl", "is-active", "wifi-6666-guard.service"],
                           capture_output=True, text=True, timeout=5)
        active = r.stdout.strip() == "active"
    except Exception:
        active = False
    # 扫描里是否有 6666（守护只在 6666 可见时抢）
    scan = _wpa(["scan_results"], timeout=15)
    vis = any(l.split("\t")[-1].strip() == "6666" for l in scan.splitlines())
    cur = wifi_status().get("ssid", "-")
    return {"guard_active": active, "ap6666_visible": vis, "current": cur}


def wifi_scan(force=True):
    """手动触发扫描。先 scan 等结果，再解析。"""
    if force:
        _wpa(["scan"], timeout=15)
        time.sleep(3)
    out = _wpa(["scan_results"], timeout=20)
    rows = []
    for line in out.splitlines()[1:]:
        p = line.split("\t")
        if len(p) < 5:
            continue
        try:
            freq = int(p[1]); rssi = int(p[2])
        except ValueError:
            continue
        ssid = _decode_ssid(p[4])
        flags = p[3] if len(p) > 3 else ""
        secure = "WPA" in flags or "WEP" in flags or "SAE" in flags
        rows.append({"bssid": p[0], "freq": freq,
                     "band": "5G" if freq > 4000 else "2.4G",
                     "rssi": rssi, "ssid": ssid or "(隐藏网络)",
                     "secure": secure, "flags": flags})
    # 同 SSID 去重，保留最强信号
    best = {}
    for r in rows:
        k = r["ssid"]
        if k not in best or r["rssi"] > best[k]["rssi"]:
            best[k] = r
    lst = sorted(best.values(), key=lambda x: -x["rssi"])
    return lst


def wifi_connect(ssid, password):
    """连接指定 WiFi。风险：frp 隧道走 WiFi，切网会断面板自身，需前端先警告。"""
    if not ssid:
        return {"ok": False, "error": "SSID 为空"}
    st = wifi_status()
    if st.get("ssid") == ssid:
        return {"ok": False, "error": "当前已连接该网络"}
    saved = {r["ssid"]: r["id"] for r in wifi_saved()}
    lock_note = ""
    try:
        # 与设备既有写操作串行，避免和 WD1/WD2/WD3 打架
        r = subprocess.run(["flock", "-w", "12", "/run/wifi_ops.lock",
                            "/usr/sbin/wpa_cli", "-i", IFACE, "select_network", saved.get(ssid, "-1")],
                           capture_output=True, text=True, timeout=25, errors="replace")
        out = (r.stdout or "") + (r.stderr or "")
    except Exception as ex:
        return {"ok": False, "error": "执行失败：%s" % ex}
    if "OK" not in out:
        # 未保存过 -> 需要 add_network + set_network
        try:
            nid = _wpa(["add_network"]).strip().splitlines()[-1].strip()
            _wpa(["set_network", nid, "ssid", '"%s"' % ssid])
            if password:
                _wpa(["set_network", nid, "psk", '"%s"' % password])
            else:
                _wpa(["set_network", nid, "key_mgmt", "NONE"])
            _wpa(["enable_network", nid])
            out2 = _wpa(["select_network", nid])
            lock_note = "（新建配置 id=%s）" % nid
            if "OK" not in out2:
                return {"ok": False, "error": "连接指令被拒绝：%s" % (out2.strip()[:200] or out.strip()[:200])}
        except Exception as ex:
            return {"ok": False, "error": "新建配置失败：%s" % ex}
    # 等链路起来
    for _ in range(12):
        time.sleep(1)
        if wifi_status().get("wpa_state") == "COMPLETED":
            break
    st2 = wifi_status()
    g = guard_state()
    return {"ok": True, "status": st2, "guard": g, "note": lock_note}


def wifi_disconnect():
    out = _wpa(["disconnect"])
    return {"ok": "OK" in out, "out": out.strip()[:200]}


# ===== 局域网发现（只读）=====
_LAN_CACHE = {"ts": 0, "data": None}


def _read_arp():
    """读 /proc/net/arp，拿到已知邻居。"""
    out = []
    try:
        with open("/proc/net/arp", "r") as f:
            for line in f.read().splitlines()[1:]:
                p = line.split()
                if len(p) < 6:
                    continue
                ip, mac, dev = p[0], p[3], p[5]
                if mac == "00:00:00:00:00:00":
                    continue
                out.append({"ip": ip, "mac": mac, "iface": dev})
    except Exception:
        pass
    return out


def _local_ip():
    """当前 WiFi 网卡的 IP / 前缀长度。"""
    ip, plen = "-", 24
    try:
        r = subprocess.run(["ip", "-o", "-4", "addr", "show", "dev", IFACE],
                           capture_output=True, text=True, timeout=5)
        for line in (r.stdout or "").splitlines():
            for tok in line.split():
                if "/" in tok and tok.count(".") == 3:
                    ip, plen = tok.split("/")
                    return ip, int(plen)
    except Exception:
        pass
    return ip, plen


def _hostname(ip, timeout=1):
    """反解主机名，失败就返回空。过滤 /etc/hosts 里的占位名。"""
    try:
        r = subprocess.run(["timeout", str(timeout), "getent", "hosts", ip],
                           capture_output=True, text=True, timeout=timeout + 2,
                           errors="replace")
        parts = (r.stdout or "").split()
        if len(parts) >= 2:
            nm = parts[1].strip()
            if nm and not nm.startswith("_") and nm.lower() not in ("localhost", "localhost.localdomain"):
                return nm
    except Exception:
        pass
    return ""


def lan_scan(ping=True):
    """局域网设备发现：ARP 表 + 可选 ping 唤醒 + 反解主机名。
    纯只读，不修改任何网络配置。结果缓存 20 秒避免连点。"""
    now = time.time()
    if _LAN_CACHE["data"] and now - _LAN_CACHE["ts"] < 20:
        d = dict(_LAN_CACHE["data"])
        d["cached"] = True
        return d

    ip, plen = _local_ip()
    if ping and ip != "-" and plen <= 24:
        # 只对 /24 及更小网段做并发 ping 唤醒（限制 50 并发，避免瞬间拉起 254 个进程压垮 Orin）
        base = ip.rsplit(".", 1)[0]
        try:
            subprocess.run(
                ["sh", "-c",
                 "seq 1 254 | xargs -P 50 -I{} ping -c1 -W1 %s.{} >/dev/null 2>&1" % base],
                capture_output=True, timeout=30)
        except Exception:
            pass

    arp = _read_arp()
    seen = set()
    devs = []
    # 本机不会出现在自己的 ARP 表里，主动补一条
    my_mac = ""
    for a in arp:
        if a["ip"] == ip:
            my_mac = a["mac"]
            break
    if not my_mac:
        try:
            with open("/sys/class/net/%s/address" % IFACE) as f:
                my_mac = f.read().strip()
        except Exception:
            my_mac = ""
    if ip != "-":
        devs.append({"ip": ip, "mac": my_mac, "name": "", "self": True})
        seen.add(ip)
    for a in arp:
        if a["iface"] != IFACE:
            continue
        if a["ip"] in seen:
            continue
        seen.add(a["ip"])
        name = _hostname(a["ip"])
        devs.append({"ip": a["ip"], "mac": a["mac"],
                     "name": name, "self": False})
    # 自己排最前，其余按 IP 末段数字排序
    def _k(d):
        try:
            return (0 if d["self"] else 1, int(d["ip"].rsplit(".", 1)[1]))
        except Exception:
            return (2, 0)
    devs.sort(key=_k)
    for d in devs:
        if d["self"] and not d["name"]:
            try:
                d["name"] = socket.gethostname()
            except Exception:
                pass
    data = {"ok": True, "local_ip": ip, "prefix": plen,
            "iface": IFACE, "count": len(devs), "devices": devs,
            "cached": False, "ts": int(now)}
    _LAN_CACHE["ts"] = now
    _LAN_CACHE["data"] = data
    return data


def lan_ping(ip):
    """单点 ping，IP 严格校验，只允许同网段，绝不拼命令。"""
    if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip or ""):
        return {"ok": False, "error": "IP 格式非法"}
    octets = [int(x) for x in ip.split(".")]
    if any(o < 0 or o > 255 for o in octets):
        return {"ok": False, "error": "IP 越界"}
    local_ip, _ = _local_ip()
    if local_ip != "-" and local_ip.rsplit(".", 1)[0] != ip.rsplit(".", 1)[0]:
        return {"ok": False, "error": "仅允许探测本网段设备"}
    try:
        r = subprocess.run(["ping", "-c", "1", "-W", "2", ip],
                           capture_output=True, text=True, timeout=6, errors="replace")
        out = (r.stdout or "") + (r.stderr or "")
        alive = r.returncode == 0 and "0% packet loss" in out
        ms = "-"
        m = re.search(r"time=([\d.]+)\s*ms", out)
        if m:
            ms = m.group(1)
        return {"ok": True, "alive": alive, "ms": ms}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


def cmd_catalog():
    out = []
    for c in CMD_SPECS:
        out.append({"id": c["id"], "g": c["g"], "label": c["label"],
                    "danger": 1 if c.get("danger") else 0})
    return out


def run_command(user, cid):
    spec = CMD_MAP.get(cid)
    if not spec:
        return {"ok": False, "error": "命令不在白名单"}
    to = spec.get("timeout", 60)
    t0 = time.time()
    try:
        r = subprocess.run(["/bin/bash", "-c", spec["cmd"]],
                           capture_output=True, text=True, timeout=to, errors="replace")
        out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.stderr else "")
        rc = r.returncode
    except subprocess.TimeoutExpired:
        out, rc = "[超时] 命令 %ds 内未结束，已终止" % to, -9
    except Exception as ex:
        out, rc = "[异常] %s" % ex, -1
    ms = int((time.time() - t0) * 1000)
    audit(user, "cmd:" + cid, spec["label"], rc=rc, ms=ms)
    return {"ok": True, "id": cid, "label": spec["label"],
            "out": out[-40000:], "rc": rc, "ms": ms,
            "ts": time.strftime("%H:%M:%S"), "restart_self": bool(spec.get("restart_self"))}


# ============================ 页面 ============================
LOGIN_PAGE = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · Orin 域控测控中心</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
:root{--bg:#eef1f5;--card:#fff;--fg:#1a2230;--mut:#64748b;--bd:#dde3ea;--ok:#16a34a;--hot:#dc2626}
@media (prefers-color-scheme:dark){:root{--bg:#0a0f16;--card:#121a24;--fg:#e6edf3;--mut:#7d8b9c;--bd:#1e2a38;--ok:#22c55e}}
body{background:var(--bg);color:var(--fg);font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
.box{background:var(--card);border:1px solid var(--bd);border-radius:16px;padding:34px 30px;width:min(360px,100%);
box-shadow:0 18px 50px rgba(0,0,0,.08)}
.logo{width:44px;height:44px;border-radius:11px;background:var(--ok);color:#fff;display:flex;align-items:center;
justify-content:center;font-weight:700;font-size:14px;letter-spacing:.5px;margin-bottom:16px}
h1{font-size:17px;font-weight:600;margin-bottom:5px}
.sub{font-size:12px;color:var(--mut);margin-bottom:22px}
label{display:block;font-size:12px;color:var(--mut);margin:12px 0 6px}
input{width:100%;background:var(--bg);border:1px solid var(--bd);border-radius:9px;padding:11px 13px;
font-size:14px;color:var(--fg);font-family:inherit;outline:none;transition:border-color .2s}
input:focus{border-color:var(--ok)}
button{width:100%;margin-top:20px;background:var(--ok);color:#fff;border:none;border-radius:9px;
padding:12px;font-size:14px;font-weight:600;cursor:pointer;font-family:inherit;transition:opacity .2s}
button:hover{opacity:.9}button:disabled{opacity:.55;cursor:default}
.err{color:var(--hot);font-size:12px;margin-top:12px;min-height:16px}
.foot{font-size:11px;color:var(--mut);margin-top:20px;line-height:1.6;border-top:1px solid var(--bd);padding-top:14px}
</style></head><body>
<form class="box" id="f" autocomplete="on">
  <div class="logo">ORIN</div>
  <h1>域控综合测控中心</h1>
  <div class="sub">需要系统账号登录后访问</div>
  <label for="u">用户名</label>
  <input id="u" name="u" autocomplete="username" value="nvidia" required>
  <label for="p">密码</label>
  <input id="p" name="p" type="password" autocomplete="current-password" required>
  <button id="b" type="submit">登录</button>
  <div class="err" id="e"></div>
  <div class="foot">登录状态保持 12 小时。所有控制域操作会写入审计日志。</div>
</form>
<script>
document.getElementById('f').addEventListener('submit',function(ev){
  ev.preventDefault();
  var b=document.getElementById('b'),e=document.getElementById('e');
  b.disabled=true;b.textContent='验证中…';e.textContent='';
  fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({u:document.getElementById('u').value,p:document.getElementById('p').value})})
  .then(function(r){return r.json()})
  .then(function(d){
    if(d.ok){location.replace('/')}
    else{b.disabled=false;b.textContent='登录';e.textContent=d.error||'用户名或密码错误'}
  }).catch(function(x){b.disabled=false;b.textContent='登录';e.textContent='连接失败：'+x});
});
document.getElementById('p').focus();
</script></body></html>"""


PAGE = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Orin · 域控综合测控中心</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
:root{
  --bg:#eef1f5; --card:#ffffff; --card2:#f5f7fa; --fg:#1a2230; --mut:#64748b; --bd:#dde3ea;
  --c1:#2563eb; --c2:#9333ea; --c3:#0891b2; --ok:#16a34a; --warn:#d97706; --hot:#dc2626; --track:#e5e7eb;
  --safe:#16a34a; --lock:#94a3b8; --mono:ui-monospace,Consolas,"Courier New",monospace;
  /* 环形仪表尺寸：与主题无关，深色块不重复声明 */
  --ring-w:7px; --ring-d:68px;
}
@media (prefers-color-scheme:dark){
  :root{
    --bg:#0a0f16; --card:#121a24; --card2:#0e1620; --fg:#e6edf3; --mut:#7d8b9c; --bd:#1e2a38;
    --c1:#3b82f6; --c2:#a855f7; --c3:#06b6d4; --ok:#22c55e; --warn:#f59e0b; --hot:#ef4444; --track:#1c2734;
    --lock:#5b6b7c;
  }
}
body{background:var(--bg);color:var(--fg);font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;padding:18px;line-height:1.5;-webkit-font-smoothing:antialiased}
.wrap{max-width:1240px;margin:0 auto}
header{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;padding:2px 2px 14px}
.brand{display:flex;align-items:center;gap:12px}
.logo{width:38px;height:38px;border-radius:9px;background:var(--ok);color:var(--bg);display:flex;align-items:center;justify-content:center;font-weight:700;font-size:13px;letter-spacing:.5px}
.brand h1{font-size:17px;font-weight:600}
.brand .sub{font-size:12px;color:var(--mut);margin-top:2px}
.hstat{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.badge{display:flex;align-items:center;gap:7px;background:var(--card);border:1px solid var(--bd);border-radius:20px;padding:6px 13px;font-size:12px;color:var(--mut)}
.badge b{color:var(--fg);font-weight:600}
.dot{width:8px;height:8px;border-radius:50%;background:var(--ok)}
.clock{font-variant-numeric:tabular-nums;font-size:13px;color:var(--mut)}
.logout{background:var(--card);border:1px solid var(--bd);border-radius:20px;padding:6px 13px;font-size:12px;color:var(--mut);cursor:pointer;font-family:inherit}
.logout:hover{border-color:var(--hot);color:var(--hot)}
nav{display:flex;gap:6px;border-bottom:1px solid var(--bd);margin-bottom:18px;overflow-x:auto}
nav button{background:none;border:none;border-bottom:2px solid transparent;color:var(--mut);font-size:14px;padding:10px 16px;cursor:pointer;white-space:nowrap;font-family:inherit}
nav button.on{color:var(--fg);border-bottom-color:var(--ok);font-weight:600}
.tab{display:none}.tab.on{display:block}
/* 类名为历史命名（原本 5 列），现为 4 列；保留类名避免牵动其它引用 */
.grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:11px;margin-bottom:13px}
@media(max-width:1080px){.grid4{grid-template-columns:repeat(2,1fr);--ring-w:8px;--ring-d:76px}}
@media(max-width:600px){.grid4{grid-template-columns:repeat(2,1fr)}}
.stat{background:var(--card);border:1px solid var(--bd);border-radius:11px;padding:11px 13px}
.stat .lab{font-size:11.5px;color:var(--mut);display:flex;align-items:center;gap:6px;min-width:0}
.stat .lab i{width:6px;height:6px;border-radius:2px;display:inline-block;flex:none}
.stat .val{font-size:24px;font-weight:600;margin:6px 0 1px;font-variant-numeric:tabular-nums;letter-spacing:-.5px}
.stat .val small{font-size:12.5px;font-weight:400;color:var(--mut);margin-left:2px}
.stat .foot{font-size:10.5px;color:var(--mut);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* 脚注第二行：口径说明，常驻显示（解释的是口径而非数值） */
.stat .foot.note{font-size:9.5px;opacity:.72;margin-top:1px}
/* 环形卡：横向排版（环在左、文字列在右），4 张卡压到同一高度 ~100px。
   用 grid-areas 而不用 flex：HTML 是扁平结构（lab/ring/val/foot/note/track 平级），
   ring 需要跨前 4 行、track 单独占末行通栏，flex 做不到。
   note 行可能为空（cpu/gpu 有值、降级时为空），grid 会自动收成 0 高，无需额外处理。 */
.stat.rc{display:grid;grid-template-columns:var(--ring-d) minmax(0,1fr);
  grid-template-areas:"ring lab" "ring val" "ring foot" "ring note" "bar bar";
  column-gap:13px;align-items:center}
.stat.rc .ring{grid-area:ring;align-self:center;margin:0}
.stat.rc .lab{grid-area:lab;align-self:end}
.stat.rc .val{grid-area:val;font-size:20px;margin:1px 0 0;align-self:start;white-space:nowrap}
.stat.rc .foot{grid-area:foot;align-self:start}
.stat.rc .foot.note{grid-area:note;align-self:start}
.stat.rc .track{grid-area:bar;margin-top:7px}
/* 负载卡通栏：与上方环形卡同一视觉节奏（数字左、说明右、条在底）。
   原来 lab/val/foot/note/loadgrid 纵向堆 5 行，整条高 150px，比 4 张环形卡加起来还抢眼。
   两个 .foot 用 :first-of-type 区分：foot 在上、note 在下，各自靠底对齐到 val 的下沿。
   第二列取 auto 而非 1fr：1fr 会把说明推到卡片最右缘，离数字太远看着散。 */
.stat.wide{grid-column:1/-1;display:grid;
  grid-template-columns:auto auto minmax(0,1fr);
  grid-template-areas:"lab lab lab" "val f1 f1" "val f2 f2" "load load load";
  column-gap:14px}
.stat.wide .lab{grid-area:lab}
.stat.wide .val{grid-area:val;margin:3px 0 0;align-self:start}
.stat.wide .foot{grid-area:f1;text-align:left;align-self:end;margin-bottom:2px}
.stat.wide .foot.note{grid-area:f2;text-align:left;align-self:start;margin-top:2px}
.stat.wide .loadgrid{grid-area:load}
.loadgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:7px 20px;margin-top:10px}
@media(max-width:900px){.loadgrid{grid-template-columns:1fr}}
.lg .lt{display:flex;justify-content:space-between;font-size:10.5px;color:var(--mut)}
.lg .lt b{color:var(--fg);font-weight:600;font-variant-numeric:tabular-nums}
.track{height:5px;background:var(--track);border-radius:5px;margin-top:8px;overflow:hidden}
.track>div{height:100%;border-radius:5px;transition:width .5s ease}
/* ===== 环形仪表（纯 CSS conic-gradient + 两个伪元素）=====
   --p  : 进度，无单位数字（0-100），唯一写入者 = setRing()
          conic-gradient 内用 calc(var(--p) * 1%)，rotate 内用 calc(var(--p) * 3.6deg)
          若存成 "37%" 则 percentage × angle 在 calc 中非法，整条 transform 被丢弃
   --ring: 进度颜色，唯一写入者 = setRing()
   起始角：CSS 渐变 0deg 指向正上方（12 点），顺时针增大。
          ::after 的基础位置（translateY 上移到环带）本身就在 12 点，
          因此两者都从 0 开始即可对齐，0% 落在 12 点、50% 落在 6 点、100% 回到 12 点。
          不要再写 from -90deg / -90deg 偏移：那会让 0% 落到 9 点。
   默认（不支持 conic-gradient 时）：隐藏环、显示横条 —— 正向降级，不写 not 分支 */
.ring{display:none;position:relative;width:var(--ring-d);height:var(--ring-d);border-radius:50%;
  margin:4px auto 2px;background:var(--track)}
.ring::before{content:"";position:absolute;inset:var(--ring-w);border-radius:50%;background:var(--card);
  display:flex;align-items:center;justify-content:center}
.ring::after{content:"";position:absolute;left:50%;top:50%;
  width:var(--ring-w);height:var(--ring-w);border-radius:50%;
  margin-left:calc(var(--ring-w) / -2);margin-top:calc(var(--ring-w) / -2);
  background:var(--ring);
  transform:rotate(calc(var(--p) * 3.6deg)) translateY(calc(var(--ring-d) / -2 + var(--ring-w) / 2));
  transform-origin:50% 50%;
  transition:background .4s ease}
.ring.zero::after{display:none}
.ring b{position:absolute;left:0;right:0;top:50%;transform:translateY(-50%);
  text-align:center;font-size:10.5px;font-weight:600;color:var(--mut);z-index:1;
  /* 内圈直径只有 ~58px：传感器名（如「SoC 结温」）必须截断，否则溢出环外 */
  padding:0 5px;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.rc .track{display:block}
@supports (background:conic-gradient(from 0deg,red,blue)){
  .ring{display:block;
    background:conic-gradient(var(--ring) 0 calc(var(--p) * 1%), var(--track) calc(var(--p) * 1%) 100%)}
  .rc .track{display:none}
}
@media(max-width:600px){
  /* 窄屏强制回退到横条：环在 2 列布局下会挤压数值。
     同时把网格槽位收成单列，否则 ring 隐藏后左侧留一块 --ring-d 的空白 */
  .ring{display:none}
  .rc .track{display:block}
  .stat.rc{grid-template-columns:minmax(0,1fr);
    grid-template-areas:"lab" "val" "foot" "note" "bar"}
  .stat.rc .lab{align-self:start}
  .stat.rc .val{font-size:21px}
}
.panel{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:16px 18px;margin-bottom:14px}
.panel h2{font-size:14px;font-weight:600;display:flex;align-items:center;gap:9px;margin-bottom:3px}
.panel h2::before{content:"";width:3px;height:14px;background:var(--ok);border-radius:2px}
.panel h2 .act{margin-left:auto;display:flex;gap:8px;align-items:center;font-weight:400}
.panel .desc{font-size:11px;color:var(--mut);margin:0 0 12px 12px}
.legend{display:flex;gap:16px;justify-content:flex-end;font-size:12px;color:var(--mut);margin-bottom:4px;flex-wrap:wrap}
.legend span{display:flex;align-items:center;gap:6px}
.legend i{width:9px;height:3px;border-radius:2px;display:inline-block}
.chartbox{position:relative;height:220px}
canvas{width:100%;height:100%;display:block}
.cores{display:grid;grid-template-columns:repeat(3,1fr);gap:10px 20px}
@media(max-width:820px){.cores{grid-template-columns:repeat(2,1fr)}}
@media(max-width:520px){.cores{grid-template-columns:1fr}}
.core .top{display:flex;justify-content:space-between;font-size:12px;margin-bottom:5px}
.core .top .nm{color:var(--mut)}
.core .top .fr{color:var(--mut);font-size:11px;margin-left:8px}
.core .top .pc{font-variant-numeric:tabular-nums}
.core .track{margin-top:0;height:7px}
.temps{display:grid;grid-template-columns:repeat(5,1fr);gap:10px}
@media(max-width:820px){.temps{grid-template-columns:repeat(3,1fr)}}
@media(max-width:520px){.temps{grid-template-columns:repeat(2,1fr)}}
.tp{background:var(--card2);border:1px solid var(--bd);border-radius:9px;padding:10px 12px;display:flex;align-items:center;justify-content:space-between}
.tp .n{font-size:12px;color:var(--mut)}.tp .t{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
.tp .t i{width:6px;height:6px;border-radius:50%;display:inline-block;margin-right:7px;vertical-align:middle}
.parts{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;align-items:start}
@media(max-width:1180px){.parts{grid-template-columns:repeat(3,1fr)}}
@media(max-width:880px){.parts{grid-template-columns:repeat(2,1fr)}}
@media(max-width:560px){.parts{grid-template-columns:1fr}}
.dsum{display:flex;align-items:center;gap:14px;flex-wrap:wrap;padding:11px 14px;margin-bottom:12px;
  background:var(--card2);border:1px solid var(--bd);border-radius:10px;font-size:12px}
.dsum .dl{font-weight:600;font-size:13px}
.dsum .db{flex:1;min-width:160px;height:9px;border-radius:5px;background:var(--track);overflow:hidden;display:flex}
.dsum .db i{height:100%}
.dsum .dn{color:var(--mut);font-variant-numeric:tabular-nums}
.part{background:var(--card2);border:1px solid var(--bd);border-radius:10px;padding:13px 15px}
.part .ph{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:9px}
.part .ph .pm{font-size:13px;font-weight:600;word-break:break-all}
.part .ph .pm .pmp{font-style:normal;font-weight:400;font-size:11px;color:var(--mut);margin-left:6px;font-family:var(--mono)}
.part .ph .pp{font-size:18px;font-weight:600;font-variant-numeric:tabular-nums;margin-left:8px}
.part .puse{font-size:11px;color:var(--mut);line-height:1.45;margin:-4px 0 9px;
  display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical;overflow:hidden}
.part .line{height:10px;border-radius:6px;background:var(--track);overflow:hidden;display:flex}
.part .line .u{height:100%}
.part .nums{display:flex;gap:12px;font-size:11px;color:var(--mut);margin-top:8px;flex-wrap:wrap}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
.kvi{background:var(--card2);border:1px solid var(--bd);border-radius:9px;padding:13px 15px}
.kvi .k{font-size:12px;color:var(--mut);margin-bottom:5px}
.kvi .v{font-size:17px;font-weight:600;font-variant-numeric:tabular-nums;word-break:break-all}
.kvi .v small{font-size:12px;font-weight:400;color:var(--mut)}
/* GNSS / IMU 单卡布局：主指标大卡 + 次要指标小格 */
.gcard{display:flex;flex-direction:column;gap:14px}
/* 左右并排双卡容器：GNSS 与 IMU 各占一列，两列等高不留空档 */
.duo{display:grid;grid-template-columns:1fr 1fr;gap:16px;align-items:stretch}
@media(max-width:900px){.duo{grid-template-columns:1fr}}
.duo>.panel{margin-bottom:0;display:flex;flex-direction:column}
.duo>.panel>.gcard{flex:1}
.duo>.panel>.gcard>.ghero{flex:0 0 auto}
/* 竖向堆叠：主指标在三块之间改成上下排列，一行一个、更清晰 */
.gvert .ghero{grid-template-columns:1fr;gap:9px}
.gvert .ghero .gh{padding:12px 15px;display:flex;align-items:baseline;justify-content:space-between;
  gap:10px;flex-wrap:wrap}
.gvert .ghero .gh .gk{margin-bottom:0;flex:0 0 auto;min-width:78px}
.gvert .ghero .gh .gv{font-size:22px;flex:1;text-align:right}
.gvert .ghero .gh .gs{margin-top:0;flex:0 0 100%;padding-top:2px}
/* 成对指标挤在同一行：如 纬度+经度、速度+航向，省掉半屏高度 */
.gvert .ghero .gh .gv.pair{display:flex;justify-content:flex-end;align-items:baseline;
  gap:16px;flex-wrap:wrap}
.gvert .ghero .gh .gv.pair .pv{display:flex;align-items:baseline;gap:4px;white-space:nowrap}
.gvert .ghero .gh .gv.pair .pv em{font-style:normal;font-size:10.5px;font-weight:400;
  color:var(--mut);letter-spacing:0}
@media(max-width:1100px){
  .gvert .ghero .gh .gv.pair{font-size:19px;gap:10px}
}
/* 竖向模式下小格：一行 2 列，成对可读 */
.gvert .gmini{grid-template-columns:repeat(2,1fr);gap:8px}
.gvert .gmini .gm{padding:9px 12px;display:flex;align-items:baseline;justify-content:space-between}
.gvert .gmini .gm .mk{margin-bottom:0}
@media(max-width:1200px){.gvert .gmini{grid-template-columns:repeat(3,1fr)}}
@media(max-width:560px){.gvert .gmini{grid-template-columns:repeat(2,1fr)}}
.ghero{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
@media(max-width:760px){.ghero{grid-template-columns:1fr}}
.ghero .gh{background:var(--card2);border:1px solid var(--bd);border-radius:12px;padding:16px 18px}
.ghero .gh .gk{font-size:11.5px;color:var(--mut);margin-bottom:6px;display:flex;align-items:center;gap:6px}
.ghero .gh .gv{font-size:25px;font-weight:600;font-variant-numeric:tabular-nums;letter-spacing:-.5px;line-height:1.15}
.ghero .gh .gv small{font-size:12.5px;font-weight:400;color:var(--mut);margin-left:3px;letter-spacing:0}
.ghero .gh .gs{font-size:11px;color:var(--mut);margin-top:6px}
.gmini{display:grid;grid-template-columns:repeat(6,1fr);gap:9px}
@media(max-width:1000px){.gmini{grid-template-columns:repeat(3,1fr)}}
@media(max-width:600px){.gmini{grid-template-columns:repeat(2,1fr)}}
.gmini .gm{background:var(--card2);border:1px solid var(--bd);border-radius:9px;padding:10px 12px}
.gmini .gm .mk{font-size:11px;color:var(--mut);margin-bottom:4px}
.gmini .gm .mv{font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
.gmini .gm .mv small{font-size:11px;font-weight:400;color:var(--mut);margin-left:2px}
.qbadge{font-size:11px;padding:2px 9px;border-radius:20px;font-weight:600;display:inline-block}
.qbadge.good{background:rgba(22,163,74,.13);color:var(--ok)}
.qbadge.mid{background:rgba(217,119,6,.13);color:var(--warn)}
.qbadge.bad{background:rgba(220,38,38,.13);color:var(--hot)}
.subt{font-size:12px;font-weight:600;color:var(--mut);margin-bottom:9px;display:flex;align-items:center;gap:8px}
.subt::before{content:"";width:3px;height:11px;background:var(--c3);border-radius:2px}
.subh{font-weight:400;color:var(--mut)}
.dupwarn{margin-top:12px;border-radius:10px;padding:11px 14px;font-size:12px;border:1px solid;line-height:1.65}
.dupwarn.info{background:rgba(8,145,178,.08);border-color:rgba(8,145,178,.3);color:var(--c3)}
.dupwarn.warn{background:rgba(217,119,6,.08);border-color:rgba(217,119,6,.32);color:var(--warn)}
.dupwarn.crit{background:rgba(220,38,38,.08);border-color:rgba(220,38,38,.32);color:var(--hot)}
.sigbars{display:inline-flex;align-items:flex-end;gap:2px;height:14px}
.sigbars i{width:3px;border-radius:1px;background:var(--track);display:block}
.sigbars i.on{background:var(--ok)}
.sigbars i.on.w{background:var(--warn)}
.sigbars i.on.h{background:var(--hot)}
/* 分区卡可点击 */
.part{cursor:pointer;transition:border-color .15s,transform .15s}
.part:hover{border-color:var(--c1);transform:translateY(-1px)}
.part .expand{font-size:11px;color:var(--mut);margin-top:8px;display:flex;align-items:center;gap:5px;
border-top:1px dashed var(--bd);padding-top:8px;justify-content:space-between}
.part .expand .go{color:var(--c1)}
.part .breakdown{margin-top:8px;font-size:11px;color:var(--mut);display:none;line-height:1.8}
.part.open .breakdown{display:block}
.part .breakdown b{color:var(--fg);font-weight:600}
.part .breakdown .row{display:flex;justify-content:space-between;gap:10px}
.part .breakdown .row>span{font-family:var(--mono);display:flex;align-items:baseline;min-width:0}
.part .breakdown .row .rcn{font-style:normal;font-size:10px;color:var(--mut);
  opacity:.8;margin-left:6px;white-space:nowrap}
.part .breakdown .bsum{border-top:1px dashed var(--bd);margin-top:5px;padding-top:5px;color:var(--fg)}
.part .breakdown .bsum span{font-family:inherit;font-size:10.5px}
.part .breakdown .bnote{margin-top:7px;line-height:1.5}
.part .breakdown .bnote span{font-family:inherit;font-size:10.5px;display:block}
.part .breakdown .mpchips{display:flex;flex-wrap:wrap;gap:4px;margin-top:5px}
.part .breakdown .mpchip{font-family:var(--mono);font-size:10px;padding:1px 6px;border-radius:5px;
  background:var(--track);color:var(--mut);white-space:nowrap}
footer{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;font-size:11px;color:var(--mut);padding:14px 2px 4px;border-top:1px solid var(--bd);margin-top:4px}
/* 告警条：默认收起成一行摘要，点开才展开明细。
   收起状态不占版面（原来 4 条红字直接吃掉首屏 120px），
   但数量与最严重项仍然可见，保证「不挡视线也不丢信息」。 */
.alerts{display:flex;flex-direction:column;gap:7px;margin-bottom:14px}
.alert{display:flex;align-items:center;gap:9px;border-radius:10px;padding:10px 14px;font-size:12.5px;border:1px solid}
.alert.crit{background:rgba(220,38,38,.09);border-color:rgba(220,38,38,.35);color:var(--hot)}
.alert.warn{background:rgba(217,119,6,.09);border-color:rgba(217,119,6,.35);color:var(--warn)}
.alert .ad{margin-left:auto;font-size:11px;opacity:.85;font-weight:400;max-width:52%;text-align:right}
/* 收起态摘要行：可点击，带展开箭头 */
.alertsum{display:flex;align-items:center;gap:9px;border-radius:10px;padding:9px 14px;font-size:12.5px;
  border:1px solid;cursor:pointer;user-select:none;transition:background .15s ease}
.alertsum:hover{filter:brightness(.97)}
.alertsum.crit{background:rgba(220,38,38,.09);border-color:rgba(220,38,38,.35);color:var(--hot)}
.alertsum.warn{background:rgba(217,119,6,.09);border-color:rgba(217,119,6,.35);color:var(--warn)}
.alertsum .arw{margin-left:auto;font-size:10px;opacity:.75;transition:transform .2s ease}
.alertsum.open .arw{transform:rotate(180deg)}
.alerts .detail{display:none;flex-direction:column;gap:7px}
.alerts.open .detail{display:flex}
/* 文件管理 */
.fsbar{display:flex;align-items:center;gap:6px;margin-bottom:12px;overflow-x:auto;padding-bottom:4px}
.chip{background:var(--card2);border:1px solid var(--bd);border-radius:8px;padding:5px 10px;font-size:12px;color:var(--mut);cursor:pointer;font-family:var(--mono);white-space:nowrap;flex:0 0 auto}
.chip.on{color:var(--fg);border-color:var(--c1);background:var(--card)}
.chip.off{opacity:.45;cursor:not-allowed;border-style:dashed}
.chip:hover{border-color:var(--ok);color:var(--fg)}
.chip.on{border-color:var(--ok);color:var(--fg);font-weight:600}
.crumb{display:flex;gap:6px;align-items:center;flex-wrap:wrap;font-size:12px;font-family:var(--mono);margin-bottom:10px;color:var(--mut);min-height:20px}
.crumb a{cursor:pointer;color:var(--c1);text-decoration:none}
.crumb a:hover{text-decoration:underline}
.crumb .sep{color:var(--mut);opacity:.5}
table.tb{width:100%;border-collapse:collapse;font-size:12.5px}
table.tb th{text-align:left;font-weight:600;font-size:11.5px;color:var(--mut);padding:8px 10px;border-bottom:1px solid var(--bd);white-space:nowrap}
table.tb td{padding:8px 10px;border-bottom:1px solid var(--bd);vertical-align:middle}
table.tb tr:hover td{background:var(--card2)}
table.tb td.nm{font-family:var(--mono);word-break:break-all;max-width:420px}
table.tb td.rt{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.tbwrap{max-height:520px;overflow:auto;border-radius:10px}
.lvl{font-size:10.5px;padding:2px 8px;border-radius:20px;font-weight:600;white-space:nowrap;display:inline-block}
.lvl.safe{background:rgba(22,163,74,.12);color:var(--safe)}
.lvl.warn{background:rgba(217,119,6,.12);color:var(--warn)}
.lvl.locked{background:rgba(148,163,184,.16);color:var(--lock)}
.lvl.unknown{background:rgba(100,116,139,.12);color:var(--mut)}
.mini{background:var(--card2);border:1px solid var(--bd);border-radius:7px;padding:3px 9px;font-size:11px;color:var(--mut);cursor:pointer;font-family:inherit;white-space:nowrap}
.mini:hover{border-color:var(--ok);color:var(--fg)}
.bar{height:6px;background:var(--track);border-radius:5px;overflow:hidden;min-width:70px}
.bar>div{height:100%;border-radius:5px}
/* 控制域 */
.cmdgroups{display:flex;flex-direction:column;gap:14px}
.cg{border:1px solid var(--bd);border-radius:10px;padding:12px 14px;background:var(--card2)}
.cg .t{font-size:12px;font-weight:600;color:var(--mut);margin-bottom:10px;display:flex;align-items:center;gap:7px}
.cg .t::before{content:"";width:3px;height:11px;background:var(--c3);border-radius:2px}
.cgbtns{display:flex;flex-wrap:wrap;gap:8px}
.cbtn{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:8px 14px;font-size:12.5px;
color:var(--fg);cursor:pointer;font-family:inherit;transition:all .15s;white-space:nowrap}
.cbtn:hover{border-color:var(--ok);transform:translateY(-1px)}
.cbtn:active{transform:translateY(0)}
.cbtn[disabled]{opacity:.5;cursor:default;transform:none}
.cbtn.danger{border-color:rgba(220,38,38,.35);color:var(--hot)}
.cbtn.danger:hover{border-color:var(--hot)}
.console{background:var(--card2);border:1px solid var(--bd);border-radius:10px;padding:0;overflow:hidden}
.console .chead{display:flex;align-items:center;gap:10px;padding:9px 13px;border-bottom:1px solid var(--bd);font-size:11.5px;color:var(--mut);flex-wrap:wrap}
.console .chead b{color:var(--fg);font-weight:600}
.console pre{margin:0;padding:14px;font-family:var(--mono);font-size:12px;line-height:1.6;
white-space:pre-wrap;word-break:break-all;max-height:460px;overflow:auto;color:var(--fg)}
.console .empty{padding:26px 14px;text-align:center;font-size:12px;color:var(--mut)}
.rc-ok{color:var(--ok);font-weight:600}.rc-bad{color:var(--hot);font-weight:600}
.audit{font-size:11.5px;font-family:var(--mono)}
.audit .row{display:flex;gap:10px;padding:6px 0;border-bottom:1px solid var(--bd);flex-wrap:wrap}
.audit .row:last-child{border:0}
.audit .tm{color:var(--mut);min-width:132px}
.audit .ac{color:var(--c3);min-width:130px}
.audit .rc{font-weight:600}
/* 模态 */
.modal{position:fixed;inset:0;background:rgba(4,8,20,.72);z-index:60;display:none;align-items:center;justify-content:center;padding:20px}
.modal.open{display:flex}
.mbox{background:var(--card);border:1px solid var(--bd);border-radius:14px;width:min(1000px,96vw);max-height:88vh;
display:flex;flex-direction:column;box-shadow:0 24px 80px rgba(0,0,0,.35)}
.mh{display:flex;align-items:center;gap:10px;padding:13px 16px;border-bottom:1px solid var(--bd);font-size:13px;font-weight:600}
.mh .x{margin-left:auto;cursor:pointer;font-size:18px;color:var(--mut);line-height:1;padding:0 4px}
.mh .x:hover{color:var(--hot)}
.mb{padding:0;overflow:auto}
.mb pre{margin:0;padding:16px;font-family:var(--mono);font-size:12px;line-height:1.6;white-space:pre-wrap;word-break:break-all}
.mb img{max-width:100%;display:block;margin:0 auto}
.mf{padding:11px 16px;border-top:1px solid var(--bd);display:flex;gap:9px;align-items:center;font-size:11.5px;color:var(--mut);flex-wrap:wrap}
</style></head><body><div class="wrap">
<header>
  <div class="brand"><div class="logo">ORIN</div><div><h1>NVIDIA DRIVE Orin · 域控综合测控中心</h1><div class="sub" id="hostline">tegra-ubuntu · 实时采集</div></div></div>
  <div class="hstat">
    <div class="badge"><span class="dot"></span><span>在线</span></div>
    <div class="badge" id="age">--</div>
    <div class="badge" id="whoami">--</div>
    <button class="logout" id="logout">退出</button>
    <div class="clock" id="clock">--:--:--</div>
  </div>
</header>
<nav>
  <button class="on" data-t="ov">监控概览</button>
  <button data-t="md">网络与模块</button>
  <button data-t="fs">文件管理</button>
  <button data-t="sh">控制域</button>
</nav>

<div class="tab on" id="ov">
  <div class="alerts" id="alerts"></div>
  <div class="grid4">
    <div class="stat rc"><div class="lab"><i style="background:var(--c3)"></i>统一内存 (RAM/VRAM)</div><div class="ring" id="ramRing"><b id="ramSub">--</b></div><div class="val" id="ramVal">--</div><div class="foot" id="ramFoot">--</div><div class="foot note" id="ramNote">缓存可回收，已用+可用≠总量</div><div class="track"><div id="ramBar" style="background:var(--c3)"></div></div></div>
    <div class="stat rc"><div class="lab"><i style="background:var(--c1)"></i>CPU 总体占用</div><div class="ring" id="cpuRing"><b id="cpuSub">--</b></div><div class="val" id="cpuVal">--</div><div class="foot" id="cpuFoot">--</div><div class="foot note" id="cpuNote">--</div><div class="track"><div id="cpuBar" style="background:var(--c1)"></div></div></div>
    <div class="stat rc"><div class="lab"><i style="background:var(--c2)"></i>Orin GPU 负载</div><div class="ring" id="gpuRing"><b id="gpuSub">--</b></div><div class="val" id="gpuVal">--</div><div class="foot" id="gpuFoot">--</div><div class="foot note" id="gpuNote">--</div><div class="track"><div id="gpuBar" style="background:var(--c2)"></div></div></div>
    <div class="stat rc"><div class="lab"><i style="background:var(--ok)"></i>核心峰值温度</div><div class="ring" id="tmpRing"><b id="tmpSub">--</b></div><div class="val" id="tmpVal">--</div><div class="foot" id="tmpFoot">--</div><div class="foot note" id="tmpNote">--</div><div class="track"><div id="tmpBar"></div></div></div>
    <div class="stat wide"><div class="lab"><i style="background:var(--warn)"></i>系统负载 <span style="opacity:.7;font-weight:400">load average</span></div><div class="val" id="ldVal">--</div><div class="foot" id="ldFoot">--</div><div class="foot note" id="ldNote">--</div><div class="loadgrid"><div class="lg"><div class="lt"><span>1 分钟</span><b id="ld1V">--</b></div><div class="track"><div id="ld1Bar" style="background:var(--c1)"></div></div></div><div class="lg"><div class="lt"><span>5 分钟</span><b id="ld2V">--</b></div><div class="track"><div id="ld2Bar" style="background:var(--c1)"></div></div></div><div class="lg"><div class="lt"><span>15 分钟</span><b id="ld3V">--</b></div><div class="track"><div id="ld3Bar" style="background:var(--c1)"></div></div></div></div></div>
  </div>
  <div class="panel"><h2>实时趋势</h2><div class="desc">最近 60 个采样点 · CPU / GPU / 内存</div>
    <div class="legend"><span><i style="background:var(--c1)"></i>CPU</span><span><i style="background:var(--c2)"></i>GPU</span><span><i style="background:var(--c3)"></i>内存</span></div>
    <div class="chartbox"><canvas id="chart"></canvas></div>
  </div>
  <div class="panel"><h2>12 核 CPU</h2><div class="desc">占用率与运行频率</div><div class="cores" id="cores"></div></div>
  <div class="panel"><h2>温度传感器</h2><div class="desc">绿=正常 / 黄=偏高 / 红=过热</div><div class="temps" id="temps"></div></div>
</div>

<div class="tab" id="fs">
  <div class="panel"><h2>磁盘分区 <span class="act" id="diskSum" style="font-size:11px;color:var(--mut)"></span></h2><div class="desc">全部真实块设备分区（自动发现 · 按使用率排序）· 卡体点击展开占用构成 · 「进入」跳转文件管理</div><div class="dsum" id="dsumBar" style="display:none"></div><div class="parts" id="parts"></div></div>
  <div class="panel"><h2>文件夹占用分析
      <span class="act"><button class="mini" id="btnBig">扫大文件</button><button class="mini" id="btnDiag">生成诊断</button></span></h2>
    <div class="desc">点文件夹逐级下钻 · 目录为递归大小（du -sb）· 分类用于判断能否清理</div>
    <div class="fsbar" id="roots"></div>
    <div class="crumb" id="crumb"></div>
    <div class="tbwrap"><table class="tb"><thead><tr>
      <th style="width:32px"></th><th>名称</th><th style="width:110px">分类</th>
      <th style="width:96px;text-align:right">大小</th><th style="width:110px">占比</th>
      <th style="width:170px;text-align:right">操作</th>
    </tr></thead><tbody id="tbody"></tbody></table></div>
  </div>
  <div class="panel"><h2>大文件 TOP <span class="act" id="bigHint" style="font-size:11px;color:var(--mut)"></span></h2>
    <div class="tbwrap" style="max-height:400px"><table class="tb"><thead><tr>
      <th style="width:110px">分类</th><th>路径</th><th style="width:96px;text-align:right">大小</th><th style="width:120px;text-align:right">操作</th>
    </tr></thead><tbody id="bigbody"><tr><td colspan="4" style="color:var(--mut);padding:20px;text-align:center">点右上「扫大文件」开始扫描（≥20MB）</td></tr></tbody></table></div>
  </div>
</div>

<div class="tab" id="sh">
  <div class="panel"><h2>命令控制台 <span class="act"><span style="font-size:11px;color:var(--mut)">仅白名单命令 · 全部记入审计</span></span></h2>
    <div class="desc">选中即执行，输出流式回填。高危操作标红需二次确认。</div>
    <div class="cmdgroups" id="cmdgroups"></div>
  </div>
  <div class="panel"><h2>执行输出</h2>
    <div class="console">
      <div class="chead" id="chead"><span>等待执行…</span></div>
      <div class="empty" id="cEmpty">从上方选择一个命令</div>
      <pre id="cout" style="display:none"></pre>
    </div>
  </div>
  <div class="panel"><h2>操作审计 <span class="act"><button class="mini" id="btnAudit">刷新</button></span></h2>
    <div class="audit" id="auditbox"><div style="color:var(--mut);font-size:12px">加载中…</div></div>
  </div>
</div>

<div class="tab" id="md">
  <!-- WiFi：当前连接 + 手动扫描 + 已保存网络 -->
  <div class="panel">
    <h2>Wi-Fi 连接
      <span class="act">
        <button class="mini" id="wifiScanBtn">扫描周边</button>
        <button class="mini" id="wifiSavedBtn">已保存网络</button>
        <button class="mini" id="lanScanBtn">扫描局域网</button>
      </span>
    </h2>
    <div class="desc" id="wifiDesc">当前连接状态 · 扫描均为手动触发（不点不扫描），不消耗设备资源</div>
    <div class="kv" id="wifi"></div>
    <div class="dupwarn" id="dupWarn" style="display:none"></div>
    <div id="wifiScanWrap" style="display:none;margin-top:14px">
      <div class="subt">周边网络 <span id="wifiScanHint" class="subh"></span></div>
      <div class="tbwrap" style="max-height:320px"><table class="tb"><thead><tr>
        <th style="width:60px">信号</th><th>SSID</th><th style="width:88px">频段</th>
        <th style="width:74px;text-align:right">RSSI</th><th style="width:110px">加密</th>
        <th style="width:96px;text-align:right">操作</th>
      </tr></thead><tbody id="wifiScanBody"></tbody></table></div>
    </div>
    <div id="wifiSavedWrap" style="display:none;margin-top:14px">
      <div class="subt">已保存网络</div>
      <div class="tbwrap" style="max-height:260px"><table class="tb"><thead><tr>
        <th style="width:44px">ID</th><th>SSID</th><th style="width:120px">状态</th>
      </tr></thead><tbody id="wifiSavedBody"></tbody></table></div>
    </div>
    <div id="lanWrap" style="display:none;margin-top:14px">
      <div class="subt">局域网设备 <span class="subh" id="lanHint"></span></div>
      <div class="tbwrap" style="max-height:300px"><table class="tb"><thead><tr>
        <th style="width:130px">IP</th><th style="width:150px">MAC</th><th>主机名</th>
        <th style="width:96px;text-align:right">操作</th>
      </tr></thead><tbody id="lanBody"></tbody></table></div>
    </div>
  </div>

  <!-- GNSS 与 IMU：左右并排，各自内部竖向堆叠 -->
  <div class="duo">
  <div class="panel">
    <h2>GNSS / GPS 定位 <span class="act" id="gnssMeta" style="font-size:11px;color:var(--mut)"></span></h2>
    <div class="desc" id="gnssDesc">定位数据</div>
    <div class="gcard gvert" id="gnss"></div>
  </div>

  <div class="panel">
    <h2>IMU 惯导 <span class="act" id="imuMeta" style="font-size:11px;color:var(--mut)"></span></h2>
    <div class="desc" id="imuDesc">三轴数据</div>
    <div class="gcard gvert" id="imu"></div>
  </div>
  </div>

  <!-- RTK 与高精定位融合：第二行左右并排 -->
  <div class="duo">
  <!-- RTK 差分定位：数据全部来自 GNSS 接收机（ucDiffAge/usStationID/ui*ACC/DOP） -->
  <div class="panel">
    <h2>RTK 差分定位 <span class="act" id="rtkMeta" style="font-size:11px;color:var(--mut)"></span></h2>
    <div class="desc" id="rtkDesc">差分改正数链路 · 定位精度</div>
    <div class="gcard gvert" id="rtk"></div>
  </div>

  <!-- 高精定位融合：只读状态，不启动（该节点缺输入且无差分源） -->
  <div class="panel">
    <h2>高精定位融合 <span class="act" id="locMeta" style="font-size:11px;color:var(--mut)"></span></h2>
    <div class="desc" id="locDesc">localization 模块 · 只读状态，面板不启动它</div>
    <div class="gcard gvert" id="loc"></div>
  </div>
  </div>
</div>

<footer><span>数据源：tegrastats · GNSS/IMU 客户端 · df · wpa_cli · procfs</span><span>单文件运行 · 白名单控制 · 只读文件管理</span></footer>
</div>

<div class="modal" id="modal"><div class="mbox">
  <div class="mh"><span id="mtitle">预览</span><span class="x" id="mx">×</span></div>
  <div class="mb" id="mbody"></div>
  <div class="mf" id="mfoot"></div>
</div></div>

<script>
var H=60, hist={cpu:[],gpu:[],mem:[]}, curPath='/userdata', bigCache=null, PART_OPEN={};
/* 告警明细展开状态：默认收起（false）。用 localStorage 记住，避免每次刷新都重开 */
var ALERT_OPEN=(function(){try{return localStorage.getItem('orin_alert_open')==='1'}catch(e){return false}})();
// 子目录中文说明（只用于「展开占用构成」里给英文目录名加注解）
var DIR_CN={
  usr:'系统程序',lib:'系统库',lib64:'系统库',bin:'系统命令',sbin:'系统命令',etc:'系统配置',
  opt:'第三方组件',dimw:'原厂组件',boot:'启动引导',root:'超级用户',home:'用户目录',
  var:'系统变量',run:'运行时',tmp:'临时文件',dev:'设备',proc:'进程',sys:'内核',
  mapdata:'高精地图',otadata:'OTA 升级',otabase:'OTA 基础',oslog:'系统日志',osdata:'系统配置',
  applog:'应用日志',appdata:'应用配置',bakdata:'出厂备份',app:'应用程序',userdata:'用户数据',
  rw_overlay:'可写层','lost+found':'恢复文件',dtc:'设备树',media:'外接设备',mnt:'挂载点',
  records:'录制数据',sunnypilot:'openpilot',log:'日志',apt:'APT 缓存',cache:'缓存',
  algorithm:'算法程序',rtk:'RTK 数据',zkhy:'中科慧眼',carrot:'Carrot',barf:'BARF'
};
function $(id){return document.getElementById(id)}
function setTxt(id,v){var e=$(id);if(e)e.textContent=v}
function setW(id,p){var e=$(id);if(e)e.style.width=Math.max(0,Math.min(100,p))+'%'}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]})}
function tc(t){return t>=80?'var(--hot)':t>=65?'var(--warn)':'var(--ok)'}
/* ===== 环形仪表写入器 =====
   --p 存【无单位数字】(0-100)，不是 "37%"。
   原因：rotate(calc(var(--p) * 3.6deg)) 里若 --p 存成 "37%"，则 37% * 3.6deg 是
   percentage×angle，CSS Values 4 不允许，浏览器会丢弃整条 transform，圆点落到圆心。
   因此 conic-gradient 内写 calc(var(--p) * 1%)，rotate 内写 calc(var(--p) * 3.6deg)。
   本函数是 --p / --ring 的唯一写入者：不写 width、不写 background、不查断点、不查 @supports。 */
function setRing(id,pct,color){
  var el=$(id);if(!el)return;
  var n=Number(pct);if(isNaN(n)||n<0)n=0;if(n>100)n=100;n=Math.round(n);
  el.style.setProperty('--p',String(n));
  el.style.setProperty('--ring',color||'var(--c1)');
  el.classList.toggle('zero',n<=0);
}
/* ===== 温度保护线（产品策略值，与视觉过热阈值 80°C 是两套语义）=====
   THERMAL_LINE 全文件只在此处出现一次；guardTxt 内用 THERMAL_LINE 与 THERMAL_LINE-5 表达两档。 */
var THERMAL_LINE=70;
function guardTxt(mx,guard){
  var th=(guard&&typeof guard.threshold==='number')?guard.threshold:THERMAL_LINE;
  if(guard&&guard.enforced)return {txt:'保护线 '+th+'°C · 内核已配置',cls:'ok'};
  var head='保护线 '+th+'°C · 仅提示，非内核关机阈值';
  if(mx>=th)return {txt:'已超出，请人工干预 · '+head,cls:'hot'};
  if(mx>=th-5)return {txt:'已接近，建议降载 · '+head,cls:'warn'};
  return {txt:head,cls:'ok'};
}
/* 温度传感器名 → 面板显示名。
   真机实测 key 集合（2026-12-15，两次独立采样一致）：
     CV0 / CV1 / CV2 / CPU / GPU / SOC0 / SOC1 / SOC2 / tj / local / remote
   tj 是 SoC 结温（thermal junction），原样显示用户看不懂，必须给中文名。
   兼容性：sensorBase() 会剥掉 -therm / -thermal-local / -thermal-remote 后缀，
   以便在 key 带后缀的板型（如 CV0-therm）上同样命中，但本机 key 是裸名，
   带后缀的 EXT0/EXT1 条目目前不会被命中，仅作跨板型兼容保留。
   未收录的 key 走 shortName() 兜底，绝不显示裸英文缩写。 */
var SENSOR_CN={
  'tj':'SoC 结温',
  'local':'板载 A','remote':'板载 B',
  /* 外接板有 local / remote 两端，必须可区分，否则温度面板出现两个同名项 */
  'EXT0-thermal-local':'外接0近','EXT0-thermal-remote':'外接0远',
  'EXT1-thermal-local':'外接1近','EXT1-thermal-remote':'外接1远',
  'EXT0':'外接0','EXT1':'外接1',
  'CV0':'摄像头0','CV1':'摄像头1','CV2':'摄像头2',
  'CPU':'CPU','GPU':'GPU',
  'SOC0':'SoC0','SOC1':'SoC1','SOC2':'SoC2'
};
/* key 归一化：去掉 -thermal-local / -thermal-remote / -therm 后缀，得到可查表的基础名 */
function sensorBase(s){
  return String(s).replace(/-thermal-(local|remote)$/,'').replace(/-therm$/,'');
}
/* 传感器名截断：优先查中文表（先查全名再查归一化名）；未收录的 >6 字符取前 4 位 + …，
   并去掉尾部的 - 与 _ */
function shortName(s){
  if(!s)return '--';
  if(SENSOR_CN[s])return SENSOR_CN[s];
  var b=sensorBase(s);
  if(SENSOR_CN[b])return SENSOR_CN[b];
  if(s.length<=6)return s;
  return s.slice(0,4).replace(/[-_]+$/,'')+'…';
}
/* CPU / GPU 静态规格文案（模块常量，不读 /proc/cpuinfo；ARM 上 model name 常为空） */
function cpuModelTxt(m){
  var n=(m&&m.cpu&&m.cpu.cores)?m.cpu.cores.length:0;
  return n?n+' 核 Cortex-A78AE':'Cortex-A78AE';
}
function gpuSpecTxt(){return 'GA10B · Compute 8.7'}
/* 12 核平均频率（cores[i][1] 单位 MHz），返回 "2.01 GHz" */
function freqTxt(m){
  var cs=(m&&m.cpu&&m.cpu.cores)?m.cpu.cores:[];
  if(!cs.length)return '--';
  var s=0,n=0;
  for(var i=0;i<cs.length;i++){var f=Number(cs[i][1]);if(!isNaN(f)&&f>0){s+=f;n++}}
  if(!n)return '--';
  return (s/n/1000).toFixed(2)+' GHz';
}
/* 温度面板按 key 前缀取值：含 CPU / GPU 的第一个命中值，未命中返回 null */
function pickTemp(temps,needle){
  for(var k in temps){
    if(k.toUpperCase().indexOf(needle)>=0){var v=temps[k];return (v==null)?null:v}
  }
  return null;
}
function tTxt(v){return (v==null||isNaN(v))?'--':v.toFixed(1)+'°C'}
function fsBytes(b){b=b||0;if(b>=1073741824)return (b/1073741824).toFixed(2)+' GB';if(b>=1048576)return (b/1048576).toFixed(1)+' MB';if(b>=1024)return (b/1024).toFixed(0)+' KB';return b+' B'}
function kvHtml(items){var s='';items.forEach(function(it){s+='<div class="kvi"><div class="k">'+it[0]+'</div><div class="v">'+(it[2]?'<small>'+it[2]+'</small>':'')+esc(it[1])+'</div></div>'});return s}
function clock(){setTxt('clock',new Date().toTimeString().slice(0,8))}
function lvlCls(l){return l==='safe'?'safe':l==='warn'?'warn':l==='locked'?'locked':'unknown'}
function lvlTxt(it){return it.label||({safe:'可清理',warn:'需确认',locked:'勿动',unknown:'未分类'})[it.level]||'未分类'}
function miniItem(k,v,unit){return '<div class="gm"><div class="mk">'+esc(k)+'</div><div class="mv">'+
  ((v===undefined||v===null||v==='')?'--':esc(v))+(unit?'<small>'+esc(unit)+'</small>':'')+'</div></div>'}

/* ===== 分区卡：点击跳转 / 展开构成 ===== */
function setExpandTxt(el,open){
  var t=el.querySelector('.expand .tx');
  if(t)t.textContent=open?'收起占用构成':'展开占用构成';
}
function bindParts(){
  Array.prototype.forEach.call(document.querySelectorAll('#parts .part'),function(el){
    var mount=el.getAttribute('data-mount'),ok=el.getAttribute('data-ok')==='1';
    el.onclick=function(ev){
      if(!ok)return;
      // 已展开 -> 收起
      if(PART_OPEN[mount]){
        delete PART_OPEN[mount];
        el.classList.remove('open');
        setExpandTxt(el,false);
        var b0=el.querySelector('.breakdown');
        if(b0)b0.style.display='none';
        return;
      }
      var bd=el.querySelector('.breakdown');
      if(bd){bd.innerHTML='<div style="opacity:.6">读取中…</div>';bd.style.display='block'}
      el.classList.add('open');
      setExpandTxt(el,true);
      // 立刻写入展开态：render() 每 3s 重建 DOM，若此刻数据未回会把卡片弹回默认收起
      PART_OPEN[mount]='<div style="opacity:.6">读取中…</div>';
      loadBreak(mount,function(d){
        var items=(d&&d.items)||[], omp=(d&&d.other_mp)||[];
        var shown=(d&&d.shown_sum)||0, used=(d&&d.fs_used)||0;
        var h='';
        if(!items.length){h='<div style="opacity:.6">无可读取的子目录</div>'}
        else{items.forEach(function(r){
          var cn=DIR_CN[r.name]||'';
          h+='<div class="row"><span>'+esc(r.name)+
             (cn?'<em class="rcn">'+esc(cn)+'</em>':'')+
             '</span><b>'+fsBytes(r.bytes)+'</b></div>'})}
        // 统计口径说明：让"5.2G 到底被谁占了"一眼可核对
        if(items.length&&used){
          var rest=Math.max(0,used-shown);
          h+='<div class="row bsum"><span>上面合计 / 本分区已用</span><b>'+
             fsBytes(shown)+' / '+fsBytes(used)+'</b></div>';
          if(rest>0){
            if(mount==='/'){
              h+='<div class="row bnote"><span>其余 '+fsBytes(rest)+
                 ' 为未列出的小目录/文件、ext4 日志与元数据，以及 /usr/share、/usr/lib/aarch64-linux-gnu、/etc、/var、/home 因 overlay 挂载而被遮蔽的只读底层文件。这部分 <b>属于系统本体，不能删</b>。</span></div>';
            }else{
              h+='<div class="row bnote"><span>其余 '+fsBytes(rest)+
                 ' 为未列出的其余小目录/文件，以及文件系统自身日志与元数据开销。</span></div>';
            }
          }
        }
        // 独立分区单独列出，明确"不占本分区空间"
        if(omp.length){
          h+='<div class="row bnote"><span>另有独立分区挂在此目录下，各自占用自己的器件，<b>不计入本分区</b>：</span></div>';
          h+='<div class="mpchips">'+omp.map(function(n){
              return '<span class="mpchip">/'+esc(n)+'</span>'}).join('')+'</div>';
        }
        // 若用户在等待期间已手动收起，不要强行再打开
        if(!PART_OPEN[mount])return;
        PART_OPEN[mount]=h;
        // 重要：render 可能已重建 DOM，必须重新查询当前节点写入
        Array.prototype.forEach.call(document.querySelectorAll('#parts .part'),function(p2){
          if(p2.getAttribute('data-mount')!==mount)return;
          var b2=p2.querySelector('.breakdown');
          if(b2){b2.innerHTML=h;b2.style.display='block'}
          p2.classList.add('open');
          setExpandTxt(p2,true);
        });
      });
    };
    if(ok){
      var go=el.querySelector('.go');
      if(go)go.onclick=function(ev){ev.stopPropagation();gotoMount(mount)};
    }
  });
}
function gotoMount(mount){
  curPath=mount;
  document.querySelectorAll('nav button').forEach(function(x){x.classList.remove('on')});
  document.querySelectorAll('.tab').forEach(function(x){x.classList.remove('on')});
  var nb=document.querySelector('nav button[data-t="fs"]');if(nb)nb.classList.add('on');
  $('fs').classList.add('on');
  browse(mount);
  // 关键：目录列表在分区卡下方，滚到顶部会让用户以为"没跳转"。滚到列表处。
  var c=$('crumb');
  if(c){
    var top=c.getBoundingClientRect().top+window.scrollY-70;
    window.scrollTo({top:top>0?top:0,behavior:'smooth'});
  }
}
function loadBreak(mount,cb){
  fetch('/api/mount?mount='+encodeURIComponent(mount)).then(function(r){return r.json()})
    .then(function(d){cb(d||{})}).catch(function(){cb({})});
}

/* ===== WiFi ===== */
var WIFI_STATE={scan:null,saved:null,guard:null};
function sigBars(rssi){
  // -50 满分，-90 最低，四格
  var lv=rssi>= -55?4:rssi>= -67?3:rssi>= -78?2:1;
  var cls=lv>=3?'':(lv===2?'w':'h');
  var h='<span class="sigbars">';
  for(var i=1;i<=4;i++){h+='<i class="'+((i<=lv)?('on '+cls):'')+'" style="height:'+(3+i*2.6)+'px"></i>'}
  return h+'</span>';
}
function renderWifiBasic(w){
  if(!w){w=WIFI_STATE.basic}
  if(!w)return;
  WIFI_STATE.basic=w;
  var g=WIFI_STATE.guard||{};
  var stateTxt=(w.state==='COMPLETED')?'已连接':(w.state==='-'?'未知':esc(w.state));
  var rssiTxt=(w.rssi&&w.rssi!=='-')?w.rssi+' dBm':'--';
  $('wifi').innerHTML=
    '<div class="ghero">'+
      '<div class="gh"><div class="gk">当前 SSID</div><div class="gv" style="font-size:19px">'+esc(w.ssid||'-')+'</div><div class="gs">'+(w.freq&&w.freq!=='-'?w.freq+' MHz':'--')+' · ID '+(w.id||'-')+'</div></div>'+
      '<div class="gh"><div class="gk">信号强度</div><div class="gv">'+rssiTxt+'</div><div class="gs">'+(w.rssi&&w.rssi!=='-'?sigBars(parseInt(w.rssi,10)):'--')+'</div></div>'+
      '<div class="gh"><div class="gk">IP / 状态</div><div class="gv" style="font-size:19px">'+esc(w.ip||'-')+'</div><div class="gs">'+stateTxt+'</div></div>'+
    '</div>';
  // 守护冲突提示
  var dw=$('dupWarn');
  if(g.guard_active&&g.ap6666_visible){
    dw.className='dupwarn warn';dw.style.display='block';
    dw.innerHTML='⚠ <b>6666 守护正在运行，且扫描到 6666 信号。</b>此时手动连接其他网络，约 16 秒后会被守护切回 6666。<br>'+
      '如需稳定使用其他网络，请先在控制域执行「暂停 6666 守护」。';
  }else if(g.guard_active){
    dw.className='dupwarn info';dw.style.display='block';
    dw.innerHTML='ℹ 6666 守护运行中，但<b>当前扫不到 6666 信号</b>，不会抢网。连接其他网络不受影响。';
  }else{
    dw.style.display='none';
  }
}
function scanWifi(){
  var btn=$('wifiScanBtn');btn.disabled=true;btn.textContent='扫描中…';
  $('dupWarn').className='dupwarn info';$('dupWarn').style.display='block';
  $('dupWarn').innerHTML='ℹ 正在扫描，约需 4 秒。扫描期间可能短暂影响当前链路。';
  fetch('/api/wifi/scan').then(function(r){return r.json()}).then(function(d){
    btn.disabled=false;btn.textContent='扫描周边';
    WIFI_STATE.scan=d.items||[];WIFI_STATE.guard=d.guard||null;
    $('wifiScanWrap').style.display='block';
    var items=WIFI_STATE.scan;
    $('wifiScanHint').textContent='共 '+items.length+' 个（按信号排序 · 同 SSID 已合并）';
    var curSsid=(WIFI_STATE.basic&&WIFI_STATE.basic.ssid)||'';
    var h='';
    items.forEach(function(it){
      var isCur=(it.ssid===curSsid);
      h+='<tr><td>'+sigBars(it.rssi)+'</td>'+
        '<td class="nm">'+esc(it.ssid)+(it.secure?'':' <span class="lvl warn" style="font-size:10px">开放</span>')+
        (isCur?' <span class="lvl safe" style="font-size:10px">当前</span>':'')+'</td>'+
        '<td>'+esc(it.band)+'</td>'+
        '<td class="rt">'+it.rssi+'</td>'+
        '<td>'+esc(it.secure?'加密':'无密码')+'</td>'+
        '<td class="rt">'+(isCur?'<span style="font-size:11px;color:var(--mut)">已连接</span>'
          :'<button class="mini bwc" data-ssid="'+esc(it.ssid)+'" data-sec="'+(it.secure?1:0)+'">连接</button>')+'</td></tr>';
    });
    $('wifiScanBody').innerHTML=h||'<tr><td colspan="6" style="padding:18px;text-align:center;color:var(--mut)">未扫描到网络</td></tr>';
    Array.prototype.forEach.call(document.querySelectorAll('#wifiScanBody .bwc'),function(el){
      el.onclick=function(){doConnect(this.getAttribute('data-ssid'),this.getAttribute('data-sec')==='1')}});
    // 扫描结束后刷新守护提示（6666 可见性可能变了）
    if(WIFI_STATE.guard)renderWifiBasic(WIFI_STATE.basic);
  }).catch(function(e){
    btn.disabled=false;btn.textContent='扫描周边';
    $('dupWarn').className='dupwarn crit';
    $('dupWarn').innerHTML='扫描失败：'+esc(e);
  });
}
function loadSaved(){
  var btn=$('wifiSavedBtn');btn.disabled=true;
  fetch('/api/wifi').then(function(r){return r.json()}).then(function(d){
    btn.disabled=false;
    WIFI_STATE.saved=d.saved||[];WIFI_STATE.guard=d.guard||null;
    $('wifiSavedWrap').style.display='block';
    var h='';
    WIFI_STATE.saved.forEach(function(s){
      var fl=s.flags||'';
      var stTxt=fl.indexOf('CURRENT')>=0?'<span class="lvl safe">当前使用</span>'
              :fl.indexOf('DISABLED')>=0?'<span class="lvl locked">已禁用</span>'
              :'<span class="lvl unknown">已保存</span>';
      h+='<tr><td>'+esc(s.id)+'</td><td class="nm">'+esc(s.ssid)+'</td><td>'+stTxt+'</td></tr>';
    });
    $('wifiSavedBody').innerHTML=h||'<tr><td colspan="3" style="padding:18px;text-align:center;color:var(--mut)">无已保存网络</td></tr>';
    renderWifiBasic(d);
  }).catch(function(){btn.disabled=false});
}
function doConnect(ssid,secure){
  var g=WIFI_STATE.guard||{};
  var msg='即将连接到「'+ssid+'」。';
  if(g.guard_active&&g.ap6666_visible){
    msg+='\n\n⚠ 警告：6666 守护运行中且能扫到 6666，连接后约 16 秒会被切回。';
  }
  msg+='\n\n⚠ 重要：本设备的 frp 隧道走 WiFi，切换 WiFi 会切断面板与 SSH 连接。'+
       '\n如果新网络不通，你将无法远程恢复，只能到现场处理。';
  if(!confirm(msg))return;
  var pwd='';
  if(secure){
    pwd=prompt('请输入「'+ssid+'」的密码（已保存过可留空直接回车）','')||'';
  }
  fetch('/api/wifi/connect',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({ssid:ssid,pwd:pwd})}).then(function(r){return r.json()}).then(function(d){
    if(d.ok){
      alert('连接指令已下发。若 10 秒后面板断开，说明链路已切走，请重新连接。\n\n当前状态：'+
            (d.status?d.status.ssid+' / '+(d.status.ip||'无IP'):'未知'));
    }else{
      alert('连接失败：'+(d.error||'未知'));
    }
    loadSaved();
  }).catch(function(e){alert('请求失败：'+e)});
}
$('wifiScanBtn').onclick=scanWifi;
$('wifiSavedBtn').onclick=loadSaved;
$('lanScanBtn').onclick=scanLan;

function scanLan(){
  var btn=$('lanScanBtn');btn.disabled=true;btn.textContent='扫描中…';
  $('lanWrap').style.display='block';
  $('lanHint').textContent='正在发现设备（ARP + ping 唤醒，约 20 秒）…';
  $('lanBody').innerHTML='<tr><td colspan="4" style="padding:16px;text-align:center;color:var(--mut)">扫描中…</td></tr>';
  fetch('/api/lan').then(function(r){return r.json()}).then(function(d){
    btn.disabled=false;btn.textContent='扫描局域网';
    if(!d.ok){$('lanHint').textContent='失败：'+(d.error||'未知');return}
    var devs=d.devices||[];
    $('lanHint').textContent=devs.length+' 台 · 本机 '+esc(d.local_ip)+'/'+d.prefix+
      (d.cached?' · 缓存结果':'');
    var h='';
    devs.forEach(function(v){
      h+='<tr><td class="nm" style="white-space:nowrap">'+esc(v.ip)+
        (v.self?' <span class="lvl safe" style="font-size:10px;margin-left:4px">本机</span>':'')+'</td>'+
        '<td style="font-family:ui-monospace,monospace;font-size:11px">'+esc(v.mac)+'</td>'+
        '<td>'+esc(v.name||'—')+'</td>'+
        '<td class="rt"><button class="mini bping" data-ip="'+esc(v.ip)+'">Ping</button></td></tr>';
    });
    $('lanBody').innerHTML=h||'<tr><td colspan="4" style="padding:16px;text-align:center;color:var(--mut)">未发现其他设备</td></tr>';
    Array.prototype.forEach.call(document.querySelectorAll('#lanBody .bping'),function(el){
      el.onclick=function(){pingHost(this.getAttribute('data-ip'),this)}});
  }).catch(function(e){
    btn.disabled=false;btn.textContent='扫描局域网';
    $('lanHint').textContent='请求失败：'+e;
  });
}
function pingHost(ip,btn){
  btn.disabled=true;var old=btn.textContent;btn.textContent='…';
  fetch('/api/lan/ping',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({ip:ip})}).then(function(r){return r.json()}).then(function(d){
    btn.disabled=false;
    if(!d.ok){btn.textContent='失效';btn.style.color='var(--hot)';
      setTimeout(function(){btn.textContent=old;btn.style.color=''},3000);return}
    var ok=d.alive;
    btn.textContent=ok?(d.ms+'ms'):'不通';
    btn.style.color=ok?'var(--ok)':'var(--hot)';
    setTimeout(function(){btn.textContent='Ping';btn.style.color=''},4500);
  }).catch(function(){btn.disabled=false;btn.textContent='Ping'});
}

function render(m){
  setTxt('age','数据 '+m.age+'s 前');
  // 温度派生值先算出来：GPU 卡脚注与温度卡共用同一次遍历结果
  var mx=-999,src='';
  for(var k in m.temps){var tv=m.temps[k];if(tv>mx){mx=tv;src=k}}
  var cpuT=pickTemp(m.temps,'CPU'),gpuT=pickTemp(m.temps,'GPU');

  // ---- 内存卡：唯一百分比来源 = m.ram.pct（与趋势图同源，禁止二次推导）----
  var rp=m.ram.pct;
  var rCol=rp>=80?'var(--hot)':'var(--c3)';
  setTxt('ramVal',(m.ram.used/1024).toFixed(1)+' / '+(m.ram.total/1024).toFixed(1)+' GB');
  setTxt('ramFoot','可用 '+(m.ram.avail==null?'--':m.ram.avail.toFixed(1)+' GB')+' · 缓存 '+(m.ram.cached==null?'--':m.ram.cached.toFixed(1)+' GB'));
  setTxt('ramSub','RAM');
  setW('ramBar',rp);setRing('ramRing',rp,rCol);

  // ---- CPU 卡：唯一百分比来源 = m.cpu.avg ----
  var cp=m.cpu.avg;
  setTxt('cpuVal',cp+'%');setTxt('cpuSub','CPU');
  setTxt('cpuFoot',cpuModelTxt(m));
  setTxt('cpuNote',freqTxt(m)+' · 峰值 '+m.cpu.max+'%');
  setW('cpuBar',cp);setRing('cpuRing',cp,cp>=80?'var(--hot)':'var(--c1)');

  // ---- GPU 卡：唯一百分比来源 = m.gpu ----
  var gp=m.gpu;
  setTxt('gpuVal',gp+'%');setTxt('gpuSub','GPU');
  setTxt('gpuFoot',gpuSpecTxt());
  setTxt('gpuNote','GPU '+tTxt(gpuT));
  setW('gpuBar',gp);setRing('gpuRing',gp,gp>=80?'var(--hot)':'var(--c2)');

  // ---- 温度卡 ----
  if(mx>-999){
    setTxt('tmpVal',mx.toFixed(1)+'°C');
    // 环内只放量程：内圈直径约 54px，放传感器中文名会被截成「SoC 结…」，反而更难读。
    // 不放 °C —— 右侧大数字已经带单位，重复两次显得啰嗦。峰值来自哪个传感器由 tmpFoot 说明。
    setTxt('tmpSub','0-100');
    setTxt('tmpFoot','峰值 '+shortName(src)+' · CPU '+tTxt(cpuT)+' · GPU '+tTxt(gpuT));
    var g=guardTxt(mx,m.thermal_guard);
    setTxt('tmpNote',g.txt);
    var tn=$('tmpNote');if(tn)tn.style.color='var(--'+(g.cls==='hot'?'hot':g.cls==='warn'?'warn':'ok')+')';
    setW('tmpBar',mx);
    // 判空保护：裸取元素一旦缺失就抛 TypeError，会让其后 12 核/温度/磁盘/GNSS/IMU 全部静默停更
    var tb=$('tmpBar');if(tb)tb.style.background=tc(mx);
    // 环百分比 = mx（量程固定 0-100°C），与横条同源
    setRing('tmpRing',mx,tc(mx));
  }else{
    setTxt('tmpSub','--');
    setTxt('tmpNote',guardTxt(-999,m.thermal_guard).txt);
  }

  // ---- 负载卡 ----
  // 重要：Orin 上 load average 与 CPU 占用严重脱节。
  // 实测：load 13.9~15.0，而 CPU 总体仅 16~17%，R 状态进程只有 2~3 个、D 状态 0 个。
  // 原因：Linux load 把「可运行 + 不可中断睡眠」线程都计入，域控上大量内核线程
  // （ksoftirqd、中断下半部）被统计进来，导致 load 恒高但不代表真实压力。
  // 因此这里不再用 load/核数 当进度条（会恒等于 100% 并全红，纯属吓人）：
  //   条宽 = load / (核数 × 2)，即「平均每核排队 2 个线程」才算满，
  //   颜色只在 load 超过核数（真正积压）时才转黄/红。
  var lv=m.load||[],nCore=(m.cpu&&m.cpu.cores&&m.cpu.cores.length)?m.cpu.cores.length:12;
  var lvNum=lv.map(function(x){return parseFloat(x)});
  setTxt('ldVal',lv.map(function(x){return isNaN(parseFloat(x))?x:parseFloat(x).toFixed(2)}).join(' / '));
  var ld1=lvNum[0],ldOk=!isNaN(ld1);
  if(ldOk){
    // 每核负载：<1 表示没有积压，>=1 才开始排队
    var per=ld1/nCore;
    setTxt('ldFoot','每核 '+per.toFixed(2)+' · '+nCore+' 核');
    var lvTxt,lvCol;
    // 用 toFixed(2) 后的值比较，避免 0.2499 与 0.25 的浮点边界抖动
    var perR=Math.round(per*100)/100;
    if(perR>=1.5){lvTxt='明显积压，多数核心在排队';lvCol='var(--hot)'}
    else if(perR>=1){lvTxt='轻度排队，仍在可承受范围';lvCol='var(--warn)'}
    else{lvTxt='无积压 · 内核线程计入 load，数值偏高属正常';lvCol='var(--ok)'}
    setTxt('ldNote',lvTxt);
    var ln=$('ldNote');if(ln)ln.style.color=lvCol;
  }
  for(var li=0;li<3;li++){
    var raw=lvNum[li];
    var txt=isNaN(raw)?(lv[li]==null?'--':String(lv[li])):raw.toFixed(2);
    setTxt('ld'+(li+1)+'V',txt);
    if(!isNaN(raw)){
      // 量程 = 核数 × 2：per=2 时条满，per=1 时半满
      var lp=raw*100/(nCore*2);if(lp<0)lp=0;if(lp>100)lp=100;
      setW('ld'+(li+1)+'Bar',lp);
      var per3=Math.round(raw/nCore*100)/100;
      var lb=$('ld'+(li+1)+'Bar');
      // 条色：按每核负载分级，不再按条宽分级（条宽满 ≠ 有问题）
      if(lb)lb.style.background=per3>=1.5?'var(--hot)':per3>=1?'var(--warn)':'var(--c1)';
    }
  }

  // ---- 告警：默认收起成一行摘要，点开看明细；展开状态记在 localStorage ----
  var al=(m.alerts||[]);
  var alBox=$('alerts');
  if(alBox){
    if(!al.length){
      alBox.innerHTML='';
      alBox.classList.remove('open');
    }else{
      var critN=al.filter(function(a){return a.lvl==='crit'}).length;
      var warnN=al.length-critN;
      var top=al[0];
      var tp=(top.pct===undefined||top.pct===null)?'':top.pct+'%';
      var ah='<div class="alertsum '+(critN?'crit':'warn')+' '+(ALERT_OPEN?'open':'')+'" id="alertSum">'+
        '<span>⚠ '+al.length+' 个分区空间紧张'+(critN&&warnN?' · 严重 '+critN+' · 注意 '+warnN:'')+'</span>'+
        '<span class="ad">最紧：'+esc(top.mount)+(tp?' '+tp:'')+'</span>'+
        '<span class="arw">▼</span></div>';
      ah+='<div class="detail">';
      al.forEach(function(a){
        ah+='<div class="alert '+a.lvl+'"><span>⚠ '+esc(a.msg)+'</span>'+
            (a.advice?'<span class="ad">'+esc(a.advice)+'</span>':'')+'</div>';
      });
      ah+='</div>';
      alBox.innerHTML=ah;
      alBox.classList.toggle('open',ALERT_OPEN);
      // 注意：变量名不能用 sm —— render() 后半段磁盘汇总条用了 var sm=m.disk_sum，
      // var 提升会让闭包里的 sm 被那个普通对象覆盖（没有 classList），点击即 TypeError。
      var alSum=document.getElementById('alertSum');
      if(alSum){
        // 闭包捕获容器与摘要元素，避免在点击回调里重新查询导致取到 undefined
        alSum.onclick=function(){
          ALERT_OPEN=!ALERT_OPEN;
          try{localStorage.setItem('orin_alert_open',ALERT_OPEN?'1':'0')}catch(e){}
          if(alBox)alBox.classList.toggle('open',ALERT_OPEN);
          if(alSum)alSum.classList.toggle('open',ALERT_OPEN);
        };
      }
    }
  }

  var ch='';m.cpu.cores.forEach(function(c,i){var p=c[0];ch+='<div class="core"><div class="top"><span><span class="nm">CPU'+i+'</span><span class="fr">'+c[1]+' MHz</span></span><span class="pc">'+p+'%</span></div><div class="track"><div style="width:'+p+'%;background:'+(p>=80?'var(--hot)':'var(--c1)')+'"></div></div></div>'});$('cores').innerHTML=ch;
  var th='';Object.keys(m.temps).forEach(function(k){var t=m.temps[k];th+='<div class="tp" title="'+esc(k)+'"><span class="n">'+esc(shortName(k))+'</span><span class="t"><i style="background:'+tc(t)+'"></i>'+t.toFixed(1)+'°</span></div>'});$('temps').innerHTML=th;

  var ds=m.disk.slice().sort(function(a,b){return b.pct-a.pct});var ph='';
  // 整机容量汇总条
  var sm=m.disk_sum||null;
  if(sm&&sm.total){
    var scol=sm.pct>=90?'var(--hot)':sm.pct>=75?'var(--warn)':'var(--ok)';
    $('dsumBar').style.display='flex';
    $('dsumBar').innerHTML=
      '<span class="dl">整机 '+sm.count+' 个分区</span>'+
      '<span class="db"><i style="width:'+sm.pct+'%;background:'+scol+'"></i></span>'+
      '<span class="dn">总 '+sm.total+' '+sm.unit+' · 已用 '+sm.used+' '+sm.unit+' ('+sm.pct+'%) · 剩余 '+sm.free+' '+sm.unit+'</span>';
    $('diskSum').textContent=sm.total+' '+sm.unit+' / '+sm.count+' 区';
  }else{
    $('dsumBar').style.display='none';$('diskSum').textContent='';
  }
  ds.forEach(function(d){var col=d.pct>=90?'var(--hot)':d.pct>=75?'var(--warn)':'var(--ok)';var u=d.unit||'GB';
    var clickable=d.browsable;
    var op=PART_OPEN[d.mount];
    // 显示名：有中文名就显示中文名 + 路径标签；根分区单独处理避免只有一个 "/"
    var nm=d.name||'', mp=d.mount, pu=d.purpose||'';
    var title , sub;
    if(nm&&nm!==mp){title=nm;sub=(mp==='/'?'':mp);}
    else if(mp==='/'){title='系统根分区';sub='';}
    else{title=mp;sub='';}
    var tip=title+(sub?' ('+sub+')':'')+(pu?' · '+pu:'');
    // 预留块：ext4 给 root 留的 5%，df 的 Avail 不含它。列出来才能"总=已用+剩余+预留"对平
    var rv=(d.reserved!==undefined&&d.reserved>0)
      ? '<span title="ext4 为 root 预留的空间，普通进程不可用">预留 '+d.reserved+' '+u+'</span>' : '';
    ph+='<div class="part'+(clickable?' ck':'')+(op?' open':'')+'" data-mount="'+esc(mp)+'" data-ok="'+(clickable?1:0)+'" title="'+esc(tip)+'">'+
      '<div class="ph"><span class="pm">'+esc(title)+
        (sub?'<em class="pmp">'+esc(sub)+'</em>':'')+
      '</span><span class="pp" style="color:'+col+'">'+d.pct+'%</span></div>'+
      '<div class="puse">'+esc(pu||'\u00a0')+'</div>'+
      '<div class="line"><div class="u" style="width:'+d.pct+'%;background:'+col+'"></div></div>'+
      '<div class="nums"><span>总 '+d.total+' '+u+'</span><span>已用 '+d.used+' '+u+'</span><span>剩余 '+d.free+' '+u+'</span>'+rv+'</div>'+
      '<div class="expand">'+(clickable?'<span>'+(op?'<span class="tx">收起占用构成</span>':'<span class="tx">展开占用构成</span>')+'</span><span class="go">进入 →</span>':'<span style="opacity:.55">受保护 · 不可浏览</span>')+'</div>'+
      '<div class="breakdown" style="display:'+(op?'block':'none')+'">'+(op||'')+'</div></div>'});
  $('parts').innerHTML=ph||'<div class="desc">暂无磁盘数据</div>';
  bindParts();

  renderWifiBasic(m.wifi);

  var g=m.gnss,ga=m.gnss_age;
  setTxt('gnssDesc','定位数据 · '+(ga>=0?ga+'s 前更新':'采集中'));
  if(g.lon!==undefined){
    var q=g.quality_txt||'--';
    var qc=(q.indexOf('RTK')>=0||q==='差分 GPS')?'good':(q==='GPS'?'mid':'bad');
    setTxt('gnssMeta',(g.sats!==undefined?g.sats+' 星':'')+' · '+q);
    $('gnss').innerHTML=
      '<div class="ghero">'+
        // 纬度经度同一行：两值并列，省掉一整块高度
        '<div class="gh"><div class="gk">纬度 / 经度</div>'+
          '<div class="gv pair">'+
            '<span class="pv"><em>纬</em>'+g.lat.toFixed(6)+'<small>°N</small></span>'+
            '<span class="pv"><em>经</em>'+g.lon.toFixed(6)+'<small>°E</small></span>'+
          '</div>'+
          '<div class="gs">WGS-84 坐标</div></div>'+
        '<div class="gh"><div class="gk">定位质量</div><div class="gv"><span class="qbadge '+qc+'">'+esc(q)+'</span></div><div class="gs">卫星 '+g.sats+' 颗 · HDOP '+(g.hdop!==undefined?g.hdop:'--')+'</div></div>'+
        // 速度航向同一行
        '<div class="gh"><div class="gk">速度 / 航向</div>'+
          '<div class="gv pair">'+
            '<span class="pv"><em>速</em>'+(g.speed!==undefined?g.speed:'--')+'<small>m/s</small></span>'+
            '<span class="pv"><em>向</em>'+((g.heading!==undefined&&g.heading!==null)?g.heading:'--')+'<small>°</small></span>'+
          '</div>'+
          '<div class="gs">正北为 0°，顺时针递增</div></div>'+
      '</div>'+
      '<div class="gmini">'+
        // 速度/航向已在上方主项并列展示，小格不再重复；补齐 6 项与右侧 IMU 对齐
        miniItem('卫星数',g.sats,'颗')+miniItem('HDOP',g.hdop,'')+
        miniItem('PDOP',g.pdop,'')+miniItem('海拔',g.alt,'m')+
        miniItem('定位类型',esc(q),'')+miniItem('数据龄',(m.gnss_age>=0?m.gnss_age:'--'),'s')+
      '</div>';
  }else{
    setTxt('gnssMeta','');
    $('gnss').innerHTML='<div class="desc">等待定位数据（无信号或服务未就绪）</div>';
  }

  var im=m.imu,ia=m.imu_age;
  setTxt('imuDesc','三轴数据 · '+(ia>=0?ia+'s 前更新':'采集中'));
  if(im.accel_z!==undefined){
    var amag=Math.sqrt((im.accel_x||0)*(im.accel_x||0)+(im.accel_y||0)*(im.accel_y||0)+(im.accel_z||0)*(im.accel_z||0));
    var gmag=Math.sqrt((im.gyro_x||0)*(im.gyro_x||0)+(im.gyro_y||0)*(im.gyro_y||0)+(im.gyro_z||0)*(im.gyro_z||0));
    setTxt('imuMeta','合加速度 '+amag.toFixed(3)+' m/s²');
    $('imu').innerHTML=
      '<div class="ghero">'+
        '<div class="gh"><div class="gk">加速度合量</div><div class="gv">'+amag.toFixed(3)+'<small>m/s²</small></div><div class="gs">静止时应约 9.8（重力）</div></div>'+
        '<div class="gh"><div class="gk">角速度合量</div><div class="gv">'+gmag.toFixed(4)+'<small>°/s</small></div><div class="gs">静止时应接近 0</div></div>'+
        '<div class="gh"><div class="gk">IMU 温度</div><div class="gv">'+(im.temperature!==undefined?im.temperature:'--')+'<small>°C</small></div><div class="gs">'+((im.temperature>60)?'偏高':'正常')+'</div></div>'+
      '</div>'+
      '<div class="gmini">'+
        miniItem('加速度 X',im.accel_x,'m/s²')+miniItem('加速度 Y',im.accel_y,'m/s²')+miniItem('加速度 Z',im.accel_z,'m/s²')+
        miniItem('角速度 X',im.gyro_x,'°/s')+miniItem('角速度 Y',im.gyro_y,'°/s')+miniItem('角速度 Z',im.gyro_z,'°/s')+
      '</div>';
  }else{
    setTxt('imuMeta','');
    $('imu').innerHTML='<div class="desc">等待 IMU 数据</div>';
  }

  // ---- RTK 差分定位卡：数据全部来自 GNSS 接收机，无额外进程 ----
  // 关键：设备当前没有差分源（ucDiffAge=0xff、usStationID=0xffff），
  // 面板必须如实说"未接入差分源"，而不是显示一个好看的假精度。
  renderRtk(m.gnss);

  // ---- 高精定位融合：只读状态 ----
  renderLoc(m.loc);

  hist.cpu.push(m.cpu.avg);hist.gpu.push(m.gpu);hist.mem.push(m.ram.pct);
  ['cpu','gpu','mem'].forEach(function(k){if(hist[k].length>H)hist[k].shift()});
}
function cssv(n){return getComputedStyle(document.documentElement).getPropertyValue(n).trim()}

/* ---- RTK 差分定位 ----
   差分链路三态（后端已算好 rtk_state）：
     ok    —— 龄期 <=5s，改正数新鲜
     lag   —— 6~30s，改正数更新变慢
     stale —— >30s，已过期
     none  —— 从未收到改正数（ucDiffAge=0xff / 基站 ID=0xffff）
   本机实测为 none：接收机没有基站/CORS 数据链路，只能出 GPS 单点解。 */
function renderRtk(g){
  g=g||{};
  var st=g.rtk_state||'none';
  var box=$('rtk');if(!box)return;
  var col=st==='ok'?'good':(st==='lag'?'mid':'bad');
  setTxt('rtkMeta',g.rtk_state_txt||'--');
  if(g.quality_txt===undefined&&g.quality===undefined){
    setTxt('rtkMeta','');
    box.innerHTML='<div class="desc">等待 GNSS 数据</div>';
    return;
  }
  // 精度三轴：E/N/U 分别对应东向/北向/天向，单位米（后端已从 0.01m 换算）
  var e=g.eacc,n=g.nacc,u=g.uacc;
  var accTxt='--';
  if(e!==undefined&&n!==undefined&&u!==undefined){
    accTxt='E '+e+' / N '+n+' / U '+u+' m';
  }
  // 水平精度取 E/N 的较大者 —— 车规常用口径，比单独看东向更有意义
  var horiz='--';
  if(e!==undefined&&n!==undefined){
    var hv=Math.max(e,n);
    horiz=hv.toFixed(2)+' m';
  }
  box.innerHTML=
    '<div class="ghero">'+
      '<div class="gh"><div class="gk">差分链路</div>'+
        '<div class="gv"><span class="qbadge '+col+'">'+esc(g.rtk_state_txt||'--')+'</span></div>'+
        '<div class="gs">'+(g.rtk_state==='none'?'接收机未收到改正数，当前为单点解':
          (g.station_id!==undefined&&g.station_id!==null?'基站 ID '+g.station_id:'基站 ID 未知'))+'</div></div>'+
      '<div class="gh"><div class="gk">水平精度</div>'+
        '<div class="gv">'+horiz+'</div>'+
        '<div class="gs">'+esc(accTxt)+'</div></div>'+
      '<div class="gh"><div class="gk">定位模式</div>'+
        '<div class="gv"><span class="qbadge '+(g.quality>=3?'good':(g.quality===2?'mid':'bad'))+'">'+
          esc(g.quality_txt||'--')+'</span></div>'+
        '<div class="gs">卫星 '+(g.sats!==undefined?g.sats:'--')+' 颗</div></div>'+
    '</div>'+
    '<div class="gmini">'+
      miniItem('差分龄期',(g.diff_age===undefined||g.diff_age===null)?'无差分':g.diff_age,
               (g.diff_age===undefined||g.diff_age===null)?'':'s')+
      miniItem('基站 ID',(g.station_id===undefined||g.station_id===null)?'未连接':g.station_id,'')+
      miniItem('GDOP',g.gdop,'')+miniItem('VDOP',g.vdop,'')+
      miniItem('TDOP',g.tdop,'')+
      miniItem('速度精度',(g.vacc_e!==undefined?Math.max(g.vacc_e,g.vacc_n||0,g.vacc_u||0).toFixed(2):'--'),
               (g.vacc_e!==undefined?'m/s':''))+
    '</div>'+
    // 第二组：时间基准与三轴速度。东/北/天向定位精度不在这里重复 ——
    // 上方「水平精度」的副文本已经列出 E/N/U 三轴，重复只是浪费高度。
    '<div class="gmini">'+
      miniItem('GPS 周',g.week,'')+
      miniItem('周内秒',(g.tow!==undefined?g.tow.toFixed(1):'--'),(g.tow!==undefined?'s':''))+
      miniItem('接收机时间',g.rx_time||'--','')+
      miniItem('东向速度',g.vel_e,(g.vel_e!==undefined?'m/s':''))+
      miniItem('北向速度',g.vel_n,(g.vel_n!==undefined?'m/s':''))+
      miniItem('天向速度',g.vel_u,(g.vel_u!==undefined?'m/s':''))+
    '</div>';
}

/* ---- 高精定位融合（localization 模块）----
   面板只反映「跑没跑」，不提供启动按钮。
   该节点订阅 40+ topic（激光点云 / 前视相机 / 高精地图 horizon / 底盘报文），
   本机缺多项输入且无差分源，拉起必然初始化失败，还会和 sunnypilot 抢内存。 */
function renderLoc(l){
  l=l||{};
  var box=$('loc');if(!box)return;
  var run=!!l.running;
  setTxt('locMeta',run?'运行中 PID '+l.pid:'未运行');
  var rtk=l.rtk_daemon;
  box.innerHTML=
    '<div class="ghero">'+
      '<div class="gh"><div class="gk">融合节点</div>'+
        '<div class="gv"><span class="qbadge '+(run?'good':'bad')+'">'+(run?'运行中':'未运行')+'</span></div>'+
        '<div class="gs">'+(run?('PID '+l.pid):'localization 模块未启动')+'</div></div>'+
      '<div class="gh"><div class="gk">RTK 守护</div>'+
        '<div class="gv"><span class="qbadge '+(rtk?'good':'mid')+'">'+(rtk?'运行中':'未运行')+'</span></div>'+
        '<div class="gs">rtk_someipd · 差分服务端</div></div>'+
      '<div class="gh"><div class="gk">融合输出</div>'+
        '<div class="gv">'+(run?'/mla/egopose':'--')+'</div>'+
        '<div class="gs">'+(run?'位姿已发布':'无输出（节点未启动）')+'</div></div>'+
    '</div>'+
    '<div class="gmini">'+
      miniItem('节点进程',run?'运行中':'未启动','')+
      miniItem('RTK 守护',rtk?'运行中':'未运行','')+
      miniItem('输出 topic',run?'9 个':'--','')+
      miniItem('融合算法','DDPF3.0','')+
      miniItem('激光重定位','需点云','')+
      miniItem('高精地图','需 horizon','')+
    '</div>'+
    '<div class="desc" style="margin-top:10px;font-size:11px;color:var(--mut);line-height:1.6">'+
      '该节点把 GNSS/IMU/轮速/相机/点云/高精地图融合成车辆位姿（/mla/egopose），供 ADAS 与泊车使用。'+
      '本机缺激光点云、前视相机仅 3/4 在线、且无差分源，节点未启动；面板只读状态，不提供启动操作。</div>';
}
function draw(){
  var cv=$('chart');if(!cv)return;var cx=cv.getContext('2d'),dpr=window.devicePixelRatio||1,w=cv.clientWidth,h=cv.clientHeight;
  if(!w||!h)return;
  cv.width=w*dpr;cv.height=h*dpr;cx.setTransform(dpr,0,0,dpr,0,0);cx.clearRect(0,0,w,h);
  var bd=cssv('--bd'),mut=cssv('--mut');
  cx.strokeStyle=bd;cx.lineWidth=1;cx.fillStyle=mut;cx.font='10px sans-serif';
  for(var g=0;g<=4;g++){var y=10+(h-26)*g/4;cx.beginPath();cx.moveTo(32,y);cx.lineTo(w,y);cx.stroke();cx.fillText((100-g*25)+'%',2,y+3)}
  [['cpu','--c1'],['gpu','--c2'],['mem','--c3']].forEach(function(s){
    var d=hist[s[0]];if(d.length<2)return;cx.beginPath();
    for(var i=0;i<d.length;i++){var x=32+(w-38)*i/(H-1),y=10+(h-26)*(1-d[i]/100);i?cx.lineTo(x,y):cx.moveTo(x,y)}
    cx.strokeStyle=cssv(s[1]);cx.lineWidth=2;cx.lineJoin='round';cx.stroke();
  });
  cx.fillStyle=mut;cx.font='10px sans-serif';cx.fillText('-60',32,h-2);cx.fillText('now',w-26,h-2);
}
function fetchMetrics(){
  fetch('/api/metrics',{cache:'no-store'}).then(function(r){
    if(r.status===401){location.replace('/');return null}
    return r.json()
  }).then(function(m){if(m){render(m);draw()}}).catch(function(){});
}

/* ===== 文件管理 ===== */
function loadRoots(){
  fetch('/api/roots').then(function(r){return r.json()}).then(function(d){
    var nb=d.nobrowse||[];
    var h='';(d.roots||[]).forEach(function(r){
      var dis=nb.indexOf(r)>=0;
      h+='<span class="chip'+(r===curPath?' on':'')+(dis?' off':'')+'" data-p="'+esc(r)+'"'+
         (dis?' title="仅统计占用，不提供浏览"':'')+'>'+esc(r)+'</span>';
    });$('roots').innerHTML=h;
    Array.prototype.forEach.call(document.querySelectorAll('#roots .chip'),function(el){
      if(el.classList.contains('off'))return;
      el.onclick=function(){browse(this.getAttribute('data-p'))}});
  }).catch(function(){});
}
function crumbHtml(p){
  var parts=p.split('/').filter(Boolean),acc='',h='<a data-p="/">/</a>';
  parts.forEach(function(seg){acc+='/'+seg;h+='<span class="sep">›</span><a data-p="'+esc(acc)+'">'+esc(seg)+'</a>'});
  return h;
}
function browse(p){
  curPath=p;$('crumb').textContent='加载中…';
  fetch('/api/dir?path='+encodeURIComponent(p)).then(function(r){
    if(r.status===401){location.replace('/');return null}
    return r.json()
  }).then(function(d){
    if(!d)return;
    if(d.error){$('crumb').innerHTML='<span style="color:var(--hot)">'+esc(d.error)+'</span>';return}
    curPath=d.path;
    // 同步快捷入口高亮（之前只在初始化跑一次，跳转后高亮会停在旧位置）
    Array.prototype.forEach.call(document.querySelectorAll('#roots .chip'),function(el){
      var p=el.getAttribute('data-p');
      if(p===d.path||(d.path.indexOf(p+'/')===0&&p!=='/'))el.classList.add('on');
      else el.classList.remove('on');
    });
    var h=crumbHtml(d.path);
    if(d.parent)h+='<span class="sep">|</span><a data-p="'+esc(d.parent)+'">↑ 上一级</a>';
    $('crumb').innerHTML=h;
    Array.prototype.forEach.call(document.querySelectorAll('#crumb a'),function(el){
      el.onclick=function(){browse(this.getAttribute('data-p'))}});
    var items=d.items||[],max=1;
    items.forEach(function(it){if(it.bytes>max)max=it.bytes});
    var bh='';
    items.forEach(function(it){
      var pct=Math.max(1,Math.round(it.bytes*100/max));
      var col=it.level==='safe'?'var(--safe)':it.level==='warn'?'var(--warn)':it.level==='locked'?'var(--lock)':'var(--c1)';
      var nm=it.isdir?'<span style="color:var(--c1);cursor:pointer" class="bpn" data-p="'+esc(it.path)+'">'+esc(it.name)+'/</span>'
                      :'<span title="'+esc(it.path)+'">'+esc(it.name)+'</span>';
      var acts=it.isdir
        ? '<button class="mini bpn" data-p="'+esc(it.path)+'">进入 →</button>'
        : '<button class="mini bpr" data-p="'+esc(it.path)+'">预览</button> <button class="mini bpd" data-p="'+esc(it.path)+'">下载</button>';
      bh+='<tr>'+
        '<td>'+(it.isdir?'📁':'📄')+'</td>'+
        '<td class="nm" title="'+esc(it.note||'')+'">'+nm+'</td>'+
        '<td><span class="lvl '+lvlCls(it.level)+'">'+esc(lvlTxt(it))+'</span></td>'+
        '<td class="rt">'+fsBytes(it.bytes)+'</td>'+
        '<td><div class="bar"><div style="width:'+pct+'%;background:'+col+'"></div></div></td>'+
        '<td class="rt">'+acts+'</td></tr>';
    });
    $('tbody').innerHTML=bh||'<tr><td colspan="6" style="padding:20px;text-align:center;color:var(--mut)">空目录</td></tr>';
    Array.prototype.forEach.call(document.querySelectorAll('#tbody .bpn'),function(el){
      el.onclick=function(){browse(this.getAttribute('data-p'))}});
    Array.prototype.forEach.call(document.querySelectorAll('#tbody .bpr'),function(el){
      el.onclick=function(){preview(this.getAttribute('data-p'))}});
    Array.prototype.forEach.call(document.querySelectorAll('#tbody .bpd'),function(el){
      el.onclick=function(){download(this.getAttribute('data-p'))}});
  }).catch(function(e){$('crumb').innerHTML='<span style="color:var(--hot)">'+esc(e)+'</span>'});
}
function scanBig(){
  $('bigHint').textContent='扫描中…';$('btnBig').disabled=true;
  fetch('/api/bigfiles').then(function(r){return r.json()}).then(function(d){
    $('btnBig').disabled=false;bigCache=d;
    var its=d.items||[],max=1;its.forEach(function(x){if(x.bytes>max)max=x.bytes});
    var h='';
    its.forEach(function(it){
      h+='<tr><td><span class="lvl '+lvlCls(it.level)+'">'+esc(lvlTxt(it))+'</span></td>'+
        '<td class="nm" title="'+esc(it.note||'')+'">'+esc(it.path)+'</td>'+
        '<td class="rt">'+fsBytes(it.bytes)+'</td>'+
        '<td class="rt"><button class="mini bpr" data-p="'+esc(it.path)+'">预览</button> <button class="mini bpd" data-p="'+esc(it.path)+'">下载</button></td></tr>';
    });
    $('bigbody').innerHTML=h||'<tr><td colspan="4" style="padding:20px;text-align:center;color:var(--mut)">未发现 ≥20MB 文件</td></tr>';
    $('bigHint').textContent='共 '+its.length+' 项 · '+fsBytes(d.total||0);
    Array.prototype.forEach.call(document.querySelectorAll('#bigbody .bpr'),function(el){
      el.onclick=function(){preview(this.getAttribute('data-p'))}});
    Array.prototype.forEach.call(document.querySelectorAll('#bigbody .bpd'),function(el){
      el.onclick=function(){download(this.getAttribute('data-p'))}});
  }).catch(function(e){$('btnBig').disabled=false;$('bigHint').textContent='失败：'+e});
}
function openModal(title){
  $('mtitle').textContent=title;$('mbody').innerHTML='<pre>加载中…</pre>';$('mfoot').innerHTML='';
  $('modal').classList.add('open');
}
function closeModal(){$('modal').classList.remove('open')}
function preview(p){
  openModal(p);
  fetch('/api/preview?path='+encodeURIComponent(p)).then(function(r){return r.json()}).then(function(d){
    if(d.kind==='text'){
      $('mbody').innerHTML='<pre>'+esc(d.content)+'</pre>';
      $('mfoot').innerHTML='<span>'+d.lines+' 行'+(d.truncated?'（已截断，仅显示前 200KB）':'')+' · '+fsBytes(d.size)+'</span>';
    }else if(d.kind==='image'){
      $('mbody').innerHTML='<img src="'+d.content+'">';
      $('mfoot').innerHTML='<span>'+fsBytes(d.size)+'</span>';
    }else{
      $('mbody').innerHTML='<pre>'+esc(d.message||'二进制文件，不支持预览')+'</pre>';
    }
    $('mfoot').innerHTML+=' <button class="mini bpd2">下载</button>';
    var b=document.querySelector('#mfoot .bpd2');if(b)b.onclick=function(){download(p)};
  }).catch(function(e){$('mbody').innerHTML='<pre style="color:var(--hot)">'+esc(e)+'</pre>'});
}
function download(p){
  var a=document.createElement('a');
  a.href='/api/download?path='+encodeURIComponent(p);
  a.download=p.split('/').pop();document.body.appendChild(a);a.click();document.body.removeChild(a);
}
function diag(){
  openModal('空间诊断报告');
  fetch('/api/diagnosis').then(function(r){return r.json()}).then(function(d){
    $('mbody').innerHTML='<pre>'+esc(d.report||'')+'</pre>';
    $('mfoot').innerHTML='<button class="mini" id="copyDiag">复制全文</button>';
    var c=$('copyDiag');if(c)c.onclick=function(){
      var ta=document.createElement('textarea');ta.value=d.report||'';document.body.appendChild(ta);ta.select();
      try{document.execCommand('copy');c.textContent='已复制'}catch(e){}
      document.body.removeChild(ta);
    };
  }).catch(function(e){$('mbody').innerHTML='<pre style="color:var(--hot)">'+esc(e)+'</pre>'});
}

/* ===== 控制域 ===== */
var CMD_CACHE=[];
function loadCmds(){
  fetch('/api/cmd/catalog').then(function(r){return r.json()}).then(function(d){
    CMD_CACHE=d.items||[];
    var gs={},order=[];
    CMD_CACHE.forEach(function(c){if(!gs[c.g]){gs[c.g]=[];order.push(c.g)}gs[c.g].push(c)});
    var h='';
    order.forEach(function(g){
      h+='<div class="cg"><div class="t">'+esc(g)+'</div><div class="cgbtns">';
      gs[g].forEach(function(c){
        h+='<button class="cbtn'+(c.danger?' danger':'')+'" data-id="'+esc(c.id)+'" data-lab="'+esc(c.label)+'">'+esc(c.label)+'</button>';
      });
      h+='</div></div>';
    });
    $('cmdgroups').innerHTML=h;
    Array.prototype.forEach.call(document.querySelectorAll('#cmdgroups .cbtn'),function(el){
      el.onclick=function(){runCmd(this.getAttribute('data-id'),this.getAttribute('data-lab'),this)}});
  }).catch(function(e){$('cmdgroups').innerHTML='<div style="color:var(--hot);font-size:12px">'+esc(e)+'</div>'});
}
function runCmd(id,label,btn){
  var meta=CMD_CACHE.filter(function(c){return c.id===id})[0]||{};
  if(meta.danger&&!confirm('「'+label+'」属于高危操作，确认执行？'))return;
  if(btn){btn.disabled=true;var old=btn.textContent;btn.textContent='执行中…'}
  $('cEmpty').style.display='none';
  var pre=$('cout');pre.style.display='block';
  pre.textContent='> '+label+'\n执行中…';
  $('chead').innerHTML='<b>'+esc(label)+'</b><span>执行中…</span>';
  fetch('/api/cmd/run',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({id:id})}).then(function(r){
      if(r.status===401){location.replace('/');return null}
      return r.json()
    }).then(function(d){
      if(btn){btn.disabled=false;btn.textContent=old}
      if(!d)return;
      if(!d.ok){pre.textContent='> '+label+'\n[失败] '+(d.error||'未知错误');return}
      pre.textContent=(d.out||'(无输出)');
      var cls=d.rc===0?'rc-ok':'rc-bad';
      $('chead').innerHTML='<b>'+esc(d.label)+'</b> <span>'+d.ts+'</span> <span>耗时 '+d.ms+'ms</span>'+
        ' <span class="'+cls+'">退出码 '+d.rc+'</span>';
      loadAudit();
      if(d.restart_self){setTimeout(function(){location.reload()},2500)}
    }).catch(function(e){
      if(btn){btn.disabled=false;btn.textContent=old}
      pre.textContent='> '+label+'\n[异常] '+e;
    });
}
function loadAudit(){
  fetch('/api/audit').then(function(r){return r.json()}).then(function(d){
    var h='';(d.items||[]).forEach(function(it){
      var hasRc=(it.rc!==undefined&&it.rc!==null);
      var ok=it.rc===0;
      h+='<div class="row"><span class="tm">'+esc(it.ts)+'</span><span class="ac">'+esc(it.detail||it.action)+'</span>'+
        '<span class="rc" style="color:'+(ok?'var(--ok)':hasRc?'var(--hot)':'var(--mut)')+'">'+
        (hasRc?'rc='+it.rc:'—')+'</span>'+
        '<span style="color:var(--mut)">'+(it.ms!=null?it.ms+'ms':'')+'</span></div>';
    });
    $('auditbox').innerHTML=h||'<div style="color:var(--mut);font-size:12px">暂无操作记录</div>';
  }).catch(function(){});
}

/* ===== 事件绑定 ===== */
document.querySelectorAll('nav button').forEach(function(b){b.onclick=function(){
  document.querySelectorAll('nav button').forEach(function(x){x.classList.remove('on')});
  document.querySelectorAll('.tab').forEach(function(x){x.classList.remove('on')});
  b.classList.add('on');$(b.dataset.t).classList.add('on');draw();
  if(b.dataset.t==='fs'&&!$('tbody').innerHTML)browse(curPath);
  if(b.dataset.t==='sh'&&!$('cmdgroups').innerHTML){loadCmds();loadAudit()}
  if(b.dataset.t==='md'&&!WIFI_STATE.basic)loadSaved();
}});
$('btnBig').onclick=scanBig;
$('btnDiag').onclick=diag;
$('btnAudit').onclick=loadAudit;
$('mx').onclick=closeModal;
$('modal').onclick=function(e){if(e.target===this)closeModal()};
$('logout').onclick=function(){fetch('/api/logout').then(function(){location.replace('/')})};
window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change',draw);

fetch('/api/me').then(function(r){return r.json()}).then(function(d){setTxt('whoami',d.user||'--')}).catch(function(){});
loadRoots();
clock();setInterval(clock,1000);fetchMetrics();setInterval(fetchMetrics,3000);
</script></body></html>"""


# ============================ HTTP ============================
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    # ---------- helpers ----------
    def _cookie(self, name):
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == name:
                    return v
        return None

    def _user(self):
        return verify_token(self._cookie("orin_sk"))

    def _send(self, body, ctype="text/plain; charset=utf-8", code=200, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra:
            for k, v in extra:
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200, extra=None):
        self._send(json.dumps(obj, ensure_ascii=False),
                   "application/json; charset=utf-8", code, extra)

    def _401(self):
        self._json({"ok": False, "error": "未登录"}, 401)

    # ---------- GET ----------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        user = self._user()

        if path == "/api/login":
            self._json({"ok": False, "error": "请用 POST"}, 405)
            return

        if not user:
            if path in ("/", "/health"):
                self._send(LOGIN_PAGE, "text/html; charset=utf-8")
            else:
                self._401()
            return

        try:
            if path == "/api/metrics":
                self._json(build_metrics())
            elif path == "/api/me":
                self._json({"ok": True, "user": user})
            elif path == "/api/logout":
                self._json({"ok": True}, extra=[("Set-Cookie",
                           "orin_sk=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")])
            elif path == "/api/roots":
                ordered = [r for r in ROOT_PRIMARY if r in ROOTS]
                extra = [r for r in ROOTS if r not in ordered]
                self._json({"roots": ordered + extra,
                            "nobrowse": sorted(NOBROWSE)})
            elif path == "/api/dir":
                self._json(listdir(qs.get("path", ["/userdata"])[0]))
            elif path == "/api/bigfiles":
                items = scan_bigfiles()
                self._json({"items": items,
                            "total": sum(i["bytes"] for i in items)})
            elif path == "/api/diagnosis":
                rep, _, _ = build_diagnosis()
                audit(user, "diagnosis", "生成空间诊断报告")
                self._json({"report": rep})
            elif path == "/api/preview":
                self._preview(qs.get("path", [""])[0])
            elif path == "/api/download":
                self._download(qs.get("path", [""])[0], user)
            elif path == "/api/cmd/catalog":
                self._json({"items": cmd_catalog()})
            elif path == "/api/wifi":
                st = wifi_status()
                st["rssi"] = wifi_rssi()
                st["saved"] = wifi_saved()
                st["guard"] = guard_state()
                self._json(st)
            elif path == "/api/wifi/scan":
                audit(user, "wifi:scan", "扫描周边 WiFi")
                lst = wifi_scan()
                self._json({"items": lst, "guard": guard_state()})
            elif path == "/api/lan":
                audit(user, "lan:scan", "发现局域网设备")
                self._json(lan_scan(ping=qs.get("ping", ["1"])[0] != "0"))
            elif path == "/api/mount":
                mp = qs.get("mount", [""])[0]
                if mp not in ROOTS:
                    self._json({"ok": False, "error": "该挂载点不支持展开",
                                "items": [], "other_mp": [], "shown_sum": 0, "fs_used": 0})
                else:
                    d = mount_breakdown(mp)
                    self._json({"ok": True, "mount": mp, "items": d["items"],
                                "other_mp": d["other_mp"],
                                "shown_sum": d["shown_sum"], "fs_used": d["fs_used"]})
            elif path == "/api/audit":
                self._json({"items": read_audit(40)})
            elif path in ("/", "/health"):
                self._send(PAGE, "text/html; charset=utf-8")
            else:
                self._send("not found", code=404)
        except Exception as ex:
            self._json({"ok": False, "error": str(ex)}, 500)

    def _preview(self, p):
        rp = safe_path(p)
        if not rp or not os.path.isfile(rp):
            self._json({"kind": "none", "message": "文件不存在或不在允许范围"})
            return
        size = os.path.getsize(rp)
        ext = os.path.splitext(rp)[1].lower()
        img = ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
        if img:
            if size > PREVIEW_IMG_MAX:
                self._json({"kind": "none", "message": "图片过大（>6MB），请直接下载", "size": size})
                return
            with open(rp, "rb") as f:
                b = f.read()
            mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                    ".gif": "image/gif", ".bmp": "image/bmp", ".webp": "image/webp"}[ext]
            self._json({"kind": "image", "size": size,
                        "content": "data:%s;base64,%s" % (mime, base64.b64encode(b).decode())})
            return
        # 文本判定：读 4KB 探测 NUL
        try:
            with open(rp, "rb") as f:
                head = f.read(4096)
        except Exception as ex:
            self._json({"kind": "none", "message": str(ex)})
            return
        if b"\x00" in head:
            self._json({"kind": "binary", "size": size,
                        "message": "二进制文件（%s），不支持文本预览，可下载" % fs_human(size)})
            return
        lim = min(size, PREVIEW_TEXT_MAX)
        with open(rp, "rb") as f:
            b = f.read(lim)
        txt = b.decode("utf-8", "replace")
        self._json({"kind": "text", "size": size, "content": txt,
                    "lines": txt.count("\n") + 1,
                    "truncated": size > PREVIEW_TEXT_MAX})

    def _download(self, p, user):
        rp = safe_path(p)
        if not rp or not os.path.isfile(rp):
            self._send("文件不存在或不在允许范围", code=404)
            return
        size = os.path.getsize(rp)
        if size > DOWNLOAD_MAX:
            self._send("文件过大（>512MB），请走 SSH", code=413)
            return
        name = os.path.basename(rp)
        audit(user, "download", rp, rc=0)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition",
                         'attachment; filename="%s"' % urllib.parse.quote(name))
        self.end_headers()
        try:
            with open(rp, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---------- POST ----------
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n).decode("utf-8", "replace")) if n else {}
        except Exception:
            payload = {}

        if path == "/api/login":
            user = str(payload.get("u", "")).strip()
            pwd = str(payload.get("p", ""))
            if verify_login(user, pwd):
                tok = sign_token(user)
                audit(user, "login", "登录成功", rc=0)
                self._json({"ok": True, "user": user},
                           extra=[("Set-Cookie",
                                   "orin_sk=%s; Path=/; Max-Age=%d; HttpOnly; Secure; SameSite=Lax"
                                   % (tok, SESSION_TTL))])
            else:
                audit(user or "-", "login", "登录失败", rc=1)
                time.sleep(0.6)
                self._json({"ok": False, "error": "用户名或密码错误"}, 401)
            return

        user = self._user()
        if not user:
            self._401()
            return

        if path == "/api/cmd/run":
            self._json(run_command(user, str(payload.get("id", ""))))
        elif path == "/api/lan/ping":
            self._json(lan_ping(str(payload.get("ip", ""))))
        elif path == "/api/wifi/connect":
            ssid = str(payload.get("ssid", ""))
            pwd = str(payload.get("pwd", ""))
            audit(user, "wifi:connect", "连接 " + ssid)
            self._json(wifi_connect(ssid, pwd))
        elif path == "/api/wifi/disconnect":
            audit(user, "wifi:disconnect", "断开当前 WiFi")
            self._json(wifi_disconnect())
        elif path == "/api/logout":
            self._json({"ok": True}, extra=[("Set-Cookie",
                       "orin_sk=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")])
        else:
            self._json({"ok": False, "error": "未知操作"}, 404)

    def log_message(self, fmt, *args):
        pass


def fs_human(b):
    b = b or 0
    if b >= 1073741824:
        return "%.2f GB" % (b / 1073741824.0)
    if b >= 1048576:
        return "%.1f MB" % (b / 1048576.0)
    if b >= 1024:
        return "%.0f KB" % (b / 1024.0)
    return "%d B" % b


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128


def warm_cache():
    """启动后预热最常点开的分区构成，避免用户首次点击等 4 秒。"""
    time.sleep(8)  # 等采集线程稳定
    for mp in ("/", "/userdata", "/applog", "/otadata"):
        try:
            mount_breakdown(mp)
        except Exception:
            pass
        time.sleep(1)


def main():
    for fn in (collector, gnss_worker, imu_worker, sys_worker, warm_cache):
        threading.Thread(target=fn, daemon=True).start()
    time.sleep(1)
    httpd = Server(("0.0.0.0", PORT), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT, KEY)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
