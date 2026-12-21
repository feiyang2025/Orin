"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

导航车道面板: 把车机高精导航(bydNavInfo, TBT)与车道引导决策(noaLaneStatus)画成
"车道级"视图 -- 路口车道箭头、推荐车道高亮、自车所在车道、变道请求与提示。
这是本车"地图"的呈现形式(无在线底图, 数据来自 MFR 总线桥, 见 mapd/byd/bridge.py)。
不显示/分屏/独立三模式由 MainLayout 按 MapDisplayMode 调度。

数据整理在 sunnypilot/selfdrive/ui/nav_panel_model.py(纯函数, 可无界面单测)。
"""
from __future__ import annotations

import json
import time

import raylib_nb as rl

from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget
from openpilot.sunnypilot.selfdrive.controls.lib.nav_lane_guidance import (
  DIR_LEFT, DIR_RIGHT, DIR_STRAIGHT, DIR_UTURN)
from openpilot.sunnypilot.selfdrive.ui.nav_panel_model import (
  BLINK_HZ, REASON_TEXT, InfoCard, LaneView, build_info_card, build_lane_view)


class _NavStamp:
  """bydNavInfo reader + 本地接收时刻(SubMaster recv_time, 单调秒)。reader 不可改。"""

  __slots__ = ("_r", "ts")

  def __init__(self, reader, ts: float):
    self._r = reader
    self.ts = ts

  def __getattr__(self, name):
    return getattr(self._r, name)


class Colors:
  PANEL_BG = rl.Color(16, 18, 22, 224)
  LANE_BG = rl.Color(52, 56, 62, 255)
  LANE_RECOMMENDED = rl.Color(46, 160, 67, 255)
  LANE_TARGET = rl.Color(0, 140, 255, 255)
  LANE_RESTRICTED = rl.Color(120, 96, 40, 255)
  ARROW = rl.Color(235, 238, 240, 255)
  ARROW_DIM = rl.Color(150, 155, 160, 255)
  WHITE = rl.WHITE
  GREY = rl.Color(150, 155, 149, 255)
  AMBER = rl.Color(255, 179, 0, 255)
  CARD_BG = rl.Color(10, 12, 16, 200)
  GOOD = rl.Color(70, 200, 110, 255)
  BAD = rl.Color(230, 80, 70, 255)


class LaneGuidancePanelSP(Widget):
  def __init__(self):
    super().__init__()
    self._view = LaneView()
    self._card = InfoCard()
    self._dest_raw: str | None = None
    self._dest: dict = {}
    self._dest_next_read = 0.0
    self._font_bold = gui_app.font(FontWeight.BOLD)
    self._font_demi = gui_app.font(FontWeight.SEMI_BOLD)
    self._font_norm = gui_app.font(FontWeight.NORMAL)

  def _read_dest(self) -> dict:
    """BydNavDestStatus JSON, 1s 节流(WebUI/APK 下发的目的地请求结果)。"""
    now = time.monotonic()
    if now >= self._dest_next_read:
      self._dest_next_read = now + 1.0
      raw = ui_state.params.get("BydNavDestStatus")
      if raw != self._dest_raw:
        self._dest_raw = raw
        try:
          parsed = json.loads(raw) if raw else {}
          self._dest = parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
          self._dest = {}
    return self._dest

  def _update_state(self) -> None:
    sm = ui_state.sm
    now = time.monotonic()
    nav = _NavStamp(sm["bydNavInfo"], sm.recv_time["bydNavInfo"] or now) if sm.seen["bydNavInfo"] else None
    noa = sm["noaLaneStatus"] if sm.seen["noaLaneStatus"] else None
    hd = sm["bydHdLocalization"] if sm.seen["bydHdLocalization"] else None
    speed_kmh = float(sm["carState"].vEgo) * 3.6 if sm.seen["carState"] else 0.0
    metric = ui_state.is_metric
    self._view = build_lane_view(nav, noa, now, metric=metric)
    self._card = build_info_card(hd, speed_kmh, self._read_dest(), metric=metric)

  def _render_info_card(self, inner: rl.Rectangle) -> None:
    """左上状态卡(参考其它主机导航 HUD 卡: 车速/经纬度/海拔/航向/定位/车道)。"""
    rows = self._card.rows
    if not rows:
      return
    fs, lh = 22, 27
    card_w = min(max(240.0, inner.width * 0.32), 380.0)
    card_h = lh * len(rows) + 20
    rect = rl.Rectangle(inner.x, inner.y, card_w, card_h)
    rl.draw_rectangle_rounded(rect, 0.06, 8, Colors.CARD_BG)
    x, y = inner.x + 14, inner.y + 10
    for row in rows:
      color = Colors.GOOD if row.emphasis == 1 else (Colors.BAD if row.emphasis == 2 else Colors.WHITE)
      rl.draw_text_ex(self._font_norm, row.label, rl.Vector2(x, y), fs, 0, Colors.GREY)
      sz = measure_text_cached(self._font_norm, row.value, fs)
      rl.draw_text_ex(self._font_demi, row.value, rl.Vector2(x + card_w - 28 - sz.x, y), fs, 0, color)
      y += lh

  def _render(self, rect: rl.Rectangle):
    v = self._view
    rl.draw_rectangle_rounded(rect, 0.04, 12, Colors.PANEL_BG)
    pad = max(16.0, rect.width * 0.04)
    inner = rl.Rectangle(rect.x + pad, rect.y + pad, rect.width - 2 * pad, rect.height - 2 * pad)

    # -- 顶部: 状态卡(左) + 转向动作/距离(中) + 目的地(右上) --------------------
    self._render_info_card(inner)
    dest_w = 0.0
    if self._card.dest_text:
      dest_w = measure_text_cached(self._font_demi, self._card.dest_text, 26).x
      rl.draw_text_ex(self._font_demi, self._card.dest_text,
                      rl.Vector2(inner.x + inner.width - dest_w, inner.y), 26, 0, Colors.AMBER)
    if v.route_text:
      # 多路线状态(选路在车机操作): 目的地行正下方, 右对齐
      rsz = measure_text_cached(self._font_norm, v.route_text, 24)
      rl.draw_text_ex(self._font_norm, v.route_text,
                      rl.Vector2(inner.x + inner.width - rsz.x, inner.y + 34), 24, 0, Colors.GREY)
      dest_w = max(dest_w, rsz.x)
    card_right = inner.x + min(max(240.0, inner.width * 0.32), 380.0) + 16
    right_limit = inner.x + inner.width - (dest_w + 24 if dest_w else 0)
    y = inner.y
    if v.guide_text:
      size = min(inner.width * 0.09, 64)
      gsz = measure_text_cached(self._font_bold, v.guide_text, size)
      gx = card_right + (right_limit - card_right - gsz.x) / 2
      gx = max(card_right, min(gx, right_limit - gsz.x)) if right_limit - gsz.x > card_right else card_right
      rl.draw_text_ex(self._font_bold, v.guide_text, rl.Vector2(gx, y), size, 0, Colors.WHITE)
      if v.dist_text:
        dsz = measure_text_cached(self._font_demi, v.dist_text, size)
        rl.draw_text_ex(self._font_demi, v.dist_text,
                        rl.Vector2(max(card_right, gx + (gsz.x - dsz.x) / 2), y + size + 4), size, 0, Colors.AMBER)
      y += size + 12
    if v.road_class_text:
      rl.draw_text_ex(self._font_norm, v.road_class_text, rl.Vector2(card_right, y), 30, 0, Colors.GREY)
      y += 40

    # -- 中部: 车道条 ------------------------------------------------------------
    if v.lanes:
      n = len(v.lanes)
      gap = min(12.0, inner.width * 0.01)
      lane_w = max(20.0, (inner.width - gap * (n - 1)) / n)
      lane_h = max(90.0, min(inner.height * 0.55, lane_w * 2.0))
      lane_y = inner.y + (inner.height - lane_h) / 2
      for i, cell in enumerate(v.lanes):
        lr = rl.Rectangle(inner.x + i * (lane_w + gap), lane_y, lane_w, lane_h)
        fill = Colors.LANE_RESTRICTED if cell.restricted else (Colors.LANE_RECOMMENDED if cell.recommended else Colors.LANE_BG)
        rl.draw_rectangle_rounded(lr, 0.12, 8, fill)
        is_ego = v.ego_lane == i and v.ego_lane >= 0
        if v.target_lane == i:
          rl.draw_rectangle_rounded_lines_ex(lr, 0.12, 8, 6, Colors.LANE_TARGET)
        if is_ego:
          rl.draw_rectangle_rounded_lines_ex(lr, 0.12, 8, 4, Colors.WHITE)
        self._draw_cell_arrows(lr, cell)
        if is_ego:
          mw = lane_w * 0.4
          rl.draw_rectangle_rounded(rl.Rectangle(lr.x + (lane_w - mw) / 2, lr.y + lr.height - mw * 0.7, mw, mw * 0.5),
                                    0.4, 4, Colors.WHITE)
      if v.attention_dir != 0 and (time.monotonic() * BLINK_HZ) % 1.0 < 0.5:
        side_w = pad * 0.8
        cx = inner.x - side_w if v.attention_dir < 0 else inner.x + inner.width
        self._draw_blink_arrow(cx, lane_y + lane_h / 2, side_w, v.attention_dir)
    else:
      size = min(inner.width * 0.05, 40)
      msg = tr("车道清单未播出") if v.nav_ok else tr("导航数据未接入")
      sz = measure_text_cached(self._font_norm, msg, size)
      rl.draw_text_ex(self._font_norm, msg,
                      rl.Vector2(inner.x + (inner.width - sz.x) / 2, inner.y + inner.height / 2),
                      size, 0, Colors.GREY)

    # -- 底部: 状态 / 拦截原因 --------------------------------------------------
    lines = [ln for ln in (v.block_text if v.blocked else "", v.status_text) if ln]
    line_h = 34
    y2 = inner.y + inner.height - line_h * len(lines)
    for ln in lines:
      color = Colors.AMBER if (v.blocked and ln == v.block_text) or v.status_text == REASON_TEXT["need_proof"] else Colors.WHITE
      rl.draw_text_ex(self._font_demi, ln, rl.Vector2(inner.x, y2), 30, 0, color)
      y2 += line_h
    if v.lanes_to_cross > 1 and not v.blocked:
      rl.draw_text_ex(self._font_norm, tr("需逐道变道, 共跨越") + f" {v.lanes_to_cross} " + tr("条车道"),
                      rl.Vector2(inner.x, inner.y + inner.height - line_h), 26, 0, Colors.GREY)

  def _draw_cell_arrows(self, lr: rl.Rectangle, cell) -> None:
    cx, cy = lr.x + lr.width / 2, lr.y + lr.height / 2
    if cell.restricted:
      rl.draw_text_ex(self._font_demi, tr("公交"), rl.Vector2(cx - lr.width * 0.16, cy - 16), 30, 0, Colors.ARROW)
      return
    if cell.bits == 0:
      rl.draw_line(int(cx - lr.width * 0.16), int(cy), int(cx + lr.width * 0.16), int(cy), Colors.ARROW_DIM)
      return
    kinds = []
    if cell.bits & DIR_UTURN:
      kinds.append("uturn")
    if cell.bits & DIR_LEFT:
      kinds.append("left")
    if cell.bits & DIR_STRAIGHT:
      kinds.append("straight")
    if cell.bits & DIR_RIGHT:
      kinds.append("right")
    n = len(kinds)
    step = lr.width / (n + 1)
    for i, kind in enumerate(kinds):
      self._draw_glyph(lr.x + step * (i + 1), cy, min(step * 0.5, lr.width * 0.3), lr.height * 0.28, kind)

  @staticmethod
  def _draw_triangle(p1, p2, p3, color: rl.Color) -> None:
    # raylib_nb 没有 draw_triangle, 用 fan(points, count, color)
    rl.draw_triangle_fan([rl.Vector2(*p1), rl.Vector2(*p2), rl.Vector2(*p3)], 3, color)

  @staticmethod
  def _draw_arrow_head(x: float, y: float, size: float, d: complex, color: rl.Color = Colors.ARROW) -> None:
    back = d * (size * 0.6)
    perp = complex(-d.imag, d.real) * (size * 0.35)
    tip = complex(x, y) + d * size
    a, b = tip - back + perp, tip - back - perp
    LaneGuidancePanelSP._draw_triangle((tip.real, tip.imag), (a.real, a.imag), (b.real, b.imag), color)

  @staticmethod
  def _draw_glyph(x: float, y: float, w: float, h: float, kind: str, color: rl.Color = Colors.ARROW) -> None:
    lw = 4
    if kind == "straight":
      rl.draw_line_ex(rl.Vector2(x, y + h), rl.Vector2(x, y - h), lw, color)
      LaneGuidancePanelSP._draw_arrow_head(x, y - h, h * 0.5, complex(0, -1), color)
    elif kind == "left":
      rl.draw_line_ex(rl.Vector2(x + w, y + h), rl.Vector2(x + w, y - h), lw, color)
      rl.draw_line_ex(rl.Vector2(x + w, y - h), rl.Vector2(x - w * 0.2, y - h), lw, color)
      LaneGuidancePanelSP._draw_arrow_head(x - w * 0.2, y - h, h * 0.45, complex(-1, 0), color)
    elif kind == "right":
      rl.draw_line_ex(rl.Vector2(x - w, y + h), rl.Vector2(x - w, y - h), lw, color)
      rl.draw_line_ex(rl.Vector2(x - w, y - h), rl.Vector2(x + w * 0.2, y - h), lw, color)
      LaneGuidancePanelSP._draw_arrow_head(x + w * 0.2, y - h, h * 0.45, complex(1, 0), color)
    elif kind == "uturn":
      r = w * 0.7
      # raylib_nb 无 draw_ring_v(线状弧), 用窄环扇代替(屏幕上 180°..360° 即上半圆)
      rl.draw_ring(rl.Vector2(x, y - h * 0.2), r * 0.6, r, 180, 360, 16, color)
      LaneGuidancePanelSP._draw_arrow_head(x - r, y - h * 0.2, h * 0.4, complex(0, 1), color)

  @staticmethod
  def _draw_blink_arrow(cx: float, cy: float, size: float, direction: int) -> None:
    d = complex(-1, 0) if direction < 0 else complex(1, 0)
    tip = complex(cx, cy) + d * size
    back = d * (size * 0.5)
    perp = complex(0, 1) * (size * 0.8)
    a, b = complex(cx, cy) - back + perp, complex(cx, cy) - back - perp
    LaneGuidancePanelSP._draw_triangle((tip.real, tip.imag), (a.real, a.imag), (b.real, b.imag), Colors.AMBER)
