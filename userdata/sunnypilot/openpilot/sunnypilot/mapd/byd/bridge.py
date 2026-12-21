#!/usr/bin/env python3
"""Bridge BYD(Momenta) HD map / HD localization / TBT navigation from the MFR bus into cereal.

数据面: 只读订阅 MFR 话题, 唯一的写操作是目的地 RoutingRequest(侦察文档 §3.1):
  /navigation/info  (tbt_mfrmsgs.NavigationInfo)               -> bydNavInfo
  /mla/egopose      (mla_localization_mfrmsgs.MLALocalization) -> bydHdLocalization
  /lane_navi_info/tbt + navi_path_user_select_sts/_conf          -> bydNavInfo.route* 多路线(§3.3)
  BydNavDestRequest (params) -> /m_navigation/mff/map_routing_request (RoutingRequest)
                              -> BydNavDestStatus (params) 回报结果

OEM Python 栈(/app/algorithm/deploy)自带旧版纯 python protobuf 运行时, 必须插到 sys.path
最前(venv 的 protobuf 5.x 加载不了 OEM 的旧 _pb2.py); mfrpy 是纯 ctypes 绑定, 3.12 可用。
接口全貌与对接设计见 docs/hdmap_recon_20261214.md。
"""
import ctypes
import json
import math
import os
import pathlib
import re
import signal
import subprocess
import sys
import threading
import time

# --- OEM MFR 栈路径(设备)。顺序: protobuf 运行时先于消息包与 mfrpy ---
OEM_PROTOBUF_PATH = "/app/algorithm/deploy/modules/momenta_python_deps/python"
OEM_PY_PATH = "/app/algorithm/deploy/common/python"           # mfrpy
OEM_MSGS_PATH = OEM_PY_PATH + "/momenta_mfr_messages"         # tbt_mfrmsgs 等消息包
OEM_LIB_DIR = "/app/algorithm/deploy/common/lib"
OEM_LIB_PATH = OEM_LIB_DIR + ":/app/algorithm/deploy/modules/map_provider/lib:/dimw/lib:/dimw/lib/obs:"
# glibc 在进程启动时缓存 LD_LIBRARY_PATH, 之后进程内修改不影响 dlopen 的依赖搜索
# (实测: 改了环境变量后 libmfruntime.so 本身按显式路径找到, 但它的依赖 libmmemory.so.1.0
# 仍找不到)。所以缺 OEM 库路径时在 main() 入口 re-exec 重启自己, execv 保留命令行参数,
# manager 无感。注意: 这段不能放在模块顶层——`python -m pytest/unittest` 导入本模块时
# sys.argv 是 -m 展开形式, execv 会把测试进程替换成无法解析的 argv(静默失败)。
def _reexec_with_oem_ld() -> None:
  if os.path.isdir(OEM_LIB_DIR) and OEM_LIB_DIR not in os.environ.get("LD_LIBRARY_PATH", ""):
    _ld = os.environ.get("LD_LIBRARY_PATH", "")
    os.environ["LD_LIBRARY_PATH"] = OEM_LIB_PATH + ((":" + _ld) if _ld else "")
    os.environ.setdefault("MFRUNTIME_DYNAMIC_LIBRARY_PATH", OEM_LIB_DIR)
    # 只在 argv[0] 确实是本文件(直接 python bridge.py / -m 等价展开)时才 re-exec。
    # manager 用 multiprocessing fork 启动托管进程, fork 子进程的 sys.argv 就是
    # manager 自己的([".../manager.py"])+继承父进程已缓存的链接器搜索路径; 此时
    # execv 会把 manager.py 再拉起一个(双 manager: managerState 双 publisher,
    # 老 manager pm.send 抛 MultiplePublishersError 被吞 -> 静默秒退)。
    # manager 场景正确做法: manager 的 LD_LIBRARY_PATH 里预先带上 OEM_LIB_PATH
    # (launch_pc.sh/replay_lexus_py.sh 已注入), 这里跳过 re-exec。
    if os.path.basename(sys.argv[0] or "") != "bridge.py":
      return
    os.execv(sys.executable, [sys.executable] + sys.argv)
