"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from collections.abc import Callable

import raylib_nb as rl
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.sunnypilot.widgets import get_highlighted_description
from openpilot.system.ui.sunnypilot.widgets.list_view import multiple_button_item_sp, option_item_sp
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.network import NavButton
from openpilot.system.ui.widgets.scroller_tici import Scroller

# TrafficLightDetectMode values come straight from CarrotPilot, so a backup
# restored from a Carrot build keeps its meaning. Only Off disables the YOLO
# road model; both non-zero modes run detection and chime on light changes.
TRAFFIC_LIGHT_MODE_BUTTONS = [tr("Off"), tr("Warning"), tr("Brake")]

TRAFFIC_LIGHT_MODE_DESCRIPTIONS = [
  tr("Off: Disables YOLO traffic-light detection."),
  tr("Warning: Detect red/yellow/green lights and chime when the light changes."),
  tr("Brake: Same detection as Warning. Automatic stopping is not implemented in this build, so it only alerts."),
]


class TrafficLightSettingsLayout(Widget):
  def __init__(self, back_btn_callback: Callable):
    super().__init__()

    self._back_button = NavButton(tr("Back"))
    self._back_button.set_click_callback(back_btn_callback)

    items = self._initialize_items()
    self._scroller = Scroller(items, line_separator=False, spacing=0)

  def _initialize_items(self):
    self._traffic_light_mode = multiple_button_item_sp(
      title=lambda: tr("Traffic Light Detection"),
      description=self._get_mode_description,
      buttons=TRAFFIC_LIGHT_MODE_BUTTONS,
      param="TrafficLightDetectMode",
      button_width=240,
    )

    self._traffic_light_skip = option_item_sp(
      title=lambda: tr("Detection Frame Skip"),
      param="TrafficLightSkip",
      min_value=1,
      max_value=60,
      description=lambda: (tr("Run detection every N frames: 1 = full frame rate (20 fps), 19 ~ 1 Hz. ") +
                             tr("Higher values save CPU.")),
      value_change_step=1,
    )

    return [
      self._traffic_light_mode,
      self._traffic_light_skip,
    ]

  @staticmethod
  def _get_mode_description():
    return get_highlighted_description(ui_state.params, "TrafficLightDetectMode", TRAFFIC_LIGHT_MODE_DESCRIPTIONS)

  def _render(self, rect):
    self._back_button.set_position(self._rect.x, self._rect.y + 20)
    self._back_button.render()

    content_rect = rl.Rectangle(rect.x, rect.y + self._back_button.rect.height + 40, rect.width,
                               rect.height - self._back_button.rect.height - 40)
    self._scroller.render(content_rect)

  def show_event(self):
    self._scroller.show_event()
