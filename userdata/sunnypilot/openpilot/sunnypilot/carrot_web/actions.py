"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""

"""Button actions that mirror the on-device settings UI.

The parameter panel can write any Param, but some settings are not values: the
camera calibration rows start a collector, wait for it, and then offer to apply
the measured focal length.  This module runs those actions server-side with the
same scripts/Params the on-device layouts use, so the web panel behaves like
``sunnypilot/layouts/settings/developer.py`` and ``layouts/settings/device.py``.

Only actions listed in ``ui_schema.ACTIONS`` can be triggered over HTTP.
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
from typing import Any

from openpilot.common.basedir import BASEDIR
from openpilot.common.hardware.hw import Paths
from openpilot.common.params import Params
from openpilot.common.transformations.camera import read_intrinsics_fl, write_intrinsics
from openpilot.selfdrive.locationd.learned_params_store import (
  LearnedParamsStore, car_fingerprint, legacy_calib_entry, legacy_delay_entry, legacy_torque_entry,
)
from openpilot.sunnypilot.carrot_web.ui_schema import ACTIONS

# Same defaults as the on-device developer layout (fl @ 1920x1080).
FCAM_DEFAULT_FL = 2520
ECAM_DEFAULT_FL = 670

FCAM_RESULT_FILE = "/tmp/fcam_calib_result.json"
FCAM_LIVE_RESULT_FILE = "/tmp/fcam_live_result.json"


class ActionError(Exception):
  """A client error that should be reported as HTTP 400."""


# ---------------------------------------------------------------------------
# Locating the repo and the calibration scripts
# ---------------------------------------------------------------------------

def find_op_dir() -> str:
  if os.path.isdir("/data/openpilot/tools/calib"):
    return "/data/openpilot"
  for start in (os.path.abspath(BASEDIR), os.path.abspath(os.path.join(BASEDIR, "openpilot"))):
    directory = start
    while True:
      if os.path.isdir(os.path.join(directory, "tools", "calib")):
        return directory
      parent = os.path.dirname(directory)
      if parent == directory:
        break
      directory = parent
  return BASEDIR


def find_python(op_dir: str) -> str:
  for candidate in (os.path.join(op_dir, ".venv", "bin", "python3"),
                    os.path.join(op_dir, "..", ".venv", "bin", "python3"),
                    os.path.join(op_dir, "..", "..", ".venv", "bin", "python3")):
    if os.path.isfile(candidate):
      return candidate
  return sys.executable


def get_calib_script(op_dir: str, name: str = "self_calibrator.py") -> str:
  return os.path.join(op_dir, "tools", "calib", name)


def _camera_res(ecam: bool) -> tuple[int, int]:
  if ecam:
    return (int(os.getenv("WIDE_CAM_WIDTH", "1920")), int(os.getenv("WIDE_CAM_HEIGHT", "1080")))
  return (int(os.getenv("ROAD_CAM_WIDTH", "1920")), int(os.getenv("ROAD_CAM_HEIGHT", "1080")))


def _extract_fl(result: Any) -> int:
  """Pull fl_suggested out of a self_calibrator ("fused") or wide result."""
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


class _CalibProc:
  """Runs a calibration script, keeping the last output line for the UI."""

  def __init__(self, cmd: list[str], cwd: str | None = None):
    self.proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1, start_new_session=True)
    self.q: queue.Queue[str] = queue.Queue()
    self.finished = threading.Event()
    self.exit_code: int | None = None
    threading.Thread(target=self._reader, daemon=True).start()

  def _reader(self) -> None:
    if self.proc.stdout is not None:
      for line in self.proc.stdout:
        self.q.put(line.rstrip())
    self.exit_code = self.proc.wait()
    self.finished.set()

  def poll(self) -> list[str]:
    lines = []
    while True:
      try:
        lines.append(self.q.get_nowait())
      except queue.Empty:
        break
    return lines

  @property
  def is_running(self) -> bool:
    return not self.finished.is_set()

  def terminate(self) -> None:
    if self.proc.poll() is None:
      try:
        self.proc.terminate()
      except OSError:
        pass


# ---------------------------------------------------------------------------
# Calibration state
# ---------------------------------------------------------------------------

class _Job:
  def __init__(self) -> None:
    self.proc: _CalibProc | None = None
    self.label: str | None = None      # transient button text (DONE/fl=…/FAILED)
    self.note: str = ""                 # description override / last output line
    self.reset_at: float = 0.0
    self.pending: dict[str, Any] | None = None


class CalibrationManager:
  def __init__(self) -> None:
    self._lock = threading.RLock()
    self._fcam = _Job()
    self._fcam_live = _Job()
    self._wide = _Job()

  # -- helpers -------------------------------------------------------------
  @staticmethod
  def _read_json_param(params: Params, key: str):
    raw = params.get(key)
    if not raw:
      return None
    if isinstance(raw, dict):
      return raw
    try:
      return json.loads(raw)
    except (TypeError, ValueError):
      return None

  @staticmethod
  def _read_json_file(path: str):
    try:
      with open(path) as fh:
        return json.load(fh)
    except (OSError, ValueError):
      return None

  def _current_fl(self, param_key: str, default_fl: float, ecam: bool) -> int:
    width, height = _camera_res(ecam)
    try:
      return int(read_intrinsics_fl(param_key, default_fl, width, height))
    except Exception:
      return int(default_fl)

  def _set_pending(self, job: _Job, result: Any, param_key: str, default_fl: float, ecam: bool) -> None:
    fl = _extract_fl(result)
    if fl <= 0:
      return
    job.pending = {
      "camera": "ecam" if ecam else "fcam",
      "param": param_key,
      "fl": fl,
      "current": self._current_fl(param_key, default_fl, ecam),
      "ecam": ecam,
    }

  # -- actions -------------------------------------------------------------
  def run_fcam_scan(self) -> None:
    with self._lock:
      self._poll_locked()
      if self._fcam.proc is not None and self._fcam.proc.is_running:
        return

      op_dir = find_op_dir()
      python = find_python(op_dir)
      script = get_calib_script(op_dir)
      realdata = Paths.log_root()
      now = time.monotonic()

      if not os.path.isfile(script):
        self._fail(self._fcam, "script not found: " + script, now)
        return
      if not os.path.isdir(realdata):
        self._fail(self._fcam, "log dir not found: " + realdata, now)
        return

      self._fcam.label = "RUNNING…"
      self._fcam.note = ""
      try:
        os.remove(FCAM_RESULT_FILE)
      except OSError:
        pass
      if self._fcam.proc is not None:
        self._fcam.proc.terminate()
      self._fcam.proc = _CalibProc([python, "-u", script, "--scan", "--base-dir", realdata,
                                    "--output", FCAM_RESULT_FILE], cwd=op_dir)

  def toggle_fcam_live(self) -> None:
    params = Params()
    with self._lock:
      self._poll_locked()
      if params.get_bool("FcamLiveActive"):
        params.put_bool("FcamLiveActive", False)
        if self._fcam_live.proc is not None:
          self._fcam_live.proc.terminate()
        return

      op_dir = find_op_dir()
      python = find_python(op_dir)
      script = get_calib_script(op_dir)
      if not os.path.isfile(script):
        self._fail(self._fcam_live, "script not found: " + script, time.monotonic())
        return
      params.remove("FcamCalibResult")
      params.put_bool("FcamLiveActive", True)
      if self._fcam_live.proc is not None:
        self._fcam_live.proc.terminate()
      self._fcam_live.proc = _CalibProc([python, "-u", script, "--live", "--output", FCAM_LIVE_RESULT_FILE],
                                        cwd=op_dir)

  def toggle_wide(self) -> None:
    params = Params()
    with self._lock:
      self._poll_locked()
      if params.get_bool("WideCalibActive"):
        # The collector computes and saves the result before exiting.
        params.put_bool("WideCalibActive", False)
        if self._wide.proc is not None:
          self._wide.proc.terminate()
        return

      op_dir = find_op_dir()
      python = find_python(op_dir)
      script = get_calib_script(op_dir, "wide_calibrator.py")
      if not os.path.isfile(script):
        self._fail(self._wide, "script not found: " + script, time.monotonic())
        return
      params.remove("WideCalibResult")
      params.put_bool("WideCalibActive", True)
      if self._wide.proc is not None:
        self._wide.proc.terminate()
      self._wide.proc = _CalibProc([python, "-u", script, "--output-dir", "/tmp"], cwd=op_dir)

  def apply_pending(self, camera: str, accept: bool) -> dict[str, Any]:
    with self._lock:
      job = self._fcam if camera == "fcam" else self._wide if camera == "ecam" else None
      if job is None:
        raise ActionError(f"unknown camera: {camera}")
      pending = job.pending
      job.pending = None
      if pending is None:
        return {"applied": False}
      if not accept:
        return {"applied": False}
      width, height = _camera_res(bool(pending["ecam"]))
      write_intrinsics(str(pending["param"]), float(pending["fl"]), width, height)
      self._invalidate_extrinsics()
      return {"applied": True, "fl": pending["fl"], "param": pending["param"]}

  @staticmethod
  def _invalidate_extrinsics() -> None:
    """New intrinsics invalidate the extrinsics learned against the old ones."""
    try:
      params = Params()
      fingerprint = car_fingerprint(params)
      store = LearnedParamsStore("CalibrationParams", legacy_decoder=legacy_calib_entry)
      store.clear(fingerprint) if fingerprint else store.clear()
    except Exception:
      pass

  @staticmethod
  def _fail(job: _Job, message: str, now: float) -> None:
    job.label = "FAILED"
    job.note = message
    job.reset_at = now + 5

  # -- polling -------------------------------------------------------------
  def snapshot(self) -> dict[str, Any]:
    with self._lock:
      self._poll_locked()
      params = Params()
      return {
        "calib_fcam_run": self._fcam_state(self._fcam),
        "calib_fcam_live": self._live_state(self._fcam_live, "FcamLiveActive", params),
        "calib_wide": self._live_state(self._wide, "WideCalibActive", params),
      }

  def _fcam_state(self, job: _Job) -> dict[str, Any]:
    if job.proc is not None and job.proc.is_running:
      button, running = "RUNNING…", True
    else:
      button, running = job.label or "RUN", False
    return {
      "button": button,
      "running": running,
      "status": job.note,
      "pending": job.pending,
    }

  def _live_state(self, job: _Job, param: str, params: Params) -> dict[str, Any]:
    if job.label:
      button = job.label
    else:
      button = "STOP" if params.get_bool(param) else "START"
    return {
      "button": button,
      "running": job.proc is not None and job.proc.is_running,
      "status": job.note,
      "pending": job.pending,
    }

  def _poll_locked(self) -> None:
    now = time.monotonic()

    for job in (self._fcam, self._fcam_live, self._wide):
      if job.reset_at and now >= job.reset_at:
        job.reset_at = 0.0
        job.label = None
        job.note = ""

    self._poll_fcam(now)
    self._poll_fcam_live(now)
    self._poll_wide(now)

  def _poll_fcam(self, now: float) -> None:
    job = self._fcam
    if job.proc is None:
      return
    lines = job.proc.poll()
    if lines:
      last = lines[-1].strip()
      if last:
        job.note = last[:120]
    if job.proc.is_running:
      return

    exit_code = job.proc.exit_code
    job.proc = None
    label = "DONE"
    result = None
    if exit_code == 0:
      result = self._read_json_file(FCAM_RESULT_FILE)
      if result is not None:
        fl = _extract_fl(result)
        label = f"fl={fl}" if fl > 0 else "NO DATA"
      else:
        label = "FAILED"
    else:
      label = "FAILED"
    job.label = label
    job.reset_at = now + 5
    if result is not None:
      self._set_pending(job, result, "FcamIntrinsics", FCAM_DEFAULT_FL, ecam=False)

  def _poll_fcam_live(self, now: float) -> None:
    job = self._fcam_live
    if job.proc is None:
      return
    lines = job.proc.poll()
    if lines:
      last = lines[-1].strip()
      if last:
        job.note = last[:120]
    if job.proc.is_running:
      return
    job.proc = None
    params = Params()
    # The collector only runs while this param is true; clear it if it crashed.
    params.put_bool("FcamLiveActive", False)
    result = self._read_json_param(params, "FcamCalibResult")
    if result is not None:
      self._set_pending(job, result, "FcamIntrinsics", FCAM_DEFAULT_FL, ecam=False)

  def _poll_wide(self, now: float) -> None:
    job = self._wide
    if job.proc is None:
      return
    lines = job.proc.poll()
    if lines:
      last = lines[-1].strip()
      if last:
        job.note = last[:120]
    if job.proc.is_running:
      return
    job.proc = None
    params = Params()
    params.put_bool("WideCalibActive", False)
    result = self._read_json_param(params, "WideCalibResult")
    if result is not None:
      self._set_pending(job, result, "EcamIntrinsics", ECAM_DEFAULT_FL, ecam=True)

  # -- lifecycle -----------------------------------------------------------
  def shutdown(self) -> None:
    with self._lock:
      for job in (self._fcam, self._fcam_live, self._wide):
        if job.proc is not None:
          job.proc.terminate()
          job.proc = None


_manager = CalibrationManager()


def manager() -> CalibrationManager:
  return _manager


# ---------------------------------------------------------------------------
# Calibration view (mirrors developer.py::_build_calibration_text)
# ---------------------------------------------------------------------------

def _as_dict(value: Any) -> dict | None:
  if isinstance(value, dict):
    return value
  if isinstance(value, str) and value.strip():
    try:
      parsed = json.loads(value)
    except ValueError:
      return None
    return parsed if isinstance(parsed, dict) else None
  return None


def build_calibration_text(params: Params | None = None) -> str:
  params = params or Params()
  lines: list[str] = []

  def append_intr(label: str, obj: dict) -> None:
    lines.append(f"--- {label} ---")
    lines.append(f"  fl: {obj.get('fl', 0)}")
    lines.append(f"  cx: {float(obj.get('cx', 0.0)):.1f}")
    lines.append(f"  cy: {float(obj.get('cy', 0.0)):.1f}")
    calibs = obj.get("calibrations")
    if isinstance(calibs, dict):
      for key, entry in calibs.items():
        if isinstance(entry, dict):
          lines.append(f"  [{key}] fl={entry.get('fl', 0)} cx={float(entry.get('cx', 0.0)):.1f} "
                       f"cy={float(entry.get('cy', 0.0)):.1f}")

  fcam = _as_dict(params.get("FcamIntrinsics"))
  if fcam:
    append_intr("FCAM Intrinsics", fcam)
  ecam = _as_dict(params.get("EcamIntrinsics"))
  if ecam:
    append_intr("ECAM Intrinsics", ecam)

  fingerprint = car_fingerprint(params)
  if fingerprint:
    try:
      store = LearnedParamsStore("CalibrationParams", legacy_decoder=legacy_calib_entry)
      entry = store.load(fingerprint)
    except Exception:
      entry = None
    if entry is not None:
      if lines:
        lines.append("")
      lines.append("--- CalibrationParams (Extrinsics) ---")
      lines.append(f"  Vehicle: {fingerprint}")
      lines.append(f"  Status:  {entry.get('calStatus', 'unknown')}")
      rpy = entry.get("rpy") or []
      if len(rpy) == 3:
        lines.append(f"  Roll:  {rpy[0] * 180 / math.pi:.2f}°")
        lines.append(f"  Pitch: {rpy[1] * 180 / math.pi:.2f}°")
        lines.append(f"  Yaw:   {rpy[2] * 180 / math.pi:.2f}°")
      lines.append(f"  Valid blocks: {entry.get('validBlocks', 0)}")

  return "\n".join(lines)


# ---------------------------------------------------------------------------
# Device / developer actions
# ---------------------------------------------------------------------------

def _require_offroad(params: Params, message: str) -> None:
  if params.get_bool("IsEngaged"):
    raise ActionError(message)


def _reset_calibration(params: Params) -> dict[str, Any]:
  _require_offroad(params, "Disengage to Reset Calibration")

  fingerprint = car_fingerprint(params)
  for key, decoder in (("CalibrationParams", legacy_calib_entry), ("LiveTorqueParameters", legacy_torque_entry),
                       ("LiveDelay", legacy_delay_entry), ("LiveParametersV2", None)):
    store = LearnedParamsStore(key, legacy_decoder=decoder)
    store.clear(fingerprint) if fingerprint else store.clear()
  params.put_bool("OnroadCycleRequested", True, block=True)
  return {"ok": True}


def _reset_settings(params: Params, payload: dict[str, Any]) -> dict[str, Any]:
  if payload.get("confirm") != "RESET":
    raise ActionError("reset_settings requires confirm=RESET")
  _require_offroad(params, "Disengage to reset settings")
  for key in list(params.all_keys()):
    name = key.decode() if isinstance(key, bytes) else str(key)
    params.remove(name)
  # The on-device layout reboots the hardware right after wiping the params.
  try:
    from openpilot.common.hardware import HARDWARE
    HARDWARE.reboot()
  except Exception:
    params.put_bool("DoReboot", True, block=True)
  return {"ok": True, "rebooting": True}


def _error_log_text() -> str:
  path = os.path.join(Paths.crash_log_root(), "error.log")
  if not os.path.exists(path):
    return "No error log is present."
  header = datetime.datetime.fromtimestamp(os.path.getmtime(path)).strftime("%d-%b-%Y %H:%M:%S").upper()
  try:
    with open(path) as fh:
      body = fh.read()
  except OSError:
    body = ""
  return header + "\n\n" + body


# ---------------------------------------------------------------------------
# Public registry
# ---------------------------------------------------------------------------

def perform(action_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
  payload = payload or {}
  params = Params()

  if action_id == "calib_fcam_run":
    _manager.run_fcam_scan()
    return {"ok": True}
  if action_id == "calib_fcam_live":
    _manager.toggle_fcam_live()
    return {"ok": True}
  if action_id == "calib_wide":
    _manager.toggle_wide()
    return {"ok": True}
  if action_id == "calib_view":
    text = build_calibration_text(params) or "No calibration data available."
    return {"ok": True, "dialog": {"title": "Camera Calibration", "text": text}}
  if action_id == "calib_apply":
    return {"ok": True, **_manager.apply_pending(str(payload.get("camera", "")), True)}
  if action_id == "calib_dismiss":
    return {"ok": True, **_manager.apply_pending(str(payload.get("camera", "")), False)}
  if action_id == "reset_calibration":
    return _reset_calibration(params)
  if action_id == "imu_confirm_up":
    # INT param: this repo's Params type-checks strictly, put int not "1".
    params.put("InstallationCalibConfirmUp", 1, block=True)
    return {"ok": True}
  if action_id == "imu_recalibration":
    params.put("InstallationCalibrationReset", 1, block=True)
    return {"ok": True}
  if action_id == "reboot":
    params.put_bool("DoReboot", True, block=True)
    return {"ok": True, "rebooting": True}
  if action_id == "power_off":
    params.put_bool("DoShutdown", True, block=True)
    return {"ok": True, "shutting_down": True}
  if action_id == "reset_settings":
    return _reset_settings(params, payload)
  if action_id == "view_error_log":
    return {"ok": True, "dialog": {"title": "Error Log", "text": _error_log_text()}}

  raise ActionError(f"unknown action: {action_id}")


def _imu_action_visibility(params: Params) -> dict[str, bool]:
  """Mirror the on-device vehicle layout's show/hide for the two IMU calibration rows
  (``_update_state`` in selfdrive/ui/sunnypilot/layouts/settings/vehicle): the confirm button
  only while a corroborated flat-ground candidate waits (state 4), the reset button only in
  manual mode with a known fingerprint (without one, the bridge's delete is a no-op)."""
  try:
    state = int(params.get("ImuCalibState", return_default=True) or 0)
    mode = int(params.get("InstallationCalibMode", return_default=True) or 0)
  except Exception:
    state, mode = -1, -1
  try:
    from openpilot.sunnypilot.carrot_web.params_api import _ConditionContext
    cp = _ConditionContext(params)._car_params()
    has_fingerprint = cp is not None and getattr(cp, "carFingerprint", "") not in ("", "MOCK")
  except Exception:
    has_fingerprint = False
  return {
    "imu_confirm_up": state == 4,
    "imu_recalibration": mode == 1 and has_fingerprint,
  }


def catalog() -> dict[str, Any]:
  """Return the action rows plus their current runtime state."""
  from openpilot.sunnypilot.carrot_web.params_api import GROUP_LABELS

  state = _manager.snapshot()
  imu_visible = _imu_action_visibility(Params())
  rows = []
  for action_id, spec in ACTIONS.items():
    runtime = state.get(action_id, {})
    rows.append({
      "id": action_id,
      "group": spec["group"],
      "group_label": GROUP_LABELS.get(spec["group"], spec["group"]),
      "title": spec["title"],
      "description": spec.get("description", []),
      "button": runtime.get("button") or spec.get("button", ""),
      "running": bool(runtime.get("running")),
      "status": runtime.get("status", ""),
      "pending": runtime.get("pending"),
      "confirm": spec.get("confirm"),
      "visible": imu_visible.get(action_id, True),
    })

  groups = []
  seen = set()
  for row in rows:
    if row["group"] not in seen:
      seen.add(row["group"])
      groups.append({"id": row["group"], "label": row["group_label"]})
  return {"actions": rows, "action_groups": groups}


def shutdown() -> None:
  _manager.shutdown()