os.environ.setdefault("MFRUNTIME_DYNAMIC_LIBRARY_PATH", OEM_LIB_DIR)
# 台架实测: 静止时 /navigation/info 被 map_provider/mff 以 std_mfrmsgs/MFRMessageHeader
# 注册(实车该话题由 tbt 链路发布 NavigationInfo)。订阅声明与 master 注册类型不一致会触发
# C++ [handle_data_type_match] terminate 直接 abort, 且 env 开关 MFR_DISABLE_MESSAGE_TYPE_CHECK
# 实测无效——订阅前先用 mfrtopic info 查 master 注册类型, 按声明类型匹配(见 get_master_type)。
for _p in (OEM_PROTOBUF_PATH, OEM_MSGS_PATH, OEM_PY_PATH):
  if os.path.isdir(_p) and _p not in sys.path:
    sys.path.insert(0, _p)

# standalone-friendly bootstrap: allow running this file directly from the repo tree
_REPO_PARENT = str(pathlib.Path(__file__).resolve().parents[4])
if _REPO_PARENT not in sys.path:
  sys.path.insert(0, _REPO_PARENT)

# 注意: openpilot.cereal.messaging(msgq capi)与 openpilot.common.params(libdp) 必须在
# MFR get_communication_manager() **之后** import(台架实测: 先加载它们会让 MFR comm init
# 抛 YAML::TypedBadConversion<unsigned int> terminate; 反序则共存无恙, 见踩坑记录 §22)。
# 因此二者都在 main() 里 MfrBusClient 建立成功后才 import。

from openpilot.sunnypilot.mapd.byd.route_progress import RouteProgress, valid_fix

MFR_MASTER_URL = os.environ.get("MFR_MASTER_URL", "mfrrpc://127.0.0.1:11300")
# 名字带 pid: 进程若在 subscribe 匹配阶段被 C++ terminate, master 会残留同名注册,
# 同名重注册会导致后续 init 在 yaml/匹配路径上崩溃(台架实测)。每次新名字绕开残留。
MFR_NODE_NAME = f"sunnypilot_map_bridge_{os.getpid()}_node"
# 台架实测: register_node 的 node_name 与 init 的 machine_name **不能同名**
# ("Can not register machine node with same name"), 否则 get_communication_manager()
# 返回无效句柄, 一调 subscribe 就 segfault。
MFR_MACHINE_NAME = f"sunnypilot_map_bridge_{os.getpid()}_machine"
MFRTOPIC_BIN = "/app/algorithm/deploy/common/bin/mfrtopic"

TOPIC_NAV_INFO = "/navigation/info"       # TBT 更新 ~1Hz
TOPIC_EGOPOSE = "/mla/egopose"            # 高精定位; 转发节流到 services.py 注册的 20Hz
# 多路线(侦察文档 §3.3): 头机播 LaneNaviInfo(含 sd_paths 备选路线集与当前 path),
# 用户在头机点选路线 -> sts 请求、conf 确认。桥接只读, 选路动作仍由头机发起。
TOPIC_LANE_NAVI = "/lane_navi_info/tbt"                 # lane_navi_info_mfrmsgs.LaneNaviInfo
TOPIC_PATH_SELECT_STS = "/hmi/mff/navi_path_user_select_sts"     # 选路请求 (事件)
TOPIC_PATH_SELECT_CONF = "/mff/hmi/navi_path_user_select_sts_conf"  # 选路确认 (事件)
# 目的地(唯一的写话题): mff_main_node 订阅, 转发 system_manager 算路。
# 坐标系按经纬度直发(mff 协议期望值), 生效条件实车验证(侦察文档 §3.1/§5)。
TOPIC_ROUTING_REQUEST = "/m_navigation/mff/map_routing_request"
NAV_PUBLISH_DT = 0.5
EGO_PUBLISH_DT = 0.05
DEST_POLL_DT = 0.5
RETRY_DT = 10.0
DEBUG_STATUS_DT = 5.0
WEB_NAV_STATE_PATH = "/run/carrot-byd-nav-live/web_nav.json"
GPS_STATE_PATH = "/run/carrot-byd-nav-live/state.json"
OEM_NAV_FALLBACK_S = 3.0


