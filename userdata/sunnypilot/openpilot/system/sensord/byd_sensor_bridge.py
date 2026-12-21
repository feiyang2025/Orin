#!/usr/bin/env python3
"""Bridge BYD ImuAccess/GNSS into openpilot with 3-stage IMU auto-check & XY auto-learning."""
import json
import math
import os
import pathlib
import selectors
import shutil
import signal
import subprocess
import sys
import numpy as np
import time

# standalone-friendly bootstrap: allow running this file directly from the repo tree
_REPO_PARENT = str(pathlib.Path(__file__).resolve().parents[3])
if _REPO_PARENT not in sys.path:
  sys.path.insert(0, _REPO_PARENT)

from openpilot.cereal import messaging, log
from openpilot.common.params import Params
from openpilot.system.sensord.byd_imu_calibration import calibrate_stationary, evaluate_stationary, load_profile, save_profile
from openpilot.system.sensord.installation_calibrator import InstallationCalibrator

READER = os.environ.get("BYD_SENSOR_READER",
                        os.path.join(os.environ.get("BYD_SENSOR_DIR", "/userdata/cambridge/sensors"),
                                     "byd_sensor_reader"))
DEFAULT_ACCEL_SCALE = float(os.getenv("BYD_ACCEL_SCALE", "9.80665"))
DEFAULT_GYRO_SCALE = float(os.getenv("BYD_GYRO_SCALE", str(math.pi / 180.0)))
SOURCE = log.SensorEventData.SensorSource.velodyne
PERIOD = 1.0 / 104.0
SENSOR_DIR = os.environ.get("BYD_SENSOR_DIR", "/userdata/cambridge/sensors")
CAL_REQUEST = os.path.join(SENSOR_DIR, "imu_calibration_request.json")
CAL_STATUS = os.path.join(SENSOR_DIR, "imu_calibration_status.json")

DRIFT_OK_DEG = 2.0
DRIFT_REMOUNT_DEG = 8.0
DRIFT_REPEAT_TOL_DEG = 1.5
AUTO_XY_CONFIDENCE = 0.80
MANUAL_XY_CONFIDENCE = 0.60

