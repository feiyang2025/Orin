"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from __future__ import annotations

import json

from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.list_view import button_item
from openpilot.system.ui.widgets.scroller_tici import Scroller
from openpilot.system.ui.sunnypilot.widgets.list_view import multiple_button_item_sp, toggle_item_sp


class MapLayout(Widget):
  """地图设置: 显示模式 / 高精数据源开关 / 目的地请求状态.

  替代原先的离线 OSM 下载页(mapd): 本车直接使用车机本地高精数据源, 无需在线地图.
  数据桥见 sunnypilot/mapd/byd/bridge.py."""

  def __init__(self):
    super().__init__()

    self._map_display_item = multiple_button_item_sp(
      title=tr("地图显示模式"),
      description=tr("导航地图在屏幕上的显示方式:\n"
                     "不显示: 关闭地图渲染, 保持原有界面.\n"
                     "分屏显示: 一半 op 界面, 一半地图.\n"
                     "独立显示: 单独的地图页面."),
      buttons=[tr("不显示"), tr("分屏显示"), tr("独立显示")],
      param="MapDisplayMode",
    )

    # BydHdMapEnable is registered INT and ToggleSP.param would write a bool, so the
    # switch is read/written by hand (int), same as the IMU INT params.
    self._hd_map_toggle = toggle_item_sp(
      title=tr("启用高精地图"),
      description=tr("使用车机本地高精数据源: 导航限速、车道引导与高精定位.\n"
                     "关闭后限速回退到在线 OSM 地图链路."),
      initial_state=self._hd_map_enabled(),
      callback=self._on_hd_map_toggle,
    )

    # Read-only destination feedback (BydNavDestStatus from the bridge); the request
    # itself is sent from the WebUI/APK (/api/destination).
    self._nav_dest_item = button_item(
      title=tr("目的地请求状态"),
      button_text="",
      description=self._nav_dest_status_text,
    )

    self.items = [self._map_display_item, self._hd_map_toggle, self._nav_dest_item]
    self._scroller = Scroller(self.items, line_separator=True, spacing=0)

  @staticmethod
  def _hd_map_enabled() -> bool:
    raw = ui_state.params.get("BydHdMapEnable", return_default=True)
    try:
      return int(raw) != 0 if raw is not None else True
    except (TypeError, ValueError):
      return True

  @staticmethod
  def _on_hd_map_toggle(enabled: bool):
    # INT param: this repo's Params type-checks strictly, put int not bool.
    ui_state.params.put("BydHdMapEnable", 1 if enabled else 0)

  @staticmethod
  def _nav_dest_status_text() -> str:
    """Humanize the destination-request status JSON (description callable re-reads per render)."""
    raw = ui_state.params.get("BydNavDestStatus")
    if not raw:
      return tr("尚未发送过目的地请求 (可在 WebUI/APK 中设置目的地)")
    try:
      status = json.loads(raw)
    except (ValueError, TypeError):
      return tr("状态数据无法解析")
    state = str(status.get("state", ""))
    texts = {
      "sent": tr("已发送到车机导航, 等待算路结果"),
      "disabled": tr("高精地图已关闭, 请求未发送"),
      "error": tr("请求无效: ") + str(status.get("detail", "")),
      "timeout": tr("地图数据桥未响应"),
    }
    text = texts.get(state, state)
    lat, lon = status.get("lat"), status.get("lon")
    if lat is not None and lon is not None:
      text += f"\n{lat:.6f}, {lon:.6f}"
    return text

  def _update_state(self):
    # Keep the switch honest when it is flipped from the WebUI while this page is open.
    enabled = self._hd_map_enabled()
    toggle = self._hd_map_toggle.action_item.toggle
    if toggle.get_state() != enabled:
      toggle.set_state(enabled)

  def _render(self, rect):
    self._scroller.render(rect)

  def show_event(self):
    self._scroller.show_event()