def log(msg: str) -> None:
  print(f"[byd_map_bridge] {msg}", flush=True)


class MfrBusClient:
  """mfrpy 最小封装: 连 master、注册节点、订阅(可发布); 收到消息只记最新原始字节
  (C++线程回调)。订阅/发布任一步失败抛异常, 由主循环退避重试。"""

  def __init__(self, topics: dict, publish_topics: dict | None = None, extra_msg_mods: tuple = ()):
    import mfrpy
    from mfrpy.core.machine.node import MFRNode
    from mfrpy.core.machine.subscriber import MFRSubscriberConfig
    from mfrpy.core.machine.publisher import MFRPublisherConfig
    # 已知 wrapper 注册表(用于按 master 注册类型声明订阅)
    from tbt_mfrmsgs import tbt_mfrmsgs as _tbt
    from mla_localization_mfrmsgs import mla_localization_mfrmsgs as _mla
    from std_mfrmsgs import std_mfrmsgs as _std
    self._known: dict[str, type] = {}
    for _mod in (_tbt, _mla, _std, *extra_msg_mods):
      for _name in dir(_mod):
        _obj = getattr(_mod, _name)
        if isinstance(_obj, type) and _name.startswith("MFRMessage") and hasattr(_obj, "static_type"):
          self._known[_obj.static_type()] = _obj

    self.latest: dict[str, tuple[float, bytes]] = {}
    self.counts: dict[str, int] = {t: 0 for t in topics}
    self._lock = threading.Lock()
    self._keepalive = []  # callback/config 对象必须保活(C 侧持有指针)

    self._machine = mfrpy.MFRNodeMachine()
    self._machine.reset()
    self._machine.register_node({
      "node": MFRNode.from_obj({}),
      "node_name": MFR_NODE_NAME,
      "node_param_yaml": "{}",
    })
    self._machine.init({
      "machine_url": MFR_MASTER_URL,
      "machine_name": MFR_MACHINE_NAME,
      "is_simulation": False,
      "machine_param_yaml": "{}",
    })
    self._machine.run()
    comm = self._machine.get_node_handle().get_communication_manager()

    self._subs = {}
    for topic, msg_cls in topics.items():
      decl_cls = self._decl_class(topic, msg_cls)
      cb = self._make_cb(topic)
      cfg = MFRSubscriberConfig.from_obj({
        "topic_name": topic,
        "queue_size": 2,               # 只要最新帧
        "thread_tag": "op_map",
        "message_define": decl_cls.static_message_define(),
        "md5sum": decl_cls.static_md5sum(),
        "type": decl_cls.static_type(),
        "callback": cb,
        "check_full_queue": False,
      })
      self._subs[topic] = comm.subscribe(cfg)
      self._keepalive.append((cb, cfg))

    self._pubs: dict[str, object] = {}
    for topic, msg_cls in (publish_topics or {}).items():
      # 发布端类型必须与 master 上订阅方注册的一致(同 _decl_class 的匹配规则);
      # map_routing_request 当前无发布者, master 记录的是 mff 订阅类型, 我们的
      # wrapper 与之同源, 直接按 wrapper 声明即可(台架 mfrtopic info 已核对)。
      pub_cfg = MFRPublisherConfig.from_obj({
        "topic_name": topic,
        "queue_size": 4,
        "message_define": msg_cls.static_message_define(),
        "md5sum": msg_cls.static_md5sum(),
        "type": msg_cls.static_type(),
        "is_latch": False,
      })
      self._pubs[topic] = comm.advertise(pub_cfg)
      self._keepalive.append(pub_cfg)

  def publish(self, topic: str, data: bytes) -> None:
    """发布序列化后的 protobuf 字节(路径与 OEM mfbag_tools/mfbag_pub.py 相同)。"""
    import mfrpy
    buf = mfrpy.MFRMessageDataBuffer.from_obj({'buffer': data, 'size': len(data)})
    msg_data = mfrpy.MFRMessageData.from_obj({'buffer': buf})
    pub_data = mfrpy.MFRPublishedMessageData.from_obj({'data': msg_data})
    self._pubs[topic].publish(pub_data)

  def _query_master_type(self, topic: str) -> str | None:
    try:
      out = subprocess.run([MFRTOPIC_BIN, "info", topic], capture_output=True, text=True,
                           timeout=10).stdout
      # `[ \t]*` 而非 `\s*`: 空注册话题输出 "Type:\n\nPublishers", `\s*` 会跨行把
      # "Publishers" 误当类型 (导致 unknown wrapper -> RuntimeError -> C++ 析构段错误)
      m = re.search(r"^Type:[ \t]*(\S+)", out, re.M)
      return m.group(1) if m else None
    except Exception:
      return None

  def _decl_class(self, topic: str, msg_cls: type) -> type:
    """声明类型必须与 master 注册一致, 否则 reader/writer 匹配时 C++ terminate(abort)。
    payload 解码始终按 msg_cls(在 main 中), 与声明类型无关。"""
    master_type = self._query_master_type(topic)
    # "" / "*": master 无具体注册(空话题或通配注册), 没有可对齐的对方类型, 按我方 wrapper 声明
    if master_type in (None, "", "*") or master_type == msg_cls.static_type():
      return msg_cls
    decl_cls = self._known.get(master_type)
    if decl_cls is None:
      # 不认识的注册类型: 声明成它需要它的 message_define/md5, 我们没有 -> 放弃本轮,
      # 抛异常走主循环退避重试(OEM 栈重启后类型可能变化)
      raise RuntimeError(f"{topic}: master type {master_type} not in known wrappers")
    log(f"{topic}: master registered as {master_type}, subscribing as such, decoding as {msg_cls.static_type()}")
    return decl_cls

  def _make_cb(self, topic: str):
    def on_msg() -> None:
      try:
        sub = self._subs[topic]
        if sub.empty():
          return
        raw = sub.fetch_newest_and_clear()["data"]["buffer"]
        with self._lock:
          self.latest[topic] = (time.monotonic(), bytes(raw))
          self.counts[topic] += 1
      except Exception:
        pass  # 队列竞争(主循环同刻在拉)直接丢这帧
    return ctypes.CFUNCTYPE(None)(on_msg)

  def take(self, topic: str) -> tuple[float, bytes] | None:
    with self._lock:
      return self.latest.pop(topic, None)

  def stop(self) -> None:
    try:
      self._machine.stop()
    except Exception:
      pass