class ImuCalib:
  """BYD 桥对 InstallationCalibrator 的外壳: 标定模式 / 用户重置 / 状态上报。

  语义逐条对齐参考项目 ch347t.cc 的 InstallationCalibrator(模式常量、状态枚举、
  手动模式的"已生效就不再学"、重置时连重力基准一起清)。Python 镜像类本身没有这些
  (参考项目的 C++ 才有), 所以在这里补, 别再往 installation_calibrator.py 里塞,
  保持那份是逐字镜像好对照。
  """

  MODE_AUTO, MODE_MANUAL, MODE_DISABLED = 0, 1, 2
  STATE_READY, STATE_FIRST_TIME, STATE_RECALIBRATING, STATE_DISABLED, STATE_NEEDS_CONFIRM = range(5)
  CALIB_MODE_PARAM = "InstallationCalibMode"
  CALIB_RESET_PARAM = "InstallationCalibrationReset"
  STATE_PARAM = "ImuCalibState"

  def __init__(self, params):
    self.params = params
    self.calib = InstallationCalibrator(params)
    # Seed the mode param when unset so the web settings catalog (which lists stored params only)
    # can show the row before the user ever touches it. Never overwrite an existing choice.
    try:
      if self.params.get(self.CALIB_MODE_PARAM) is None:
        self.params.put(self.CALIB_MODE_PARAM, self.MODE_AUTO)
    except Exception:
      pass
    self.mode = self._load_mode()
    self.had_saved_matrix_ever = bool(getattr(self.calib, "saved_loaded_", False))
    self.published_state = None
    self.publish_state()

  def _load_mode(self):
    try:
      v = int(self.params.get(self.CALIB_MODE_PARAM, return_default=True) or 0)
      return v if v in (self.MODE_AUTO, self.MODE_MANUAL, self.MODE_DISABLED) else self.MODE_AUTO
    except Exception:
      return self.MODE_AUTO

  def feed(self, gyro_raw, accel_raw):
    """每帧调用, 原始设备系(gyro rad/s, accel m/s^2, 都未经矩阵)。"""
    if self.mode == self.MODE_DISABLED:
      return
    # 手动模式且矩阵已生效: 继续按它发布, 永不再学(对应 ch347t.cc compute_and_apply 的门)。
    if self.mode == self.MODE_MANUAL and (self.calib.loaded_ or self.calib.provisional_):
      return
    self.calib.feed_gyro(gyro_raw)
    self.calib.audit_axes(gyro_raw)
    self.calib.feed_accel(accel_raw)

  def apply(self, v):
    if self.mode == self.MODE_DISABLED:
      return np.asarray(v, dtype=float)
    return self.calib.apply(np.asarray(v, dtype=float))

  def matrix_ready(self):
    if self.mode == self.MODE_DISABLED:
      return True
    return self.calib.matrix_ready()

  def set_fingerprint(self, fp):
    self.calib.set_fingerprint(fp)
    if getattr(self.calib, "saved_loaded_", False):
      self.had_saved_matrix_ever = True
    self.publish_state()

  def feed_car_state(self, vego, aego, steering_deg):
    self.calib.feed_car_state(vego, aego, steering_deg)

  def invalidate_saved(self):
    self.calib.invalidate_saved()
    self.publish_state()

  def state(self):
    if self.mode == self.MODE_DISABLED:
      return self.STATE_DISABLED
    if self.calib.confirm_waiting:
      return self.STATE_NEEDS_CONFIRM
    if self.calib.loaded_:
      return self.STATE_READY
    return self.STATE_RECALIBRATING if self.had_saved_matrix_ever else self.STATE_FIRST_TIME

  def publish_state(self):
    # 与 ch347t.cc 的 had_saved_matrix_ever_ 同义: 本进程生命周期内该车存在过已保存矩阵(载入过,
    # 或本次算出并保存过), 之后状态就要区分"首次"与"重新标定"。用 latch 记住, 失效/重置后不丢。
    if getattr(self.calib, "saved_loaded_", False) or getattr(self.calib, "loaded_", False):
      self.had_saved_matrix_ever = True
    s = self.state()
    if s == self.published_state:
      return
    self.published_state = s
    try:
      self.params.put(self.STATE_PARAM, s)
    except Exception as e:
      print("InstallationCalib: state publish error: " + str(e), flush=True)

  def check_reset_request(self):
    try:
      raw = self.params.get(self.CALIB_RESET_PARAM, return_default=True)
      if not raw or int(raw) == 0:
        return
      self.params.remove(self.CALIB_RESET_PARAM)
      if not self.calib.fingerprint:
        # 矩阵文档按指纹索引, 没有指纹时删除是空操作; 与其假装成功, 不如说清楚(ch347t.cc 同款)。
        print("InstallationCalib: reset ignored - no carFingerprint yet. NOTHING WAS DELETED.", flush=True)
        return
      print("InstallationCalib: recalibration requested, clearing matrix and gravity reference", flush=True)
      self.calib.invalidate_saved()
      # 基准必须一起清: 它是 write-once 的, 留着的话之后每次采集都会被角度校验拒绝,
      # 重置按钮看起来就像坏了。清掉也意味着重新标定后驾驶员要再确认一次水平路面 —— 这正是要点。
      self.calib.clear_reference()
      self.calib.confirm_waiting = False
      self.calib.reset_gravity()
      self.calib.reset_forward()
      self.calib.computed_ = False
      self.calib.pending_ref_frames = 0
      self.publish_state()
    except Exception as e:
      print("InstallationCalib: check_reset_request error: " + str(e), flush=True)

  def check_periodic(self):
    """主循环每 ~1s 调一次: 消费 UI 的重置/确认请求, 跟踪模式变化, 上报状态。"""
    # 先补 latch, 再处理重置: 否则"刚算出矩阵就被要求重置"的这一拍会把状态报成首次而不是重新标定。
    if getattr(self.calib, "saved_loaded_", False) or getattr(self.calib, "loaded_", False):
      self.had_saved_matrix_ever = True
    self.check_reset_request()
    mode = self._load_mode()
    if mode != self.mode:
      self.mode = mode
      print("BYD IMU InstallationCalib: mode -> " + str(mode), flush=True)
    self.calib.check_confirm_up_request()
    self.publish_state()


running = True


def write_calibration_status(state, progress=0, error=None, request_id=None, reason=None, extra=None):
  data = {
    "state": state,
    "progress": int(progress),
    "error": error,
    "updated_unix": int(time.time()),
    "request_id": request_id,
    "reason": reason,
  }
  if extra:
    data.update(extra)
  tmp = CAL_STATUS + ".tmp"
  try:
    with open(tmp, "w", encoding="utf-8") as f:
      json.dump(data, f, sort_keys=True)
      f.write("\n")
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, CAL_STATUS)
  except OSError as e:
    print("Unable to update IMU calibration status: " + str(e), flush=True)


def stop(_sig, _frame):
  global running
  running = False


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)


def finite(value, default=0.0):
  try:
    value = float(value)
    return value if math.isfinite(value) else default
  except (TypeError, ValueError):
    return default


_BYD_MONO_OFFSET_NS = None


def to_mono_ns(raw):
  global _BYD_MONO_OFFSET_NS
  raw = int(raw)
  now_mono = time.monotonic_ns()
  if raw > 10**17:
    raw_ns = raw
  elif raw > 10**14:
    raw_ns = raw * 1000
  else:
    return max(0, now_mono)
  target_mono = max(0, now_mono - 5_000_000)
  sample_offset = raw_ns - target_mono
  if _BYD_MONO_OFFSET_NS is None or abs(sample_offset - _BYD_MONO_OFFSET_NS) > 200_000_000:
    _BYD_MONO_OFFSET_NS = sample_offset
  else:
    _BYD_MONO_OFFSET_NS += (sample_offset - _BYD_MONO_OFFSET_NS) // 100
  return max(0, raw_ns - _BYD_MONO_OFFSET_NS)


def gps_time_ms(raw):
  raw = int(raw)
  if raw > 10**17:
    return raw // 10**6
  if raw > 10**14:
    return raw // 1000
  if raw > 10**11:
    return raw
  return int(time.time() * 1000)


