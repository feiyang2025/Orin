"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import datetime
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from openpilot.common.basedir import BASEDIR
from openpilot.common.transformations.camera import read_intrinsics_fl, write_intrinsics
from openpilot.selfdrive.locationd.learned_params_store import (
  LearnedParamsStore, car_fingerprint, legacy_calib_entry,
)
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.selfdrive.ui.layouts.settings.developer import DeveloperLayout
from openpilot.common.hardware import PC
from openpilot.common.hardware.hw import Paths
from openpilot.system.ui.lib.application import gui_app
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.widgets import DialogResult
from openpilot.system.ui.widgets.confirm_dialog import ConfirmDialog
from openpilot.system.ui.widgets.list_view import button_item

from openpilot.system.ui.sunnypilot.widgets.html_render import HtmlModalSP
from openpilot.system.ui.sunnypilot.widgets.list_view import toggle_item_sp

PREBUILT_PATH = os.path.join(Paths.comma_home(), "prebuilt") if PC else "/data/openpilot/prebuilt"

# Camera intrinsic calibration defaults (fl @ 1920x1080), used only to show the
# "current" value in the UI before any calibration has been applied.
FCAM_DEFAULT_FL = 2520
ECAM_DEFAULT_FL = 670

FCAM_CALIB_DESC = (tr("Analyze radar-vision lead distance, lane width, and IMU-model curvature ") +
                   tr("to verify the telephoto (narrow road) camera intrinsic calibration. ") +
                   tr("Requires recent drive logs."))


def find_op_dir() -> str:
  if os.path.isdir("/data/openpilot/tools/calib"):
    return "/data/openpilot"
  # Walk up from BASEDIR looking for the project root containing tools/calib
  for start in (os.path.abspath(BASEDIR), os.path.abspath(os.path.join(BASEDIR, "openpilot"))):
    d = start
    while True:
      if os.path.isdir(os.path.join(d, "tools", "calib")):
        return d
      parent = os.path.dirname(d)
      if parent == d:
        break
      d = parent
  return BASEDIR


def find_python(op_dir: str) -> str:
  for cand in (os.path.join(op_dir, ".venv", "bin", "python3"),
               os.path.join(op_dir, "..", ".venv", "bin", "python3"),
               os.path.join(op_dir, "..", "..", ".venv", "bin", "python3")):
    if os.path.isfile(cand):
      return cand
  return sys.executable


def get_calib_script(op_dir: str, name: str = "self_calibrator.py") -> str:
  return os.path.join(op_dir, "tools", "calib", name)


class _CalibProc:
  """Runs a calibration subprocess in the background, streaming output lines to a queue."""

  def __init__(self, cmd: list[str]):
    self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    self.q: queue.Queue[str] = queue.Queue()
    self.finished = threading.Event()
    self.exit_code: int | None = None
    threading.Thread(target=self._reader, daemon=True).start()

  def _reader(self):
    for line in self.proc.stdout:
      self.q.put(line.rstrip())
    self.exit_code = self.proc.wait()
    self.finished.set()

  def poll(self) -> list[str]:
    lines = []
    while not self.q.empty():
      try:
        lines.append(self.q.get_nowait())
      except queue.Empty:
        break
    return lines

  @property
  def is_running(self) -> bool:
    return not self.finished.is_set()

  def terminate(self):
    if self.proc.poll() is None:
      self.proc.terminate()