def fill_route_state(route: dict, lane_navi=None, sts=None, conf=None) -> None:
  """多路线状态缓存更新(事件型话题, 只记最新):
  LaneNaviInfo.path.id = 当前行驶路线, sd_paths = 备选集; sts/conf = 头机选路请求/确认。"""
  if lane_navi is not None:
    route["count"] = len(lane_navi.sd_paths)
    p = lane_navi.path
    if p.available & 1:  # Path.ID_VALID
      route["selected"] = p.id
  if sts is not None and sts.path_id_req:
    route["req"] = sts.path_id_req
  if conf is not None and conf.path_id_resp:
    route["selected"] = conf.path_id_resp
    route["ok"] = conf.status_code == 0


def fill_nav_info(nav, b) -> None:
  """tbt_mfrmsgs.NavigationInfo -> cereal BydNavInfo (字段映射见侦察文档 §2)。"""
  status = nav.navi_status.value if nav.HasField("navi_status") else 0
  b.naviStatus = min(status, 4)
  b.valid = status == 1  # NavSts_1_navigation
  if nav.HasField("guide_action"):
    b.guideAction = nav.guide_action.value
  b.distanceToNextGuidance = float(nav.distance_to_next_guidance)
  b.distanceToRamp = float(nav.distance_to_ramp)
  b.distanceToDestination = float(nav.distance_to_destination)
  if nav.HasField("current_road_info"):
    r = nav.current_road_info
    b.roadClass = r.road_class.value
    b.roadForm = r.road_form.value
    b.roadType = r.road_type.value
    b.mainSideRoad = r.main_side_road_status.value
    b.speedLimitValid = r.current_speed_limit > 0
    b.speedLimitKph = float(r.current_speed_limit)
  if nav.HasField("next_intersection"):
    ni = nav.next_intersection
    b.numberOfLanes = ni.number_of_lanes
    b.laneActions = [v.value for v in ni.lane_guidance_list]       # repeated LaneActionEnum
    b.highlightLane = [v.value == 1 for v in ni.highlight_lane_list]  # HighLightLaneEnum: 1=HighLight
  if nav.HasField("navi_road_traffic_light_sts"):
    b.trafficLightStatus = nav.navi_road_traffic_light_sts.status
    b.trafficLightDist = float(nav.navi_road_traffic_light_sts.dist)
  if nav.HasField("current_location") and nav.current_location.invalid == 0:
    b.hasLocation = True
    b.latitude = nav.current_location.latitude
    b.longitude = nav.current_location.longitude


