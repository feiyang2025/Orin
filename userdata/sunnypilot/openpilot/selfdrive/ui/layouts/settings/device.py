import os
import math

from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.selfdrive.locationd.learned_params_store import (
  STORE_VERSION as VERSION, LearnedParamsStore, car_fingerprint, legacy_calib_entry, legacy_delay_entry, legacy_torque_entry,
)
from openpilot.selfdrive.ui.onroad.cabin_camera_dialog import CabinCameraDialog
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.selfdrive.ui.layouts.training_guide import TrainingGuide
from openpilot.selfdrive.ui.widgets.pairing_dialog import PairingDialog
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.multilang import multilang, tr, tr_noop
from openpilot.system.ui.widgets import Widget, DialogResult
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog, alert_dialog
from openpilot.system.ui.widgets.html_render import HtmlModal
from openpilot.system.ui.widgets.list_view import text_item, button_item, dual_button_item
from openpilot.system.ui.widgets.option_dialog import MultiOptionDialog
from openpilot.system.ui.widgets.scroller_tici import Scroller

if gui_app.sunnypilot_ui():
  from openpilot.system.ui.sunnypilot.widgets.list_view import button_item_sp as button_item

def _torque_cal_perc(num_points: int) -> int:
  """Recreates torqued's calPerc from a stored point count.

  torqued computes it as the average of two saturating fractions: total points vs MIN_POINTS_TOTAL,
  and the *worst* individual bucket vs its MIN_BUCKET_POINTS. Only the total is recoverable from
  the cache (the per-bucket split is not persisted), so this reports the total-driven term and
  therefore never overstates progress.
  """
  from openpilot.selfdrive.locationd.torqued import MIN_POINTS_TOTAL
  return int(min(num_points / MIN_POINTS_TOTAL * 100, 100))


