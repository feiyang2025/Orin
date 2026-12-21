"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.selfdrive.ui.sunnypilot.layouts.settings.vehicle.brands.base import BrandSettings
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.multilang import tr, tr_noop
from openpilot.system.ui.widgets import DialogResult
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog
from openpilot.system.ui.sunnypilot.widgets.list_view import toggle_item_sp
from opendbc.car.toyota.values import ToyotaFlags


ONROAD_ONLY_DESCRIPTION = tr_noop("Start the vehicle to check vehicle compatibility.")
SNG_HACK_UNAVAILABLE = tr_noop("sunnypilot Longitudinal Control must be available and enabled for your vehicle to use this feature.")
PLATFORM_UNAVAILABLE = tr_noop("This feature is currently not available on this platform.")

DESCRIPTIONS = {
  'enforce_stock_longitudinal': tr_noop(
    'sunnypilot will not take over control of gas and brakes. Factory Toyota longitudinal control will be used.'
  ),
  'stop_and_go_hack': tr_noop(
    tr('sunnypilot will allow some Toyota/Lexus cars to auto resume during stop and go traffic. ') +
    tr('This feature is only applicable to certain models that are able to use longitudinal control. This is an alpha feature. Use at your own risk.')
  ),
  'enhanced_bsm': tr_noop(
    'Enable enhanced blind spot monitoring for TSS2 Toyota vehicles, including Prius.'
  ),
  'auto_brake_hold': tr_noop(
    'Enable automatic brake hold feature for TSS2 hybrid Toyota vehicles.'
  ),
  'tss2_long': tr_noop(
    'Use custom longitudinal tuning for TSS2 Toyota vehicles. Adjusts acceleration and stopping behavior.'
  ),
  'tss2_smooth': tr_noop(
    tr('Enable smoother longitudinal control for TSS2 vehicles. ') +
    tr('Uses a custom speed-dependent integral gain curve for smoother traffic driving.')
  ),
  'drive_mode': tr_noop(
    'Enable drive mode button integration for Toyota vehicles.'
  ),
}