def fill_hd_localization(ego, b) -> None:
  """mla_localization.MLALocalization -> cereal BydHdLocalization。
  available 字段是枚举值位掩码(GLOBAL=1/LOCAL=2 等, 见 mla IDL)。"""
  if ego.position.available & 1:
    p = ego.position.position_global
    b.latitude, b.longitude, b.altitude = p.latitude, p.longitude, p.altitude
    b.valid = True
  if ego.orientation.available & 1:  # euler_global
    b.heading = ego.orientation.euler_global.yaw
  if ego.velocity.available & 1:
    v = ego.velocity.velocity_global
    b.velocityEast, b.velocityNorth = v.ve, v.vn
  if ego.position_std.available & 1:
    s = ego.position_std.pos_std_global
    b.posStdEast, b.posStdNorth = s.std_pe, s.std_pn
  if ego.status.available:
    b.quality = ego.status.status_info.quality
  if ego.road_lane_id_info.lane_id.id != 0:
    r = ego.road_lane_id_info
    b.laneValid = True
    b.laneId = r.lane_id.id
    b.roadId = r.road_id.id
    b.laneOffset = r.offset
    b.roadClass = r.road_class


def _map_amap_action(action: str, instruction: str) -> int:
  for text in (action, instruction):
    for token, value in (("掉头", 7), ("驶出环岛", 0), ("离开环岛", 0), ("出环岛", 0),
                         ("环岛", 19), ("到达", 20), ("左前", 3), ("右前", 4), ("左后", 5), ("右后", 6),
                         ("靠左", 9), ("靠右", 10), ("左转", 1), ("右转", 2), ("直行", 8)):
      if token in text:
        return value
  return 0


def _read_json_file(path: str) -> dict | None:
  try:
    if os.path.isfile(path):
      with open(path, encoding="utf-8") as f:
        obj = json.load(f)
      return obj if isinstance(obj, dict) else None
  except Exception:
    pass
  return None