def transform(profile, vector):
  matrix = profile.get("sensor_to_vehicle", [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
  return [sum(float(matrix[i][j]) * vector[j] for j in range(3)) for i in range(3)]


def publish_imu(pm, sample, profile, calib=None):
  ts = to_mono_ns(sample[0])
  accel_scale = float(profile.get("accel_scale_mps2_per_unit", DEFAULT_ACCEL_SCALE))
  gyro_scale = float(profile.get("gyro_scale_rps_per_unit", DEFAULT_GYRO_SCALE))
  bias = profile.get("gyro_bias_sensor_raw", [0.0, 0.0, 0.0])
  gyro_sensor = [(finite(v) - float(bias[i])) * gyro_scale for i, v in enumerate(sample[1:4])]
  accel_sensor = [finite(v) * accel_scale for v in sample[4:7]]
  if calib is not None:
    # InstallationCalibrator must see the raw device frame (same convention as the reference
    # ch347t loop): gyro in rad/s before matrix, accel in m/s^2 before matrix.
    gyro_raw = [finite(v) * gyro_scale for v in sample[1:4]]
    calib.feed(gyro_raw, accel_sensor)
  gx, gy, gz = transform(profile, gyro_sensor)
  ax, ay, az = transform(profile, accel_sensor)
  if calib is not None:
    gx, gy, gz = [float(x) for x in calib.apply([gx, gy, gz])]
    ax, ay, az = [float(x) for x in calib.apply([ax, ay, az])]

  accel = messaging.new_message("accelerometer", valid=True)
  accel.accelerometer.timestamp = ts
  accel.accelerometer.source = SOURCE
  accel.accelerometer.init("acceleration").v = [ax, ay, az]
  pm.send("accelerometer", accel)

  gyro = messaging.new_message("gyroscope", valid=True)
  gyro.gyroscope.timestamp = ts
  gyro.gyroscope.source = SOURCE
  gyro.gyroscope.init("gyroUncalibrated").v = [gx, gy, gz]
  pm.send("gyroscope", gyro)


def publish_gps(pm, row):
  # [carrot] 新 reader 追加 HDOP/VDOP/PDOP/diff_age/station_id；旧 reader 只有14字段
  _base = list(row[:14])
  _ext = list(row) + [float("nan")] * (19 - len(row))
  raw_ts, quality, sat, lon, lat, alt, speed, bearing, eacc, nacc, uacc, ve, vn, vu = _base
  hdop, vdop, pdop, diff_age, station_id = _ext[14:19]
  quality, sat = int(float(quality)), int(float(sat))
  lon, lat = finite(lon, float("nan")), finite(lat, float("nan"))
  has_fix = quality > 0 and sat > 0 and math.isfinite(lon) and math.isfinite(lat) and -180 <= lon <= 180 and -90 <= lat <= 90
  gps = messaging.new_message("gpsLocationExternal", valid=True)
  d = gps.gpsLocationExternal
  d.source = log.GpsLocationData.SensorSource.external
  d.flags = 1 if has_fix else 0
  d.hasFix = has_fix
  d.satelliteCount = max(0, min(127, sat))
  d.latitude = lat if has_fix else 0.0
  d.longitude = lon if has_fix else 0.0
  d.altitude = finite(alt) if has_fix else 0.0
  d.speed = max(0.0, finite(speed)) if has_fix else 0.0
  d.bearingDeg = finite(bearing) % 360.0 if has_fix else 0.0
  d.horizontalAccuracy = math.hypot(finite(eacc), finite(nacc)) if has_fix else 0.0
  d.verticalAccuracy = abs(finite(uacc)) if has_fix else 0.0
  d.speedAccuracy = math.hypot(finite(ve), finite(vn)) if has_fix else 0.0
  d.bearingAccuracyDeg = 0.0
  d.unixTimestampMillis = gps_time_ms(raw_ts)
  d.vNED = [finite(vn), finite(ve), -finite(vu)] if has_fix else [0.0, 0.0, 0.0]
  pm.send("gpsLocationExternal", gps)

  # [carrot] GNSS state for gaode WebUI (RTK mode / satellites / accuracy)
  try:
    _GNSS_STATE = "/run/carrot-byd-nav-live/state.json"
    _q = quality
    _rtk = {1: "SINGLE", 2: "DGPS", 4: "RTK_FIXED", 5: "RTK_FLOAT"}.get(_q, "UNKNOWN(%d)" % _q)
    _st = {
      "position": [lon, lat] if has_fix else None,
      "latitude": round(lat, 7) if has_fix else None,
      "longitude": round(lon, 7) if has_fix else None,
      "speed": round(max(0.0, finite(speed)), 3) if has_fix else 0.0,
      "bearing": round(finite(bearing) % 360.0, 1) if has_fix else None,
      "accuracy": round(math.hypot(finite(eacc), finite(nacc)), 2) if has_fix else None,
      "satellites": int(sat),
      "quality": int(_q),
      "rtk": _rtk,
      "hdop": round(finite(hdop) / 100.0, 2) if 0 <= finite(hdop) < 65535 else None,
      "vdop": round(finite(vdop) / 100.0, 2) if 0 <= finite(vdop) < 65535 else None,
      "pdop": round(finite(pdop) / 100.0, 2) if 0 <= finite(pdop) < 65535 else None,
      "diff_age": round(finite(diff_age), 1) if 0 <= finite(diff_age) < 255 else None,
      "station_id": int(station_id) if finite(station_id) < 65535 else None,
      "fix": bool(has_fix),
      "ts": int(time.time() * 1000),
    }
    import os as _os
    _os.makedirs(_os.path.dirname(_GNSS_STATE), exist_ok=True)
    _tmp = _GNSS_STATE + ".tmp"
    with open(_tmp, "w", encoding="utf-8") as _f:
      json.dump(_st, _f, ensure_ascii=False)
    _os.replace(_tmp, _GNSS_STATE)
  except Exception:
    pass


def _apply_xy_to_profile(current, angle_deg, confidence, samples):
  backup = os.path.join(SENSOR_DIR, "imu_mount.json.bak_xy_" + str(int(time.time())))
  shutil.copy2(os.path.join(SENSOR_DIR, "imu_mount.json"), backup)
  angle = math.radians(angle_deg)
  c, sn = math.cos(angle), math.sin(angle)
  old_x, old_y = current["sensor_to_vehicle"][0], current["sensor_to_vehicle"][1]
  current["sensor_to_vehicle"][0] = [c * old_x[i] + sn * old_y[i] for i in range(3)]
  current["sensor_to_vehicle"][1] = [-sn * old_x[i] + c * old_y[i] for i in range(3)]
  current["xy_calibrated"] = True
  current["xy_status"] = "motion_calibrated"
  current["xy_calibrated_unix"] = int(time.time())
  current["xy_calibration_confidence"] = confidence
  current["xy_calibration_samples"] = int(samples)
  save_profile(current)
  return current


def main():
  env = os.environ.copy()
  env["LD_LIBRARY_PATH"] = "/dimw/lib:" + env.get("LD_LIBRARY_PATH", "")
  env.setdefault("VSOMEIP_CONFIGURATION", "/dimw/config/someip/vsomeip.json")
  env.setdefault("VSOMEIP_APPLICATION_NAME", "byd_openpilot_sensor_bridge")
  proc = subprocess.Popen([READER], stdout=subprocess.PIPE, text=True, bufsize=1, env=env)
  sel = selectors.DefaultSelector()
  sel.register(proc.stdout, selectors.EVENT_READ)
  pm = messaging.PubMaster(["accelerometer", "gyroscope", "gpsLocationExternal"])
  sm = messaging.SubMaster(["carState", "carParams"])

  calib = ImuCalib(Params())
  if calib.matrix_ready():
    print("BYD IMU InstallationCalib: applying saved installation matrix", flush=True)
  else:
    print("BYD IMU InstallationCalib: no saved matrix, online calibration active", flush=True)
  last_confirm_check = 0.0

  profile = load_profile()
  # Stage 1: instant boot when a saved profile already exists.
  publish_ready = profile is not None
  boot_check_done = False
  boot_samples = []
  boot_started = time.monotonic()

  # Stage 2: background stationary drift verification state
  drift_state = "ok"
  drift_deg = 0.0
  consistent_drift_stops = 0
  last_drift_vec = None
  has_driven_since_check = False
  stop_check_active = False
  stop_check_samples = []
  stop_check_started = 0.0
  last_stop_check_done = time.monotonic()
  parked_since = None

  request_state = {}
  try:
    with open(CAL_STATUS, encoding="utf-8") as f:
      request_state = json.load(f)
  except (OSError, ValueError, TypeError):
    pass
  seen_request_id = request_state.get("request_id")

  manual_action = None
  manual_request_id = None
  manual_samples = []
  manual_started = 0.0
  last_manual_status = 0.0

  # Stage 3: XY (Yaw) motion learning (auto or manual)
  xy_learning = False
  xy_auto = False
  xy_request_id = None
  xy_started = 0.0
  xy_last_status = 0.0
  xy_count = xy_positive = xy_negative = 0
  xy_sum_x = xy_sum_y = xy_sum_a = 0.0
  xy_sum_x2 = xy_sum_y2 = xy_sum_a2 = 0.0
  xy_sum_xa = xy_sum_ya = 0.0
  pending_xy_candidate = None

  def reset_xy_accum():
    nonlocal xy_count, xy_positive, xy_negative
    nonlocal xy_sum_x, xy_sum_y, xy_sum_a, xy_sum_x2, xy_sum_y2, xy_sum_a2, xy_sum_xa, xy_sum_ya
    xy_count = xy_positive = xy_negative = 0
    xy_sum_x = xy_sum_y = xy_sum_a = 0.0
    xy_sum_x2 = xy_sum_y2 = xy_sum_a2 = 0.0
    xy_sum_xa = xy_sum_ya = 0.0

  def arm_auto_xy(now_t):
    nonlocal xy_learning, xy_auto, xy_request_id, xy_started, xy_last_status
    if os.environ.get("BYD_LEGACY_XY", "0") != "1":
      return  # superseded by InstallationCalibrator (matrix learns forward/left online)
    if profile and not profile.get("xy_calibrated", False) and not xy_learning and pending_xy_candidate is None and manual_action is None:
      reset_xy_accum()
      xy_learning = True
      xy_auto = True
      xy_request_id = None
      xy_started = now_t
      xy_last_status = now_t
      print("BYD IMU Stage-3 auto XY learning armed (waiting for straight driving)", flush=True)
      write_calibration_status("completed", 100, reason="drift_suspect" if drift_state == "suspect" else "profile_valid", extra=build_extra())

  def build_extra(extra=None):
    out = {
      "xy_calibrated": bool(profile and profile.get("xy_calibrated", False)),
      "xy_status": (profile or {}).get("xy_status", "provisional_sensor_x_forward"),
      "xy_auto_armed": bool(xy_learning and xy_auto),
      "xy_samples": int(xy_count),
      "drift_state": drift_state,
      "drift_deg": round(float(drift_deg), 2),
      "drift_stops": int(consistent_drift_stops),
    }
    if profile and profile.get("xy_calibration_confidence") is not None:
      out["xy_confidence"] = round(float(profile["xy_calibration_confidence"]), 3)
    if pending_xy_candidate:
      out["candidate_yaw_correction_deg"] = round(float(pending_xy_candidate["angle_deg"]), 2)
      out["confidence"] = round(float(pending_xy_candidate["confidence"]), 3)
      out["auto_apply_on_stop"] = True
    if extra:
      out.update(extra)
    return out

  latest_imu = None
  imu_arrival = 0.0
  last_imu_ts = None
  next_pub = time.monotonic()
  last_gps_ts = None

  if publish_ready:
    print("BYD sensor bridge started; Stage-1 instant boot active, Stage-2 self-check running in background", flush=True)
    write_calibration_status("completed", 100, reason="instant_boot_reused", extra=build_extra())
  else:
    print("BYD sensor bridge started; no saved profile, collecting initial static calibration", flush=True)
    write_calibration_status("static_checking", 0, extra=build_extra())

  try:
    while running and proc.poll() is None:
      now = time.monotonic()

      if publish_ready:
        try:
          with open(CAL_REQUEST, encoding="utf-8") as f:
            request = json.load(f)
          request_id = str(request.get("request_id", ""))
          action = request.get("action")
          if request_id and request_id != seen_request_id:
            seen_request_id = request_id
            if action == "cancel":
              manual_action = None
              manual_samples = []
              xy_learning = False
              xy_auto = False
              pending_xy_candidate = None
              write_calibration_status("cancelled", 0, request_id=request_id, extra=build_extra())
              print("BYD IMU calibration/learning cancelled", flush=True)
            elif action in ("check", "reset"):
              manual_action = action
              manual_request_id = request_id
              manual_samples = []
              manual_started = now
              last_manual_status = 0.0
              xy_learning = False
              xy_auto = False
              pending_xy_candidate = None
              write_calibration_status("static_collecting", 0, request_id=request_id, extra=build_extra())
              print("BYD IMU manual static calibration requested: " + action, flush=True)
            elif action == "xy_learning":
              reset_xy_accum()
              xy_learning = True
              xy_auto = False
              xy_request_id = request_id
              xy_started = now
              xy_last_status = 0.0
              pending_xy_candidate = None
              manual_action = None
              write_calibration_status("dynamic_collecting", 0, request_id=request_id,
                                       reason="waiting_for_straight_can_acceleration", extra=build_extra())
              print("BYD IMU manual X/Y motion learning armed", flush=True)
            elif action == "apply_xy":
              try:
                cand = pending_xy_candidate
                if cand is None:
                  with open(CAL_STATUS, encoding="utf-8") as f:
                    st = json.load(f)
                  cand = {
                    "angle_deg": float(st["candidate_yaw_correction_deg"]),
                    "confidence": float(st["confidence"]),
                    "samples": int(st.get("samples", 0)),
                  }
                current = load_profile()
                if current is None or cand["confidence"] < MANUAL_XY_CONFIDENCE:
                  raise ValueError("no_valid_xy_candidate")
                profile = _apply_xy_to_profile(current, cand["angle_deg"], cand["confidence"], cand["samples"])
                pending_xy_candidate = None
                xy_learning = False
                xy_auto = False
                write_calibration_status("completed", 100, request_id=request_id,
                                         reason="xy_motion_candidate_applied", extra=build_extra())
                print("BYD IMU X/Y candidate applied manually", flush=True)
              except (OSError, ValueError, KeyError, TypeError) as e:
                write_calibration_status("failed", 0, error=str(e), request_id=request_id, extra=build_extra())
        except (OSError, ValueError, TypeError):
          pass

      if boot_check_done:
        arm_auto_xy(now)

      sm.update(0)
      if sm.updated["carParams"] and sm.valid["carParams"]:
        calib.set_fingerprint(sm["carParams"].carFingerprint)
      if sm.updated["carState"] and sm.valid["carState"]:
        cs_upd = sm["carState"]
        calib.feed_car_state(finite(cs_upd.vEgo), finite(cs_upd.aEgo), finite(cs_upd.steeringAngleDeg))
      if now - last_confirm_check >= 1.0:
        calib.check_periodic()
        last_confirm_check = now
      car_valid = bool(sm.valid["carState"])
      v_ego = finite(sm["carState"].vEgo) if car_valid else 0.0
      if car_valid:
        if v_ego >= 3.0:
          has_driven_since_check = True
          parked_since = None
          if stop_check_active:
            stop_check_active = False
            stop_check_samples = []
        elif abs(v_ego) < 0.2:
          if parked_since is None:
            parked_since = now
        else:
          parked_since = None

      # Stage-3 auto-apply ready XY candidate on safe stop
      if pending_xy_candidate is not None and parked_since is not None and (now - parked_since) >= 1.0 and profile is not None:
        try:
          cand = pending_xy_candidate
          profile = _apply_xy_to_profile(profile, cand["angle_deg"], cand["confidence"], cand["samples"])
          pending_xy_candidate = None
          xy_learning = False
          xy_auto = False
          write_calibration_status("completed", 100, reason="xy_auto_applied",
                                   extra=build_extra({"applied_yaw_deg": round(cand["angle_deg"], 2)}))
          print("BYD IMU Stage-3 X/Y auto-applied while parked: %.2f deg (conf=%.2f)" % (cand["angle_deg"], cand["confidence"]), flush=True)
        except OSError as e:
          print("BYD IMU Stage-3 auto-apply failed: " + str(e), flush=True)

      # Stage-2 post-drive stationary drift check
      if (boot_check_done and profile is not None and has_driven_since_check and not stop_check_active
          and manual_action is None and parked_since is not None and (now - parked_since) >= 1.5
          and (now - last_stop_check_done) >= 30.0):
        stop_check_active = True
        stop_check_samples = []
        stop_check_started = now

      # Stage-3 XY straight-line motion correlation
      if xy_learning and sm.updated["carState"] and car_valid and latest_imu is not None and profile:
        cs = sm["carState"]
        car_ts = int(sm.logMonoTime["carState"])
        imu_ts = to_mono_ns(latest_imu[0])
        a_ego = finite(cs.aEgo)
        yaw_rate = finite(cs.yawRate)
        steering = finite(cs.steeringAngleDeg)
        if abs(car_ts - imu_ts) <= 50_000_000 and v_ego >= 3.0 and abs(yaw_rate) <= 0.05 and abs(steering) <= 7.0 and 0.28 <= abs(a_ego) <= 2.5:
          accel_scale = float(profile.get("accel_scale_mps2_per_unit", DEFAULT_ACCEL_SCALE))
          accel_sensor = [finite(v) * accel_scale for v in latest_imu[4:7]]
          ax, ay, _ = transform(profile, accel_sensor)
          xy_count += 1
          xy_positive += int(a_ego >= 0.28)
          xy_negative += int(a_ego <= -0.28)
          xy_sum_x += ax; xy_sum_y += ay; xy_sum_a += a_ego
          xy_sum_x2 += ax * ax; xy_sum_y2 += ay * ay; xy_sum_a2 += a_ego * a_ego
          xy_sum_xa += ax * a_ego; xy_sum_ya += ay * a_ego
        elapsed_xy = now - xy_started
        if now - xy_last_status >= 1.5:
          progress = min(95, int(xy_count * 95 / 600))
          if (not xy_auto) or xy_count > 0:
            write_calibration_status("dynamic_collecting" if not xy_auto else "completed",
                                     progress if not xy_auto else 100,
                                     request_id=xy_request_id,
                                     reason="xy_auto_learning" if xy_auto else "waiting_for_straight_can_acceleration",
                                     extra=build_extra({"xy_progress": progress,
                                                        "positive_samples": xy_positive,
                                                        "negative_samples": xy_negative}))
          xy_last_status = now
        if (not xy_auto) and elapsed_xy > 1800:
          xy_learning = False
          write_calibration_status("failed", 0, error="motion_learning_timeout", request_id=xy_request_id, extra=build_extra())
        elif xy_count >= 600 and elapsed_xy >= 12.0 and xy_positive >= 60 and xy_negative >= 60:
          n = float(xy_count)
          cov_x = xy_sum_xa - xy_sum_x * xy_sum_a / n
          cov_y = xy_sum_ya - xy_sum_y * xy_sum_a / n
          var_x = max(0.0, xy_sum_x2 - xy_sum_x * xy_sum_x / n)
          var_y = max(0.0, xy_sum_y2 - xy_sum_y * xy_sum_y / n)
          var_a = max(0.0, xy_sum_a2 - xy_sum_a * xy_sum_a / n)
          corr_x = cov_x / math.sqrt(var_x * var_a) if var_x * var_a > 1e-9 else 0.0
          corr_y = cov_y / math.sqrt(var_y * var_a) if var_y * var_a > 1e-9 else 0.0
          confidence = min(1.0, math.hypot(corr_x, corr_y))
          req_conf = AUTO_XY_CONFIDENCE if xy_auto else MANUAL_XY_CONFIDENCE
          if confidence >= req_conf and math.hypot(cov_x, cov_y) > 1e-6:
            angle_deg = math.degrees(math.atan2(cov_y, cov_x))
            xy_learning = False
            pending_xy_candidate = {"angle_deg": angle_deg, "confidence": confidence, "samples": xy_count}
            write_calibration_status("candidate_ready", 100, request_id=xy_request_id,
                                     reason="straight_acceleration_correlation",
                                     extra=build_extra({"samples": xy_count,
                                                        "positive_samples": xy_positive,
                                                        "negative_samples": xy_negative}))
            print("BYD IMU X/Y candidate ready (%.2f deg, conf=%.2f); will apply when parked" % (angle_deg, confidence), flush=True)

      timeout = max(0.0, min(0.02, next_pub - now))
      for key, _ in sel.select(timeout):
        line = key.fileobj.readline()
        if not line:
          continue
        parts = line.strip().split(",")
        try:
          if parts[0] == "I" and len(parts) >= 11 and int(parts[8]) == 0:
            sample = [parts[1]] + [float(v) for v in parts[2:8]]
            latest_imu = sample
            imu_arrival = time.monotonic()

            if not boot_check_done:
              boot_samples.append(sample)
              elapsed = imu_arrival - boot_started
              if len(boot_samples) >= 180 and elapsed >= 2.0:
                if profile is None:
                  updated, reason = calibrate_stationary(boot_samples, None, DEFAULT_GYRO_SCALE)
                  if updated is not None:
                    profile = updated
                    save_profile(updated)
                    publish_ready = True
                    boot_check_done = True
                    write_calibration_status("completed", 100, reason="initial_calibrated", extra=build_extra())
                    print("BYD IMU initial static calibration saved", flush=True)
                  elif elapsed >= 6.0:
                    publish_ready = True
                    boot_check_done = True
                    write_calibration_status("failed", 0, error=reason, extra=build_extra())
                else:
                  ev = evaluate_stationary(boot_samples, profile)
                  if ev["ok"]:
                    boot_check_done = True
                    drift_deg = ev["angle_deg"]
                    if not ev["scale_matches"] or drift_deg > DRIFT_REMOUNT_DEG:
                      backup = os.path.join(SENSOR_DIR, "imu_mount.json.bak_remount_" + str(int(time.time())))
                      try:
                        shutil.copy2(os.path.join(SENSOR_DIR, "imu_mount.json"), backup)
                      except OSError:
                        pass
                      updated, _ = calibrate_stationary(boot_samples, profile, DEFAULT_GYRO_SCALE, force_recalibrate=True)
                      if updated is not None:
                        profile = updated
                        save_profile(updated)
                        calib.invalidate_saved()
                        drift_state = "remount_recalibrated"
                        drift_deg = 0.0
                        consistent_drift_stops = 0
                        last_drift_vec = None
                        write_calibration_status("completed", 100, reason="remount_recalibrated", extra=build_extra())
                        print("BYD IMU boot check detected >8 deg remount (%.2f deg); auto-recalibrated & armed XY" % ev["angle_deg"], flush=True)
                    elif drift_deg > DRIFT_OK_DEG:
                      drift_state = "suspect"
                      consistent_drift_stops = 1
                      last_drift_vec = (ev["d_roll_deg"], ev["d_pitch_deg"])
                      write_calibration_status("completed", 100, reason="drift_suspect", extra=build_extra())
                      print("BYD IMU boot check: %.2f deg tilt difference (slope or slight shift); keeping saved profile" % drift_deg, flush=True)
                    else:
                      drift_state = "ok"
                      consistent_drift_stops = 0
                      last_drift_vec = None
                      write_calibration_status("completed", 100, reason="profile_valid", extra=build_extra())
                      print("BYD IMU boot self-check passed (%.2f deg <= 2 deg); saved profile unchanged" % drift_deg, flush=True)
                  elif elapsed >= 6.0:
                    boot_check_done = True
                    write_calibration_status("completed", 100, reason="boot_moving_reused", extra=build_extra())
                    print("BYD IMU boot moving (%s); retained saved profile unchanged" % ev.get("reason"), flush=True)

            if stop_check_active and manual_action is None:
              stop_check_samples.append(sample)
              sc_elapsed = imu_arrival - stop_check_started
              if len(stop_check_samples) >= 180 and sc_elapsed >= 2.0:
                samples_copy = list(stop_check_samples)
                ev = evaluate_stationary(samples_copy, profile)
                stop_check_active = False
                stop_check_samples = []
                last_stop_check_done = imu_arrival
                has_driven_since_check = False
                if ev["ok"]:
                  drift_deg = ev["angle_deg"]
                  if drift_deg > DRIFT_REMOUNT_DEG:
                    backup = os.path.join(SENSOR_DIR, "imu_mount.json.bak_remount_" + str(int(time.time())))
                    try:
                      shutil.copy2(os.path.join(SENSOR_DIR, "imu_mount.json"), backup)
                    except OSError:
                      pass
                    updated, _ = calibrate_stationary(samples_copy, profile, DEFAULT_GYRO_SCALE, force_recalibrate=True)
                    if updated is not None:
                      profile = updated
                      save_profile(updated)
                      calib.invalidate_saved()
                      drift_state = "remount_recalibrated"
                      drift_deg = 0.0
                      consistent_drift_stops = 0
                      last_drift_vec = None
                      write_calibration_status("completed", 100, reason="remount_recalibrated", extra=build_extra())
                  elif drift_deg > DRIFT_OK_DEG:
                    cur_vec = (ev["d_roll_deg"], ev["d_pitch_deg"])
                    if last_drift_vec is not None and math.hypot(cur_vec[0] - last_drift_vec[0], cur_vec[1] - last_drift_vec[1]) <= DRIFT_REPEAT_TOL_DEG:
                      consistent_drift_stops += 1
                    else:
                      consistent_drift_stops = 1
                    last_drift_vec = cur_vec
                    if consistent_drift_stops >= 2:
                      backup = os.path.join(SENSOR_DIR, "imu_mount.json.bak_drift_" + str(int(time.time())))
                      try:
                        shutil.copy2(os.path.join(SENSOR_DIR, "imu_mount.json"), backup)
                      except OSError:
                        pass
                      updated, _ = calibrate_stationary(samples_copy, profile, DEFAULT_GYRO_SCALE, force_recalibrate=True)
                      if updated is not None:
                        profile = updated
                        save_profile(updated)
                        calib.invalidate_saved()
                        drift_state = "ok"
                        drift_deg = 0.0
                        consistent_drift_stops = 0
                        last_drift_vec = None
                        write_calibration_status("completed", 100, reason="drift_confirmed_recalibrated", extra=build_extra())
                        print("BYD IMU Stage-2 confirmed persistent mount shift across 2 stops; recalibrated & armed XY", flush=True)
                    else:
                      drift_state = "suspect"
                      write_calibration_status("completed", 100, reason="drift_suspect", extra=build_extra())
                  else:
                    drift_state = "ok"
                    consistent_drift_stops = 0
                    last_drift_vec = None
                    write_calibration_status("completed", 100, reason="profile_valid", extra=build_extra())
              elif sc_elapsed >= 5.0:
                stop_check_active = False
                stop_check_samples = []
                last_stop_check_done = imu_arrival

            if publish_ready and manual_action:
              manual_samples.append(sample)
              manual_elapsed = imu_arrival - manual_started
              progress = min(95, int(len(manual_samples) * 95 / 180))
              if imu_arrival - last_manual_status >= 0.4:
                write_calibration_status("static_collecting", progress, request_id=manual_request_id, extra=build_extra())
                last_manual_status = imu_arrival
              if len(manual_samples) >= 180 and manual_elapsed >= 2.0:
                previous = load_profile()
                if manual_action == "reset" and previous:
                  backup = os.path.join(SENSOR_DIR, "imu_mount.json.bak_reset_" + str(int(time.time())))
                  try:
                    shutil.copy2(os.path.join(SENSOR_DIR, "imu_mount.json"), backup)
                  except OSError as e:
                    write_calibration_status("failed", 0, error="profile_backup_failed: " + str(e),
                                             request_id=manual_request_id, extra=build_extra())
                    manual_action = None
                    continue
                updated, reason = calibrate_stationary(
                  manual_samples,
                  None if manual_action == "reset" else previous,
                  DEFAULT_GYRO_SCALE,
                  force_recalibrate=(manual_action == "check"),
                )
                if updated is None:
                  if manual_elapsed >= 6.0:
                    write_calibration_status("failed", 0, error=reason, request_id=manual_request_id, extra=build_extra())
                    manual_action = None
                    manual_samples = []
                else:
                  save_profile(updated)
                  profile = updated
                  if manual_action == "reset":
                    calib.invalidate_saved()
                  drift_state = "ok"
                  drift_deg = 0.0
                  consistent_drift_stops = 0
                  last_drift_vec = None
                  write_calibration_status("completed", 100, request_id=manual_request_id,
                                           reason="manual_" + manual_action + "_done", extra=build_extra())
                  print("BYD IMU manual %s completed; XY=%s" % (manual_action, updated["xy_status"]), flush=True)
                  manual_action = None
                  manual_samples = []
                  arm_auto_xy(imu_arrival)
          elif parts[0] == "G" and len(parts) >= 15:
            vals = parts[1:20] if len(parts) >= 20 else parts[1:15]
            if vals[0] != last_gps_ts:
              publish_gps(pm, vals)
              last_gps_ts = vals[0]
        except (ValueError, IndexError, OverflowError):
          continue

      now = time.monotonic()
      if now >= next_pub:
        if latest_imu is not None and now - imu_arrival <= 0.2 and publish_ready:
          ts = latest_imu[0]
          if ts != last_imu_ts:
            publish_imu(pm, latest_imu, profile or {}, calib)
            last_imu_ts = ts
        next_pub = now + PERIOD
  finally:
    if proc.poll() is None:
      proc.terminate()
      try:
        proc.wait(timeout=3)
      except subprocess.TimeoutExpired:
        proc.kill()
    sel.close()
  return proc.returncode or 0


if __name__ == "__main__":
  raise SystemExit(main())