def _current_lag_perc(valid_blocks: int, idx: int) -> int:
  """Steering-lag learning progress, 0-100, from lagd's stored (valid_blocks, idx) pair.

  ``idx`` is the cursor *within* the block currently being filled. It has to be counted: a car with
  0 completed blocks but 99 samples in the next one has made real progress, and dropping it made this
  page report 0% where the learner reported 19%.
  """
  from openpilot.selfdrive.locationd.lagd import BLOCK_NUM_NEEDED, BLOCK_SIZE
  return min(100 * (valid_blocks * BLOCK_SIZE + idx) // (BLOCK_NUM_NEEDED * BLOCK_SIZE), 100)


# Description constants
DESCRIPTIONS = {
  'pair_device': tr_noop("Pair your device with comma connect (connect.comma.ai) and claim your comma prime offer."),
  'driver_camera': tr_noop("Preview the driver facing camera to ensure that driver monitoring has good visibility. (vehicle must be off)"),
  'reset_calibration': tr_noop("sunnypilot requires the device to be mounted within 4° left or right and within 5° up or 9° down."),
  'review_guide': tr_noop("Review the rules, features, and limitations of sunnypilot"),
}


class DeviceLayout(Widget):
  def __init__(self):
    super().__init__()

    self._params = Params()
    self._select_language_dialog: MultiOptionDialog | None = None
    self._fcc_dialog: HtmlModal | None = None
    self._training_guide: TrainingGuide | None = None

    items = self._initialize_items()
    self._scroller = Scroller(items, line_separator=True, spacing=0)

    ui_state.add_offroad_transition_callback(self._offroad_transition)

  def _initialize_items(self):
    self._pair_device_btn = button_item(lambda: tr("Pair Device"), lambda: tr("PAIR"), lambda: tr(DESCRIPTIONS['pair_device']),
                                        callback=lambda: gui_app.push_widget(PairingDialog()))
    self._pair_device_btn.set_visible(lambda: not ui_state.prime_state.is_paired())

    self._reset_calib_btn = button_item(lambda: tr("Reset Calibration"), lambda: tr("RESET"), lambda: tr(DESCRIPTIONS['reset_calibration']),
                                        callback=self._reset_calibration_prompt)
    self._reset_calib_btn.set_description_opened_callback(self._update_calib_description)

    self._power_off_btn = dual_button_item(lambda: tr("Reboot"), lambda: tr("Power Off"),
                                           left_callback=self._reboot_prompt, right_callback=self._power_off_prompt)

    items = [
      text_item(lambda: tr("Dongle ID"), self._params.get("DongleId") or (lambda: tr("N/A"))),
      text_item(lambda: tr("Serial"), self._params.get("HardwareSerial") or (lambda: tr("N/A"))),
      self._pair_device_btn,
      button_item(lambda: tr("Driver Camera"), lambda: tr("PREVIEW"), lambda: tr(DESCRIPTIONS['driver_camera']),
                  callback=lambda: gui_app.push_widget(CabinCameraDialog()), enabled=ui_state.is_offroad),
      self._reset_calib_btn,
      button_item(lambda: tr("Review Training Guide"), lambda: tr("REVIEW"), lambda: tr(DESCRIPTIONS['review_guide']),
                  self._on_review_training_guide, enabled=ui_state.is_offroad),
      button_item(lambda: tr("Regulatory"), lambda: tr("VIEW"), callback=self._on_regulatory, enabled=ui_state.is_offroad),
      button_item(lambda: tr("Change Language"), lambda: tr("CHANGE"), callback=self._show_language_dialog),
      self._power_off_btn,
    ]
    return items

  def _offroad_transition(self):
    self._power_off_btn.action_item.right_button.set_visible(ui_state.is_offroad())

  def show_event(self):
    super().show_event()
    self._scroller.show_event()

  def _render(self, rect):
    self._scroller.render(rect)

  def _show_language_dialog(self):
    def handle_language_selection(result: DialogResult):
      if result == DialogResult.CONFIRM and self._select_language_dialog:
        selected_language = multilang.languages[self._select_language_dialog.selection]
        multilang.change_language(selected_language)
        self._update_calib_description()
      self._select_language_dialog = None

    self._select_language_dialog = MultiOptionDialog(tr("Select a language"), multilang.languages, multilang.codes[multilang.language],
                                                     option_font_weight=FontWeight.UNIFONT, callback=handle_language_selection)
    gui_app.push_widget(self._select_language_dialog)

  def _current_fingerprint(self):
    return car_fingerprint(self._params)

  def _reset_calibration_prompt(self):
    if ui_state.engaged:
      gui_app.push_widget(alert_dialog(tr("Disengage to Reset Calibration")))
      return

    def reset_calibration(result: DialogResult):
      # Check engaged again in case it changed while the dialog was open
      if ui_state.engaged or result != DialogResult.CONFIRM:
        return

      # The extrinsics and the learner caches are namespaced per vehicle, so reset only this car
      # instead of throwing away every other vehicle's progress. Without a known fingerprint there
      # is nothing better than dropping the whole document.
      fingerprint = self._current_fingerprint()
      for key, decoder in (("CalibrationParams", legacy_calib_entry), ("LiveTorqueParameters", legacy_torque_entry),
                           ("LiveDelay", legacy_delay_entry), ("LiveParametersV2", None)):
        store = LearnedParamsStore(key, legacy_decoder=decoder)
        store.clear(fingerprint) if fingerprint else store.clear()
      self._params.put_bool("OnroadCycleRequested", True, block=True)
      self._update_calib_description()

    dialog = ConfirmDialog(tr("Are you sure you want to reset calibration?"), tr("Reset"), callback=reset_calibration)
    gui_app.push_widget(dialog)

  def _update_calib_description(self):
    desc = tr(DESCRIPTIONS['reset_calibration'])

    # The extrinsics and live-learner progress all live in per-carFingerprint JSON documents (see
    # learned_params_store.py). Read them through the same store the writers use so this page can
    # never disagree with calibrationd/torqued/lagd, and so a legacy flat-capnp cache that has not
    # been rewritten yet keeps working through its decoder.
    fingerprint = self._current_fingerprint()

    calib_store = LearnedParamsStore("CalibrationParams", legacy_decoder=legacy_calib_entry)
    calib_entry = calib_store.load(fingerprint, VERSION) if fingerprint else None
    if calib_entry is not None and calib_entry.get("calStatus") != "uncalibrated":
      rpy = calib_entry.get("rpy") or []
      if len(rpy) == 3:
        pitch = math.degrees(rpy[1])
        yaw = math.degrees(rpy[2])
        desc += tr(" Your device is pointed {:.1f}° {} and {:.1f}° {}.").format(abs(pitch), tr("down") if pitch > 0 else tr("up"),
                                                                                abs(yaw), tr("left") if yaw > 0 else tr("right"))

    store = LearnedParamsStore("LiveDelay", legacy_decoder=legacy_delay_entry)
    lag_entry = store.load(fingerprint, VERSION) if fingerprint else None
    lag_perc = 0
    if lag_entry is not None:
      lag_perc = _current_lag_perc(int(lag_entry.get("blocks", 0)), int(lag_entry.get("idx", 0)))
    if lag_perc < 100:
      desc += tr("<br><br>Steering lag calibration is {}% complete.").format(lag_perc)
    else:
      desc += tr("<br><br>Steering lag calibration is complete.")

    torque_store = LearnedParamsStore("LiveTorqueParameters", legacy_decoder=legacy_torque_entry)
    torque_entry = torque_store.load(fingerprint, VERSION) if fingerprint else None
    # don't add for non-torque cars
    if torque_entry is not None and torque_entry.get("useParams", True):
      torque_perc = _torque_cal_perc(len(torque_entry.get("points") or []))
      if torque_perc < 100:
        desc += tr(" Steering torque response calibration is {}% complete.").format(torque_perc)
      else:
        desc += tr(" Steering torque response calibration is complete.")

    desc += "<br><br>"
    desc += (tr("sunnypilot is continuously calibrating, resetting is rarely required. ") +
               tr("Resetting calibration will restart sunnypilot if the car is powered on."))

    self._reset_calib_btn.set_description(desc)

  def _reboot_prompt(self):
    if ui_state.engaged:
      gui_app.push_widget(alert_dialog(tr("Disengage to Reboot")))
      return

    def perform_reboot(result: DialogResult):
      if not ui_state.engaged and result == DialogResult.CONFIRM:
        self._params.put_bool("DoReboot", True)

    dialog = ConfirmDialog(tr("Are you sure you want to reboot?"), tr("Reboot"), callback=perform_reboot)
    gui_app.push_widget(dialog)

  def _power_off_prompt(self):
    if ui_state.engaged:
      gui_app.push_widget(alert_dialog(tr("Disengage to Power Off")))
      return

    def perform_power_off(result: DialogResult):
      if not ui_state.engaged and result == DialogResult.CONFIRM:
        self._params.put_bool("DoShutdown", True)

    dialog = ConfirmDialog(tr("Are you sure you want to power off?"), tr("Power Off"), callback=perform_power_off)
    gui_app.push_widget(dialog)

  def _on_regulatory(self):
    if not self._fcc_dialog:
      self._fcc_dialog = HtmlModal(os.path.join(BASEDIR, "openpilot/selfdrive/assets/offroad/fcc.html"))
    gui_app.push_widget(self._fcc_dialog)

  def _on_review_training_guide(self):
    if not self._training_guide:
      self._training_guide = TrainingGuide()
    gui_app.push_widget(self._training_guide)