def fill_web_nav_info(web_nav, gps, b, tracker: RouteProgress):
  """Only publish fallback guidance for a current fix matched to this route."""
  b.valid = False
  b.naviStatus = 3
  b.guideAction = 0
  if valid_fix(gps):
    b.hasLocation = True
    b.latitude, b.longitude = float(gps["latitude"]), float(gps["longitude"])
  try:
    match = tracker.update(web_nav, gps)
  except (TypeError, ValueError, KeyError, IndexError, OverflowError):
    match = None
  if match is None:
    if web_nav and web_nav.get("active"):
      b.naviStatus = 4 if valid_fix(gps) else 0
    return None
  idx, distance, remaining, arrived = match
  steps = web_nav["steps"]
  step = steps[idx]
  action = _map_amap_action(str(step.get("action") or ""), str(step.get("instruction") or ""))
  # The OEM protocol has no exit-ring code. Preserve this instruction only for the web display.
  exit_ring = action == 0 and any(t in str(step.get("action") or step.get("instruction") or "")
                                  for t in ("驶出环岛", "离开环岛", "出环岛"))
  b.naviStatus = 1
  b.valid = True
  b.guideAction = 20 if arrived else action
  b.distanceToNextGuidance = 0.0 if arrived else distance
  b.distanceToDestination = 0.0 if arrived else remaining
  b.routeCount = 1
  b.routeSelected = 1
  return {"routeTs": web_nav.get("ts"), "stepIndex": idx, "exitRing": exit_ring and not arrived,
          "nextRoad": steps[idx + 1].get("road", "") if idx + 1 < len(steps) and not arrived else "",
          "targetWgs": step.get("endWgs") if not arrived else None}


def _write_guidance(info, stamp):
  # Extra display metadata is paired with exactly one cereal message, without changing the wire schema.
  path = os.path.join(os.path.dirname(WEB_NAV_STATE_PATH), "web_guidance.json")
  try:
    with open(path + ".tmp", "w", encoding="utf-8") as f:
      json.dump({"logMonoTime": stamp, "guidance": info}, f)
    os.replace(path + ".tmp", path)
  except OSError:
    pass


def parse_destination(raw: str) -> tuple[float, float, int]:
  """Parse/validate BydNavDestRequest JSON ({"lat","lon","seq"}). Raises ValueError."""
  req = json.loads(raw)
  if not isinstance(req, dict):
    raise ValueError("request must be a JSON object")
  lat = float(req["lat"])
  lon = float(req["lon"])
  seq = int(req.get("seq", 0) or 0)
  if lat == 0.0 and lon == 0.0:
    raise ValueError("zero coordinates")
  if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
    raise ValueError("coordinates out of range")
  return lat, lon, seq


def publish_routing_request(client: "MfrBusClient", lat: float, lon: float, seq: int) -> None:
  """One RoutingRequest{type=ROUTE_ENDS, route_ends[0]=(lon,lat)} -> mff 算路。
  x/y 与经纬度对应关系以实车验证为准(侦察文档 §5); seq 透传到 order_id 便于对账。"""
  from framework_status_mfrmsgs import framework_status_mfrmsgs as fw
  m = fw.MFRMessageRoutingRequest()
  p = m.proto
  p.header.stamp = int(time.time() * 1e9)
  p.order_id = seq
  p.type.value = 0  # ROUTE_ENDS
  pt = p.route_ends.add()
  pt.x = lon
  pt.y = lat
  client.publish(TOPIC_ROUTING_REQUEST, m.serialize())