class DeveloperLayoutSP(DeveloperLayout):
  def __init__(self):
    super().__init__()
    self.error_log_path = os.path.join(Paths.crash_log_root(), "error.log")
    self._is_release_branch: bool = self._is_release or ui_state.params.get_bool("IsReleaseSpBranch")
    self._is_development_branch: bool = ui_state.params.get_bool("IsTestedBranch") or ui_state.params.get_bool("IsDevelopmentBranch")

    # Calibration subprocess state
    self._calib_proc: _CalibProc | None = None
    self._fcam_live_proc: _CalibProc | None = None
    self._wide_daemon: _CalibProc | None = None
    self._fcam_calib_btn_text = tr("RUN")
    self._calib_reset_at: float = 0.0
    self._apply_pending = False

    self._initialize_items()

    for item in self.items:
      self._scroller.add_widget(item)

  def _initialize_items(self):
    self.show_advanced_controls = toggle_item_sp(tr("Show Advanced Controls"),
                                                 (tr("Toggle visibility of advanced sunnypilot controls.<br>This only changes the visibility of the toggles; ") +
                                                    tr("it does not change the actual enabled/disabled state.")), param="ShowAdvancedControls")

    self.enable_github_runner_toggle = toggle_item_sp(tr("GitHub Runner Service"), tr("Enables or disables the GitHub runner service."),
                                                      param="EnableGithubRunner")

    self.enable_copyparty_toggle = toggle_item_sp(tr("copyparty Service"),
                                                  (tr("copyparty is a very capable file server, you can use it to download your routes, view your logs ") +
                                                     tr("and even make some edits on some files from your browser. ") +
                                                     tr("Requires you to connect to your comma locally via its IP address.")), param="EnableCopyparty")

    self.prebuilt_toggle = toggle_item_sp(tr("Quickboot Mode"), "", param="QuickBootToggle", callback=self._on_prebuilt_toggled)

    self.panda_flash_toggle = toggle_item_sp(tr("Flash Panda"), tr("When disabled, skip panda firmware check and flashing during startup."),
                                             param="PandaFlashEnabled")

    self.error_log_btn = button_item(tr("Error Log"), tr("VIEW"), tr("View the error log for sunnypilot crashes."), callback=self._on_error_log_clicked)

    # ── Camera intrinsic calibration ──
    self.fcam_calib_btn = button_item(tr("FCAM Calibration"), lambda: self._fcam_calib_btn_text,
                                      tr(FCAM_CALIB_DESC),
                                      callback=self._on_fcam_calibration)

    self.fcam_live_btn = button_item(tr("FCAM Live Calibration"),
                                     lambda: tr("STOP") if ui_state.params.get_bool("FcamLiveActive") else tr("START"),
                                     (tr("Toggle ON before driving: collects radar-vision lead distance, lane ") +
                                        tr("width, and IMU-model curvature data during the drive. ") +
                                        tr("Auto-computes FCAM calibration on shutdown and saves the result.")),
                                     callback=self._on_fcam_live_calibration)

    self.wide_calib_btn = button_item(tr("Wide Calibration"),
                                      lambda: tr("STOP") if ui_state.params.get_bool("WideCalibActive") else tr("START"),
                                      (tr("Collects narrow/wide camera stereo matches during driving and ") +
                                         tr("estimates the wide-angle (ECAM) focal length. ") +
                                         tr("STOP: computes ECAM intrinsics; no prompt appears if data is insufficient.")),
                                      callback=self._on_wide_calibration)

    self.view_calib_btn = button_item(tr("Camera Calibration"), tr("VIEW"),
                                      (tr("View current FCAM and ECAM intrinsic focal lengths, ") +
                                         tr("and extrinsic calibration (roll/pitch/yaw).")),
                                      callback=self._on_view_calibration)

    self.items: list = [self.show_advanced_controls, self.enable_github_runner_toggle, self.enable_copyparty_toggle, self.prebuilt_toggle,
                        self.panda_flash_toggle, self.error_log_btn,
                        self.fcam_calib_btn, self.fcam_live_btn, self.wide_calib_btn, self.view_calib_btn,]

  @staticmethod
  def _on_prebuilt_toggled(state):
    if state:
      Path(PREBUILT_PATH).touch(exist_ok=True)
    else:
      os.remove(PREBUILT_PATH)
    ui_state.params.put_bool("QuickBootToggle", state)

  def _on_delete_confirm(self, result):
    if result == DialogResult.CONFIRM:
      if os.path.exists(self.error_log_path):
        os.remove(self.error_log_path)

  def _on_error_log_closed(self, result, log_exists):
    if result == DialogResult.CONFIRM and log_exists:
      dialog2 = ConfirmDialog(tr("Would you like to delete this log?"), tr("Yes"), tr("No"), rich=False, callback=self._on_delete_confirm)
      gui_app.push_widget(dialog2)

  def _on_error_log_clicked(self):
    text = ""
    if os.path.exists(self.error_log_path):
      text = f"<b>{datetime.datetime.fromtimestamp(os.path.getmtime(self.error_log_path)).strftime('%d-%b-%Y %H:%M:%S').upper()}</b><br><br>"
      try:
        with open(self.error_log_path) as file:
          text += file.read()
      except Exception:
        pass
    dialog = HtmlModalSP(text=text, callback=lambda result: self._on_error_log_closed(result, os.path.exists(self.error_log_path)))
    gui_app.push_widget(dialog)

  # ── Camera calibration handlers ──

  @staticmethod
  def _op_dir():
    return find_op_dir()

  @staticmethod
  def _camera_res(ecam: bool) -> tuple[int, int]:
    if ecam:
      return (int(os.getenv("WIDE_CAM_WIDTH", "1920")), int(os.getenv("WIDE_CAM_HEIGHT", "1080")))
    return (int(os.getenv("ROAD_CAM_WIDTH", "1920")), int(os.getenv("ROAD_CAM_HEIGHT", "1080")))

  @staticmethod
  def _extract_fl(result) -> int:
    """Pull fl_suggested out of either a self_calibrator ("fused") or wide_calibrator result."""
    if not isinstance(result, dict):
      return 0
    fused = result.get("fused")
    if isinstance(fused, dict):
      try:
        return int(fused.get("fl_suggested", 0) or 0)
      except (TypeError, ValueError):
        return 0
    try:
      return int(result.get("fl_suggested", 0) or 0)
    except (TypeError, ValueError):
      return 0

  def _reset_calib_text(self):
    self._fcam_calib_btn_text = tr("RUN")
    self._calib_reset_at = 0.0

  def _on_fcam_calibration(self):
    if self._calib_proc and self._calib_proc.is_running:
      return

    op_dir = self._op_dir()
    python = find_python(op_dir)
    script = get_calib_script(op_dir)
    realdata = Paths.log_root()
    res_file = "/tmp/fcam_calib_result.json"

    if not os.path.isfile(script):
      self.fcam_calib_btn.set_description(tr("script not found: ") + script)
      self._fcam_calib_btn_text = tr("FAILED")
      self._calib_reset_at = time.monotonic() + 5
      return
    if not os.path.isdir(realdata):
      self.fcam_calib_btn.set_description(tr("log dir not found: ") + realdata)
      self._fcam_calib_btn_text = tr("FAILED")
      self._calib_reset_at = time.monotonic() + 5
      return

    self._fcam_calib_btn_text = tr("RUNNING...")

    # Drop any previous output so a run that finds no logs cannot be mistaken for a fresh result.
    try:
      os.remove(res_file)
    except OSError:
      pass

    if self._calib_proc:
      self._calib_proc.terminate()
    self._calib_proc = _CalibProc([python, "-u", script, "--scan", "--base-dir", realdata, "--output", res_file])

  def _on_fcam_live_calibration(self):
    active = ui_state.params.get_bool("FcamLiveActive")
    if active:
      # Turn OFF: signal process to compute and exit
      ui_state.params.put_bool("FcamLiveActive", False)
      if self._fcam_live_proc and self._fcam_live_proc.is_running:
        self._fcam_live_proc.terminate()
    else:
      op_dir = self._op_dir()
      python = find_python(op_dir)
      script = get_calib_script(op_dir)
      if not os.path.isfile(script):
        self.fcam_live_btn.set_description(tr("script not found: ") + script)
        self.fcam_live_btn.action_item.set_text(tr("FAILED"))
        self._calib_reset_at = time.monotonic() + 5
        return
      ui_state.params.remove("FcamCalibResult")
      ui_state.params.put_bool("FcamLiveActive", True)
      if self._fcam_live_proc:
        self._fcam_live_proc.terminate()
      self._fcam_live_proc = _CalibProc([python, "-u", script, "--live", "--output", "/tmp/fcam_live_result.json"])

  def _on_wide_calibration(self):
    active = ui_state.params.get_bool("WideCalibActive")
    if active:
      # Turn OFF: the collector computes and saves the result before exiting.
      ui_state.params.put_bool("WideCalibActive", False)
      if self._wide_daemon and self._wide_daemon.is_running:
        self._wide_daemon.terminate()
    else:
      op_dir = self._op_dir()
      python = find_python(op_dir)
      script = get_calib_script(op_dir, "wide_calibrator.py")
      if not os.path.isfile(script):
        self.wide_calib_btn.set_description(tr("script not found: ") + script)
        self.wide_calib_btn.action_item.set_text(tr("FAILED"))
        self._calib_reset_at = time.monotonic() + 5
        return
      ui_state.params.remove("WideCalibResult")
      ui_state.params.put_bool("WideCalibActive", True)
      if self._wide_daemon:
        self._wide_daemon.terminate()
      self._wide_daemon = _CalibProc([python, "-u", script, "--output-dir", "/tmp"])

  def _on_view_calibration(self):
    text = self._build_calibration_text()
    if not text:
      text = tr("No calibration data available.")
    dialog = HtmlModalSP(text=text)
    gui_app.push_widget(dialog)

  def _build_calibration_text(self) -> str:
    text = ""

    def append_intr(label, obj):
      nonlocal text
      text += f"--- {label} ---<br>"
      text += f"  fl: {obj.get('fl', 0)}<br>"
      text += f"  cx: {obj.get('cx', 0.0):.1f}<br>"
      text += f"  cy: {obj.get('cy', 0.0):.1f}<br>"
      cals = obj.get("calibrations")
      if cals:
        for key, entry in cals.items():
          text += f"  [{key}] fl={entry.get('fl', 0)} cx={entry.get('cx', 0.0):.1f} cy={entry.get('cy', 0.0):.1f}<br>"

    fcam = ui_state.params.get("FcamIntrinsics")
    if fcam:
      append_intr(tr("FCAM Intrinsics"), fcam)
    ecam = ui_state.params.get("EcamIntrinsics")
    if ecam:
      append_intr(tr("ECAM Intrinsics"), ecam)

    # Extrinsics are stored per vehicle; an absent entry means this car has never been calibrated.
    fingerprint = car_fingerprint(ui_state.params)
    calib_entry = LearnedParamsStore("CalibrationParams", legacy_decoder=legacy_calib_entry).load(fingerprint) if fingerprint else None
    if calib_entry is not None:
      rpy = calib_entry.get("rpy") or []
      text += tr("<br>--- CalibrationParams (Extrinsics) ---<br>")
      text += f"  Vehicle: {fingerprint}<br>"
      text += f"  Status:  {calib_entry.get('calStatus', 'unknown')}<br>"
      if len(rpy) == 3:
        text += f"  Roll:  {rpy[0] * 180 / math.pi:.2f}°<br>"
        text += f"  Pitch: {rpy[1] * 180 / math.pi:.2f}°<br>"
        text += f"  Yaw:   {rpy[2] * 180 / math.pi:.2f}°<br>"
      text += f"  Valid blocks: {calib_entry.get('validBlocks', 0)}"
    return text

  # ── Applying a calibration result ──

  def _current_fl(self, param_key: str, default_fl: float, ecam: bool) -> int:
    width, height = self._camera_res(ecam)
    try:
      return int(read_intrinsics_fl(param_key, default_fl, width, height))
    except Exception:
      return int(default_fl)

  def _invalidate_extrinsics(self):
    """New intrinsics invalidate the extrinsics learned against the old ones (this car only)."""
    try:
      fingerprint = car_fingerprint(ui_state.params)
      store = LearnedParamsStore("CalibrationParams", legacy_decoder=legacy_calib_entry)
      store.clear(fingerprint) if fingerprint else store.clear()
    except Exception:
      pass

  def _on_apply_decided(self, result, param_key: str, fl: int, ecam: bool):
    self._apply_pending = False
    if result != DialogResult.CONFIRM:
      return
    width, height = self._camera_res(ecam)
    write_intrinsics(param_key, float(fl), width, height)
    self._invalidate_extrinsics()

  def _offer_apply(self, param_key: str, result, camera_name: str, default_fl: float, ecam: bool):
    fl = self._extract_fl(result)
    if fl <= 0:
      return
    current = self._current_fl(param_key, default_fl, ecam)
    msg = tr("Update camera intrinsics? Extrinsic calibration will be reset.") + \
          f"<br><br>{camera_name}: fl={fl} (current: {current})"
    dialog = ConfirmDialog(msg, tr("Update"), tr("Cancel"), rich=True,
                           callback=lambda r: self._on_apply_decided(r, param_key, fl, ecam))
    self._apply_pending = True
    gui_app.push_widget(dialog)

  def _update_state(self):
    disable_updates = ui_state.params.get_bool("DisableUpdates")
    show_advanced = ui_state.params.get_bool("ShowAdvancedControls")

    if (prebuilt_file := os.path.exists(PREBUILT_PATH)) != ui_state.params.get_bool("QuickBootToggle"):
      ui_state.params.put_bool("QuickBootToggle", prebuilt_file)
      self.prebuilt_toggle.action_item.set_state(prebuilt_file)

    self.prebuilt_toggle.set_visible(show_advanced and not (self._is_release_branch or self._is_development_branch))
    self.prebuilt_toggle.action_item.set_enabled(disable_updates)

    if disable_updates:
      self.prebuilt_toggle.set_description((tr("When toggled on, this creates a prebuilt file to allow accelerated boot times. When toggled off, it ") +
                                              tr("removes the prebuilt file so compilation of locally edited cpp files can be made.")))
    else:
      self.prebuilt_toggle.set_description(tr("Quickboot mode requires updates to be disabled.<br>Enable 'Disable Updates' in the Software panel first."))

    self.enable_copyparty_toggle.set_visible(show_advanced)
    self.enable_github_runner_toggle.set_visible(show_advanced and not self._is_release_branch)
    self.panda_flash_toggle.set_visible(show_advanced)
    self.error_log_btn.set_visible(not self._is_release_branch)

    self._poll_calib_processes()

  def _poll_calib_processes(self):
    now = time.monotonic()

    # Reset FCAM calibration button text after a delay
    if self._calib_reset_at and now >= self._calib_reset_at:
      self._calib_reset_at = 0.0
      self._fcam_calib_btn_text = tr("RUN")
      self.fcam_calib_btn.set_description(tr(FCAM_CALIB_DESC))

    # FCAM Calibration (scan) process
    if self._calib_proc is not None:
      lines = self._calib_proc.poll()
      if lines:
        last = lines[-1].strip()
        if last:
          self.fcam_calib_btn.set_description(last[:120])
      if not self._calib_proc.is_running:
        exit_code = self._calib_proc.exit_code
        label = tr("DONE")
        res_file = "/tmp/fcam_calib_result.json"
        result = None
        if exit_code == 0 and os.path.isfile(res_file):
          try:
            with open(res_file) as f:
              result = json.load(f)
            fl = self._extract_fl(result)
            label = f"fl={fl}" if fl > 0 else tr("NO DATA")
          except Exception:
            label = tr("FAILED")
        else:
          label = tr("FAILED")
        self._fcam_calib_btn_text = label
        self._calib_reset_at = now + 5
        self._calib_proc = None
        if result is not None and not self._apply_pending:
          self._offer_apply("FcamIntrinsics", result, "FCAM", FCAM_DEFAULT_FL, ecam=False)

    # FCAM Live process
    if self._fcam_live_proc is not None:
      lines = self._fcam_live_proc.poll()
      if lines:
        last = lines[-1].strip()
        if last:
          self.fcam_live_btn.set_description(last[:120])
      if not self._fcam_live_proc.is_running:
        # The collector runs while this param is true; clear it if the process crashed.
        ui_state.params.put_bool("FcamLiveActive", False)
        self.fcam_live_btn.action_item.set_text(lambda: tr("STOP") if ui_state.params.get_bool("FcamLiveActive") else tr("START"))
        self._fcam_live_proc = None
        result = self._read_json_param("FcamCalibResult")
        if result is not None and not self._apply_pending:
          self._offer_apply("FcamIntrinsics", result, "FCAM", FCAM_DEFAULT_FL, ecam=False)

    # Wide calibration daemon
    if self._wide_daemon is not None:
      lines = self._wide_daemon.poll()
      if lines:
        last = lines[-1].strip()
        if last:
          self.wide_calib_btn.set_description(last[:120])
      if not self._wide_daemon.is_running:
        # The collector only runs while the param is true; clear it if the process died.
        ui_state.params.put_bool("WideCalibActive", False)
        self.wide_calib_btn.action_item.set_text(lambda: tr("STOP") if ui_state.params.get_bool("WideCalibActive") else tr("START"))
        self._wide_daemon = None
        result = self._read_json_param("WideCalibResult")
        if result is not None and not self._apply_pending:
          self._offer_apply("EcamIntrinsics", result, "ECAM", ECAM_DEFAULT_FL, ecam=True)

  @staticmethod
  def _read_json_param(key: str):
    raw = ui_state.params.get(key)
    if not raw:
      return None
    if isinstance(raw, dict):
      return raw
    try:
      return json.loads(raw)
    except Exception:
      return None
