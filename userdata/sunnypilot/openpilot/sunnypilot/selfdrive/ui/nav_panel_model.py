"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

车道面板的数据整理(纯函数, 不依赖 raylib, 可无界面单测): 把 bydNavInfo(TBT 车道
清单)与 noaLaneStatus(引导决策)合成一帧渲染视图描述。绘制在
selfdrive/ui/sunnypilot/onroad/lane_guidance_panel.py。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from openpilot.system.ui.lib.multilang import tr
from openpilot.sunnypilot.selfdrive.controls.lib.nav_lane_guidance import (
  DIR_BUS, DIR_LEFT, DIR_RIGHT, DIR_STRAIGHT, DIR_UTURN, lane_action_dir_bits)

NAV_STALE_S = 3.0          # bydNavInfo 2Hz; 超过即认为桥/OEM 导航数据断流
BLINK_HZ = 1.5             # 提示箭头闪烁频率

# GuideActionEnum(tbt): 数字来自设备端 tbt_mfrmsgs 注释表
GUIDE_ACTION_TEXT: dict[int, str] = {
  1: tr("左转"), 2: tr("右转"), 3: tr("向左前方行驶"), 4: tr("向右前方行驶"),
  5: tr("左侧变道掉头"), 6: tr("右侧变道掉头"), 7: tr("掉头"), 8: tr("直行"),
  9: tr("沿左侧道路行驶"), 10: tr("沿右侧道路行驶"), 11: tr("向左岔路行驶"),
  12: tr("向右岔路行驶"), 13: tr("左前方岔路"), 14: tr("右前方岔路"),
  15: tr("左后方岔路"), 16: tr("右后方岔路"), 17: tr("进入环岛"), 18: tr("离开环岛"),
  19: tr("进入环岛"), 20: tr("到达目的地"),
}

# RoadClassEnum: 0 高速 6 城市快速, 其余按普通城市路文案
ROAD_CLASS_TEXT: dict[int, str] = {0: tr("高速"), 6: tr("快速路")}

# noaLaneStatus.reason -> 底部状态行文案。未收录的 reason 原样显示(调试可见)。
REASON_TEXT: dict[str, str] = {
  "disabled": tr("导航车道引导已关闭"),
  "no_maneuver": tr("前方暂无转向动作"),
  "slow": tr("车速过低, 暂不准备车道"),
  "too_close": tr("距离路口过近, 不再变道"),
  "too_far": tr("尚未进入变道窗口"),
  "debounce": tr("正在确认识别"),
  "settle": tr("变道后复核中"),
  "cooldown": tr("短暂冷静期"),
  "in_lane": tr("已在推荐车道"),
  "no_target": tr("没有可用的推荐车道"),
  "no_position": tr("正在定位所在车道"),
  "no_lane": tr("等待目标车道出现"),
  "edge": tr("目标一侧是路缘"),
  "need_proof": tr("向右变道请打灯确认"),
  "stale": tr("未收到导航车道数据"),
  "driver_veto": tr("已服从驾驶员指示"),
  "prep": tr("正向导航侧预偏一个车道"),
  "visual": tr("正在请求变道"),
  "hold:too_far": tr("临近出口, 维持变道请求"),
}

BLOCK_TEXT: dict[str, str] = {"bsm": tr("盲区来车, 等待"), "edge": tr("目标侧路缘, 等待")}


@dataclass
class LaneCell:
  bits: int = 0          # DIR_* 位掩码(nav_lane_guidance), 0 = 未知
  recommended: bool = False
  restricted: bool = False


@dataclass
class LaneView:
  nav_ok: bool = False
  guide_text: str = ""
  dist_text: str = ""
  road_class_text: str = ""
  lanes: list[LaneCell] = field(default_factory=list)
  ego_lane: int = -1        # 引导侧的自车估计(地图车道编号, 0=最左), -1 未知
  target_lane: int = -1
  lanes_to_cross: int = 0
  status_text: str = ""
  attention_dir: int = 0    # 闪烁提示方向: -1 左, 0 无, 1 右
  blocked: bool = False
  block_text: str = ""
  route_text: str = ""      # 多路线: "共 N 条 · 当前 #id" (选路在头机操作)


def _fmt_dist(dist: float, metric: bool) -> str:
  if metric:
    return f"{int(dist)} m" if dist < 1000 else f"{dist / 1000:.1f} km"
  ft = dist * 3.28084
  return f"{int(round(ft / 50) * 50)} ft" if ft < 900 else f"{dist * 0.000621371:.1f} mi"


@dataclass
class InfoRow:
  label: str
  value: str
  emphasis: int = 0   # 0 常规, 1 好(绿), 2 差(红)


@dataclass
class InfoCard:
  rows: list[InfoRow] = field(default_factory=list)
  dest_text: str = ""


# BydNavDestStatus.state -> 目的地行后缀
DEST_STATE_TEXT: dict[str, str] = {
  "sent": tr("已下发"), "error": tr("失败"), "disabled": tr("数据源未启用"),
}