def main() -> None:
  _reexec_with_oem_ld()
  stop_flag = threading.Event()
  signal.signal(signal.SIGINT, lambda *_: stop_flag.set())
  signal.signal(signal.SIGTERM, lambda *_: stop_flag.set())

  def load_topics() -> tuple[dict, dict, tuple] | None:
    """OEM 消息包延迟加载: 非 BYD 设备/栈未挂载时返回 None, 由主循环静默重试。"""
    if not os.path.isdir(OEM_PY_PATH):
      return None
    from tbt_mfrmsgs import tbt_mfrmsgs
    from mla_localization_mfrmsgs import mla_localization_mfrmsgs
    from framework_status_mfrmsgs import framework_status_mfrmsgs
    from lane_navi_info_mfrmsgs import lane_navi_info_mfrmsgs
    from LHUAS_hmi_mfrmsgs import LHUAS_hmi_mfrmsgs
    subs = {TOPIC_NAV_INFO: tbt_mfrmsgs.MFRMessageNavigationInfo,
            TOPIC_EGOPOSE: mla_localization_mfrmsgs.MFRMessageMLALocalization,
            TOPIC_LANE_NAVI: lane_navi_info_mfrmsgs.MFRMessageLaneNaviInfo,
            TOPIC_PATH_SELECT_STS: LHUAS_hmi_mfrmsgs.MFRMessageNaviPathUserSelectSts,
            TOPIC_PATH_SELECT_CONF: LHUAS_hmi_mfrmsgs.MFRMessageNaviPathUserSelectStsConfirm}
    pubs = {TOPIC_ROUTING_REQUEST: framework_status_mfrmsgs.MFRMessageRoutingRequest}
    extra = (lane_navi_info_mfrmsgs, LHUAS_hmi_mfrmsgs)  # 加入 known wrapper 注册表
    return subs, pubs, extra

  topics: dict | None = None
  pub_topics: dict | None = None
  extra_mods: tuple = ()
  client: MfrBusClient | None = None
  # messaging/Params 延迟 import(见文件顶部注释), 用 None 区分"尚未可用"
  messaging_mod = None
  params = None
  pm = None
  last_pub_nav = last_pub_ego = 0.0
  last_oem_nav = 0.0
  tracker = RouteProgress()
  last_status = 0.0
  last_dest_poll = 0.0
  last_dest_raw: str | None = None
  check_previous_ack = True
  # 多路线状态缓存(事件型话题, 只保最新, 每次发 nav 时随附)
  route: dict = {"count": 0, "selected": 0, "req": 0, "ok": False}

  while not stop_flag.is_set():
    if client is None:
      try:
        if topics is None:
          loaded = load_topics()
          if loaded is None:
            raise FileNotFoundError(OEM_PY_PATH)  # 非 BYD 设备/算法栈未挂载
          topics, pub_topics, extra_mods = loaded
        client = MfrBusClient(topics, pub_topics, extra_msg_mods=extra_mods)
        log(f"connected to MFR master {MFR_MASTER_URL}, subscribed {list(topics)}")
        # MFR comm 已建立, 现在才允许加载 openpilot 原生栈(顺序敏感, 见顶部注释)
        if messaging_mod is None:
          from openpilot.cereal import messaging as messaging_mod  # type: ignore[no-redef]
          from openpilot.common.params import Params
          params = Params()
          # 本 fork 的 Params.put 强类型: 注册为 INT 的键必须传 python int
          for key, default in (("BydHdMapEnable", 1), ("BydHdMapDebugLog", 0)):
            if params.get(key) is None:
              params.put(key, default)
          pm = messaging_mod.PubMaster(["bydNavInfo", "bydHdLocalization"])
      except Exception as e:
        topics = pub_topics = None  # import 失败与连接失败同等对待, 下轮重载重试
        log(f"MFR connect failed: {e!r}, retry in {RETRY_DT:.0f}s")
        stop_flag.wait(RETRY_DT)
        continue

    def param_int(name: str, default: int) -> int:
      raw = params.get(name)
      try:
        return int(raw) if raw is not None else default
      except ValueError:
        return default

    enabled = param_int("BydHdMapEnable", 1) != 0
    debug = param_int("BydHdMapDebugLog", 0) != 0

    # 目的地请求: UI/WebUI 写 params, 这里翻译成 RoutingRequest, 结果写回 status 键。
    # A manager restart must not replay an already acknowledged destination.
    now = time.monotonic()
    if now - last_dest_poll >= DEST_POLL_DT:
      last_dest_poll = now
      raw_dest = params.get("BydNavDestRequest")
      if check_previous_ack:
        check_previous_ack = False
        try:
          previous = json.loads(params.get("BydNavDestStatus") or "{}")
          if raw_dest and previous.get("seq") == parse_destination(raw_dest)[2]:
            last_dest_raw = raw_dest
        except (ValueError, TypeError, KeyError, AttributeError):
          pass
      if raw_dest and raw_dest != last_dest_raw:
        last_dest_raw = raw_dest
        status: dict = {"seq": 0, "state": "error", "detail": "", "lat": 0.0, "lon": 0.0}
        try:
          lat, lon, seq = parse_destination(raw_dest)
          status.update(seq=seq, lat=lat, lon=lon)
          if not enabled:
            status.update(state="disabled", detail="BydHdMapEnable is off")
          else:
            publish_routing_request(client, lat, lon, seq)
            status.update(state="sent", detail="RoutingRequest published")
        except Exception as e:
          status["detail"] = repr(e)
        try:
          params.put("BydNavDestStatus", json.dumps(status, ensure_ascii=False))
        except Exception as e:
          log(f"dest status write failed: {e!r}")
        log(f"destination {raw_dest!r} -> {status['state']} {status['detail']}")

    # 禁用时保持连接但停发(不断开总线订阅, 便于随时开启)
    if enabled:
      # 多路线状态: 事件型话题, 先消费更新缓存(不受 nav 节流影响, 避免漏最新选路)
      for tkey, skey in ((TOPIC_LANE_NAVI, "lane_navi"), (TOPIC_PATH_SELECT_STS, "sts"),
                         (TOPIC_PATH_SELECT_CONF, "conf")):
        item = client.take(tkey)
        if item is not None:
          try:
            m = topics[tkey]()
            m.deserialize(item[1])
            fill_route_state(route, **{skey: m.proto})
          except Exception as e:
            if debug:
              log(f"{tkey} deserialize failed: {e!r}")

      item = client.take(TOPIC_NAV_INFO)
      if item is not None and now - last_pub_nav >= NAV_PUBLISH_DT:
        try:
          m = topics[TOPIC_NAV_INFO]()
          m.deserialize(item[1])
          dat = messaging_mod.new_message("bydNavInfo", valid=True)
          fill_nav_info(m.proto, dat.bydNavInfo)
          dat.bydNavInfo.routeCount = min(route["count"], 255)
          dat.bydNavInfo.routeSelected = route["selected"]
          dat.bydNavInfo.routeReq = route["req"]
          dat.bydNavInfo.routeSelOk = route["ok"]
          pm.send("bydNavInfo", dat)
          last_pub_nav = now
          last_oem_nav = now
        except Exception as e:
          if debug:
            log(f"nav deserialize failed: {e!r}")
      elif now - last_oem_nav >= OEM_NAV_FALLBACK_S and now - last_pub_nav >= NAV_PUBLISH_DT:
        try:
          web_nav = _read_json_file(WEB_NAV_STATE_PATH)
          gps_state = _read_json_file(GPS_STATE_PATH)
          dat = messaging_mod.new_message("bydNavInfo", valid=True)
          info = fill_web_nav_info(web_nav, gps_state, dat.bydNavInfo, tracker)
          _write_guidance(info, dat.logMonoTime)
          pm.send("bydNavInfo", dat)
          last_pub_nav = now
        except Exception as e:
          if debug:
            log(f"web nav fallback failed: {e!r}")

      item = client.take(TOPIC_EGOPOSE)
      if item is not None and now - last_pub_ego >= EGO_PUBLISH_DT:
        try:
          m = topics[TOPIC_EGOPOSE]()
          m.deserialize(item[1])
          dat = messaging_mod.new_message("bydHdLocalization", valid=True)
          fill_hd_localization(m.proto, dat.bydHdLocalization)
          pm.send("bydHdLocalization", dat)
          last_pub_ego = now
        except Exception as e:
          if debug:
            log(f"ego deserialize failed: {e!r}")

      if debug and now - last_status >= DEBUG_STATUS_DT:
        log(f"nav={client.counts[TOPIC_NAV_INFO]} ego={client.counts[TOPIC_EGOPOSE]} "
            f"lni={client.counts[TOPIC_LANE_NAVI]} sel={client.counts[TOPIC_PATH_SELECT_STS]} "
            f"conf={client.counts[TOPIC_PATH_SELECT_CONF]} route={route} enabled=1")
        last_status = now
    stop_flag.wait(0.02)

  if client is not None:
    client.stop()
  log("stopped")


if __name__ == "__main__":
  main()
