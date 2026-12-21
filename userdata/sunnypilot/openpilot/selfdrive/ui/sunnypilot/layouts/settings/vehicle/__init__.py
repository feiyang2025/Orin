"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.widgets import DialogResult
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.list_view import ButtonAction, button_item
from openpilot.system.ui.widgets.scroller_tici import Scroller
from openpilot.system.ui.sunnypilot.widgets.list_view import ListItemSP, multiple_button_item_sp

from openpilot.selfdrive.ui.sunnypilot.layouts.settings.vehicle.brands.factory import BrandSettingsFactory
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.vehicle.platform_selector import PlatformSelector, LegendWidget
from openpilot.selfdrive.ui.ui_state import ui_state


class VehicleLayout(Widget):
  def __init__(self):
    super().__init__()
    self._brand_settings = None
    self._brand_items = []
    self._current_brand = None
    self._platform_selector = PlatformSelector(self._update_brand_settings)

    self._vehicle_item = ListItemSP(title=self._platform_selector.text, action_item=ButtonAction(text=tr("SELECT")),
                                    callback=self._platform_selector._on_clicked)
    self._vehicle_item.title_color = self._platform_selector.color
    self._legend_widget = LegendWidget(self._platform_selector)

    self._imu_calib_item = multiple_button_item_sp(
      title=tr("IMU 标定模式"),
      description=tr("BYD 内置 IMU 安装标定模式:\n"
                     "自动标定: 每次会话在线重新标定 (若在行驶中或斜坡上启动, 可能捕获错误的矩阵).\n"
                     "手动标定: 只标定一次, 之后只要有已保存的矩阵就直接沿用, 永不更新.\n"
                     "禁用标定: 直接发布原始传感器数据, 不进行任何标定."),
      buttons=[tr("自动标定"), tr("手动标定"), tr("禁用标定")],
      param="InstallationCalibMode",
    )

    self._imu_reset_item = button_item(
      title=tr("IMU 重新标定"),
      button_text=tr("重置"),
      description=tr("清除已保存的 IMU 安装矩阵并重新进行标定。"
                     "在重新安装陀螺仪传感器后使用此选项。\n"
                     "清除后重力基准也会一并删除，因此需要重新确认一次水平路面。"),
      callback=self._on_imu_reset_clicked,
    )
    self._imu_reset_item.set_visible(False)

    # Live status of the installation-matrix calibration, written by byd_sensor_bridge
    # (InstallationCalib state machine, same enum as the reference ch347t.cc). The description is a
    # callable so it re-reads the param on every render instead of needing a poller.
    self._imu_status_item = button_item(
      title=tr("IMU 标定状态"),
      button_text="",
      description=self._imu_status_text,
    )

    # Only appears while there is a corroborated flat-ground up vector waiting to be stored (state 4).
    # It has to be a button because nothing automatic can stand in for the driver: an accelerometer at
    # rest reads the world vertical on a 2% grade just as convincingly as on level ground, and the
    # reference is write-once, so a slope capture would be this car's yardstick for good. Confirms once,
    # then the reference anchors everything on its own and this row never comes back.
    self._imu_confirm_item = button_item(
      title=tr("确认水平路面"),
      button_text=tr("确认"),
      description=tr("重力基准只在车辆静止于**水平路面**时可信 —— 加速度计在 2% 坡上停车读数"
                     "和在平路上完全一样，无法自动区分。\n"
                     "确认后该基准会被永久保存；之后所有标定都以它为准，不再需要确认。"),
      callback=self._on_imu_confirm_clicked,
    )
    self._imu_confirm_item.set_visible(False)

    self.items = [self._vehicle_item, self._legend_widget, self._imu_calib_item, self._imu_confirm_item,
                  self._imu_reset_item, self._imu_status_item]
    self._scroller = Scroller(self.items, line_separator=True, spacing=0)

  def _on_imu_confirm_clicked(self):
    # The bridge consumes this itself, including when the car is moving - a tap made at speed must
    # not be silently held and applied at some later stop. (INT param: put int, this repo's Params
    # type-checks strictly.)
    ui_state.params.put("InstallationCalibConfirmUp", 1)

  def _imu_status_text(self) -> str:
    """What the IMU installation matrix is doing. Mirrors ImuCalib.STATE_* in byd_sensor_bridge."""
    # 0 ready, 1 first time, 2 recalibrating, 3 disabled, 4 waiting for driver confirmation.
    # Anything else means the bridge has not published yet, which is normal for the first moments
    # after boot.
    state = int(ui_state.params.get("ImuCalibState", return_default=True))
    texts = {
      0: tr("已就绪"),
      1: tr("正在标定 (本车首次，需要直线行驶并轻加速)"),
      2: tr("正在重新标定 (需要直线行驶并轻加速)"),
      3: tr("标定已禁用 (发布原始数据)"),
      4: tr("等待确认：已捕获平地重力候选，请确认路面水平"),
    }
    return texts.get(state, tr("等待标定进程上报…"))

  @staticmethod
  def get_brand():
    if bundle := ui_state.params.get("CarPlatformBundle"):
      return bundle.get("brand", "")
    elif ui_state.CP is not None and ui_state.CP.carFingerprint != "MOCK":
      return ui_state.CP.brand
    return ""

  def _update_brand_settings(self):
    self._vehicle_item._title = self._platform_selector.text
    self._vehicle_item.title_color = self._platform_selector.color
    vehicle_text = tr("REMOVE") if ui_state.params.get("CarPlatformBundle") else tr("SELECT")
    self._vehicle_item.action_item.set_text(vehicle_text)

    brand = self.get_brand()
    if brand != self._current_brand:
      self._current_brand = brand
      self._brand_settings = BrandSettingsFactory.create_brand_settings(brand)
      self._brand_items = self._brand_settings.items if self._brand_settings else []

      self.items = [self._vehicle_item, self._legend_widget, self._imu_calib_item, self._imu_confirm_item,
                    self._imu_reset_item, self._imu_status_item] + self._brand_items
      self._scroller = Scroller(self.items, line_separator=True, spacing=0)

  @staticmethod
  def get_calib_mode():
    return int(ui_state.params.get("InstallationCalibMode", return_default=True))

  def _on_imu_reset_clicked(self):
    def on_confirm(result):
      if result == DialogResult.CONFIRM:
        ui_state.params.put("InstallationCalibrationReset", 1)

    dialog = ConfirmDialog(
      tr("确认要清除已保存的 IMU 安装矩阵并重新标定吗？\n"
         "重新安装陀螺仪传感器后请使用此功能。\n"
         "清除后需要在静止 + 直线加速条件下行驶, 才能重新生成安装矩阵。"),
      tr("重新标定"), tr("取消"), rich=False, callback=on_confirm)
    gui_app.push_widget(dialog)

  def _has_fingerprint(self) -> bool:
    """The bridge keys the matrix and the gravity reference by carFingerprint, and its delete path is
    a no-op without one (remove_entry returns the document untouched). Before carParams arrives - which
    is the normal state with no CAN - there is nothing it could delete, so do not offer the button."""
    cp = ui_state.CP
    return cp is not None and cp.carFingerprint not in ("", "MOCK")

  def _update_state(self):
    self._update_brand_settings()
    if self._brand_settings:
      self._brand_settings.update_settings()
    self._platform_selector.refresh()
    state = int(ui_state.params.get("ImuCalibState", return_default=True))
    self._imu_confirm_item.set_visible(state == 4)
    self._imu_reset_item.set_visible(self.get_calib_mode() == 1 and self._has_fingerprint())

  def _render(self, rect):
    self._scroller.render(rect)

  def show_event(self):
    self._scroller.show_event()