class ToyotaSettings(BrandSettings):
  def __init__(self):
    super().__init__()

    self.enforce_stock_longitudinal = toggle_item_sp(
      lambda: tr("Enforce Factory Longitudinal Control"),
      description=lambda: tr(DESCRIPTIONS["enforce_stock_longitudinal"]),
      initial_state=ui_state.params.get_bool("ToyotaEnforceStockLongitudinal"),
      callback=self._on_enable_enforce_stock_longitudinal,
      enabled=lambda: not ui_state.engaged,
    )

    self.stop_and_go_hack = toggle_item_sp(
      lambda: tr("Stop and Go Hack (Alpha)"),
      description=lambda: tr(DESCRIPTIONS["stop_and_go_hack"]),
      initial_state=ui_state.params.get_bool("ToyotaStopAndGoHack"),
      callback=self._on_enable_stop_and_go_hack,
      enabled=lambda: not ui_state.engaged,
    )

    self.enhanced_bsm = toggle_item_sp(
      lambda: tr("Enhanced Blind Spot Monitoring"),
      description=lambda: tr(DESCRIPTIONS["enhanced_bsm"]),
      param="ToyotaEnhancedBsm",
      callback=lambda state: ui_state.params.put_bool("OnroadCycleRequested", True) if state else None,
    )

    self.auto_brake_hold = toggle_item_sp(
      lambda: tr("Auto Brake Hold"),
      description=lambda: tr(DESCRIPTIONS["auto_brake_hold"]),
      param="ToyotaAutoHold",
      callback=lambda state: ui_state.params.put_bool("OnroadCycleRequested", True) if state else None,
    )

    self.tss2_long = toggle_item_sp(
      lambda: tr("TSS2 Longitudinal Tuning"),
      description=lambda: tr(DESCRIPTIONS["tss2_long"]),
      param="ToyotaTSS2Long",
      callback=lambda state: ui_state.params.put_bool("OnroadCycleRequested", True) if state else None,
    )

    self.tss2_smooth = toggle_item_sp(
      lambda: tr("TSS2 Smooth Longitudinal (Alpha)"),
      description=lambda: tr(DESCRIPTIONS["tss2_smooth"]),
      initial_state=ui_state.params.get_bool("ToyotaTSS2Smooth"),
      callback=self._on_enable_tss2_smooth,
      enabled=lambda: not ui_state.engaged,
    )

    self.drive_mode = toggle_item_sp(
      lambda: tr("Drive Mode Button Integration"),
      description=lambda: tr(DESCRIPTIONS["drive_mode"]),
      param="ToyotaDriveMode",
    )

    self.items = [
      self.enforce_stock_longitudinal,
      self.stop_and_go_hack,
      self.enhanced_bsm,
      self.auto_brake_hold,
      self.tss2_long,
      self.tss2_smooth,
      self.drive_mode,
    ]

  def _on_enable_enforce_stock_longitudinal(self, state: bool):
    if state:
      def confirm_callback(result: int):
        if result == DialogResult.CONFIRM:
          ui_state.params.put_bool("ToyotaEnforceStockLongitudinal", True)
          if ui_state.params.get_bool("AlphaLongitudinalEnabled"):
            ui_state.params.put_bool("AlphaLongitudinalEnabled", False)
          ui_state.params.put_bool("ToyotaStopAndGoHack", False)
          self.stop_and_go_hack.action_item.set_state(False)
          ui_state.params.put_bool("ToyotaTSS2Smooth", False)
          self.tss2_smooth.action_item.set_state(False)
          ui_state.params.put_bool("OnroadCycleRequested", True)
        else:
          self.enforce_stock_longitudinal.action_item.set_state(False)

      content = (f"<h1>{self.enforce_stock_longitudinal.title}</h1><br>" +
                 f"<p>{self.enforce_stock_longitudinal.description}</p>")

      dlg = ConfirmDialog(content, tr("Enable"), rich=True, callback=confirm_callback)
      gui_app.push_widget(dlg)

    else:
      ui_state.params.put_bool("ToyotaEnforceStockLongitudinal", False)
      ui_state.params.put_bool("OnroadCycleRequested", True)

  def _on_enable_tss2_smooth(self, state: bool):
    if state:
      def confirm_callback(result: int):
        if result == DialogResult.CONFIRM:
          ui_state.params.put_bool("ToyotaTSS2Smooth", True)
          ui_state.params.put_bool("OnroadCycleRequested", True)
        else:
          self.tss2_smooth.action_item.set_state(False)

      content = (f"<h1>{self.tss2_smooth.title}</h1><br>" +
                 f"<p>{self.tss2_smooth.description}</p>")

      dlg = ConfirmDialog(content, tr("Enable"), rich=True, callback=confirm_callback)
      gui_app.push_widget(dlg)

    else:
      ui_state.params.put_bool("ToyotaTSS2Smooth", False)
      ui_state.params.put_bool("OnroadCycleRequested", True)

  def _on_enable_stop_and_go_hack(self, state: bool):
    if state:
      def confirm_callback(result: int):
        if result == DialogResult.CONFIRM:
          ui_state.params.put_bool("ToyotaStopAndGoHack", True)
          ui_state.params.put_bool("OnroadCycleRequested", True)
        else:
          self.stop_and_go_hack.action_item.set_state(False)

      content = (f"<h1>{self.stop_and_go_hack.title}</h1><br>" +
                 f"<p>{self.stop_and_go_hack.description}</p>")

      dlg = ConfirmDialog(content, tr("Enable"), rich=True, callback=confirm_callback)
      gui_app.push_widget(dlg)

    else:
      ui_state.params.put_bool("ToyotaStopAndGoHack", False)
      ui_state.params.put_bool("OnroadCycleRequested", True)

  def update_settings(self):
    if ui_state.CP is not None:
      longitudinal = ui_state.CP.openpilotLongitudinalControl
      enforce_stock = self.enforce_stock_longitudinal.action_item.get_state()

      if longitudinal and not enforce_stock:
        self.stop_and_go_hack.action_item.set_enabled(not ui_state.engaged)
        new_desc = tr(DESCRIPTIONS["stop_and_go_hack"])
        show_desc = False
      else:
        self.stop_and_go_hack.action_item.set_enabled(False)
        self.stop_and_go_hack.action_item.set_state(False)
        new_desc = "<b>" + tr(SNG_HACK_UNAVAILABLE) + "</b>\n\n" + tr(DESCRIPTIONS["stop_and_go_hack"])
        show_desc = True

      if self.stop_and_go_hack.description != new_desc:
        self.stop_and_go_hack.set_description(new_desc)
        if show_desc:
          self.stop_and_go_hack.show_description(True)

      tss2 = bool(ui_state.CP.flags & ToyotaFlags.TSS2)
      if longitudinal and not enforce_stock and tss2:
        self.tss2_smooth.action_item.set_enabled(not ui_state.engaged)
        new_desc = tr(DESCRIPTIONS["tss2_smooth"])
        show_desc = False
      else:
        self.tss2_smooth.action_item.set_enabled(False)
        self.tss2_smooth.action_item.set_state(False)
        unavailable = SNG_HACK_UNAVAILABLE if tss2 else PLATFORM_UNAVAILABLE
        new_desc = "<b>" + tr(unavailable) + "</b>\n\n" + tr(DESCRIPTIONS["tss2_smooth"])
        show_desc = True

      if self.tss2_smooth.description != new_desc:
        self.tss2_smooth.set_description(new_desc)
        if show_desc:
          self.tss2_smooth.show_description(True)
    else:
      self.stop_and_go_hack.action_item.set_enabled(False)
      new_desc = "<b>" + tr(ONROAD_ONLY_DESCRIPTION) + "</b>\n\n" + tr(DESCRIPTIONS["stop_and_go_hack"])
      if self.stop_and_go_hack.description != new_desc:
        self.stop_and_go_hack.set_description(new_desc)
        self.stop_and_go_hack.show_description(True)

      self.tss2_smooth.action_item.set_enabled(False)
      new_desc = "<b>" + tr(ONROAD_ONLY_DESCRIPTION) + "</b>\n\n" + tr(DESCRIPTIONS["tss2_smooth"])
      if self.tss2_smooth.description != new_desc:
        self.tss2_smooth.set_description(new_desc)
        self.tss2_smooth.show_description(True)