def build_info_card(hd, speed_kmh: float, dest: dict | None, metric: bool = True) -> InfoCard:
  """左上状态卡 + 右上目的地行(参考其它主机的导航 HUD 卡布局)。

  ``hd`` 为 bydHdLocalization reader 或 None; ``dest`` 为 BydNavDestStatus 解析后的
  dict(state/lat/lon/name 可缺)。纯数据, 无 raylib。
  """
  c = InfoCard()
  unit = "km/h" if metric else "mph"
  v = speed_kmh if metric else speed_kmh * 0.621371
  c.rows.append(InfoRow(tr("车速"), f"{int(v)} {unit}"))

  hd_ok = hd is not None and bool(getattr(hd, "valid", False))
  if hd_ok:
    c.rows.append(InfoRow(tr("经度"), f"{float(hd.longitude):.6f}"))
    c.rows.append(InfoRow(tr("纬度"), f"{float(hd.latitude):.6f}"))
    c.rows.append(InfoRow(tr("海拔"), f"{float(hd.altitude):.1f} m"))
    # mla heading: 东零逆时针 rad → 北零顺时针角度显示(约定待实车核对, 见 custom.capnp 注释)
    bearing = (90.0 - math.degrees(float(hd.heading))) % 360.0
    c.rows.append(InfoRow(tr("航向"), f"{int(bearing)}°"))
  else:
    for label in (tr("经度"), tr("纬度"), tr("海拔"), tr("航向")):
      c.rows.append(InfoRow(label, "--"))
  c.rows.append(InfoRow(tr("定位"), "OK" if hd_ok else tr("未接入"), 1 if hd_ok else 2))
  if hd_ok and bool(getattr(hd, "laneValid", False)):
    c.rows.append(InfoRow(tr("车道"), str(int(hd.laneId))))
  else:
    c.rows.append(InfoRow(tr("车道"), "--"))

  if dest:
    name = str(dest.get("name") or "").strip()
    if not name and dest.get("lat") is not None and dest.get("lon") is not None:
      name = f"{float(dest['lat']):.4f}, {float(dest['lon']):.4f}"
    state = DEST_STATE_TEXT.get(str(dest.get("state", "")), "")
    parts = [p for p in (tr("目的地"), name, state) if p]
    if len(parts) > 1:
      c.dest_text = parts[0] + " " + " · ".join(parts[1:])
  return c


def build_route_text(nav) -> str:
  """多路线文案: 头机给出多条备选路线时显示"共 N 条 · 当前 #id"。

  选路动作在头机完成(桥接只读转发), req != selected 表示用户已点选但当前路线未更新。
  单路线/无数据显示空串。
  """
  if nav is None:
    return ""
  count = int(getattr(nav, "routeCount", 0))
  if count <= 1:
    return ""
  sel = int(getattr(nav, "routeSelected", 0))
  req = int(getattr(nav, "routeReq", 0))
  text = tr("共") + f" {count} " + tr("条路线 · 当前") + f" #{sel}"
  if req and req != sel:
    text += tr(" (待切换") + f" #{req})"
  return text


def build_lane_view(nav, noa, now: float, metric: bool = True) -> LaneView:
  """Pure data assembly from the two feeds (wrappers/readers or None) -- no raylib.

  ``nav`` 需暴露 valid/guideAction/distanceToNextGuidance/roadClass/numberOfLanes/
  laneActions/highlightLane 与本地接收时刻 ``ts``(单调秒, 与 now 同时钟)。
  """
  v = LaneView()
  nav_ok = nav is not None and bool(getattr(nav, "valid", False))
  nav_age = float("inf") if nav is None else max(0.0, now - float(getattr(nav, "ts", now)))
  v.nav_ok = nav_ok and nav_age <= NAV_STALE_S

  guide = int(getattr(nav, "guideAction", 0)) if nav is not None else 0
  dist = float(getattr(nav, "distanceToNextGuidance", 0.0)) if nav is not None else 0.0
  v.guide_text = GUIDE_ACTION_TEXT.get(guide, "")
  if v.nav_ok and dist > 0:
    v.dist_text = _fmt_dist(dist, metric)
  if nav is not None:
    v.road_class_text = ROAD_CLASS_TEXT.get(int(getattr(nav, "roadClass", 255)), tr("城市道路") if v.guide_text else "")
  v.route_text = build_route_text(nav)

  count = int(getattr(nav, "numberOfLanes", 0)) if v.nav_ok else 0
  actions = list(getattr(nav, "laneActions", []))[:count] if count else []
  highlight = list(getattr(nav, "highlightLane", []))[:count] if count else []
  for i in range(count):
    action = int(actions[i]) if i < len(actions) else 255
    bits = lane_action_dir_bits(action)
    v.lanes.append(LaneCell(bits=bits,
                            recommended=bool(highlight[i]) if i < len(highlight) else False,
                            restricted=(bits & DIR_BUS) != 0))

  if noa is not None:
    v.ego_lane = int(noa.egoLane)
    v.target_lane = int(noa.targetLane)
    v.lanes_to_cross = int(noa.lanesToCross)
    reason = str(noa.reason)
    v.blocked = bool(noa.blocked)
    if v.blocked:
      v.block_text = BLOCK_TEXT.get(str(noa.blockReason), tr("等待安全时机"))
    v.status_text = REASON_TEXT.get(reason, reason)
    if reason == "need_proof":
      v.status_text = REASON_TEXT["need_proof"]
    if not v.nav_ok:
      v.status_text = REASON_TEXT["stale"]
    blink = int(noa.virtualBlinker)
    if blink == 1 or (reason == "need_proof" and int(noa.direction) < 0):
      v.attention_dir = -1
    elif blink == 2 or (reason == "need_proof" and int(noa.direction) > 0):
      v.attention_dir = 1
  elif not v.nav_ok:
    v.status_text = REASON_TEXT["stale"]
  return v
