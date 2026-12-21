#!/usr/bin/env python3
"""Persistent, conservative 3-stage calibration for the BYD six-axis IMU."""
import json
import math
import os
import statistics
import time

PROFILE_PATH = os.environ.get("BYD_IMU_PROFILE", "/userdata/cambridge/sensors/imu_mount.json")
G0 = 9.80665
IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]


def load_profile():
  try:
    with open(PROFILE_PATH, encoding="utf-8") as f:
      p = json.load(f)
    if p.get("version") != 1 or len(p.get("sensor_to_vehicle", [])) != 3:
      return None
    if any(len(row) != 3 for row in p["sensor_to_vehicle"]):
      return None
    return p
  except (OSError, ValueError, TypeError):
    return None


def save_profile(profile):
  os.makedirs(os.path.dirname(PROFILE_PATH), exist_ok=True)
  tmp = PROFILE_PATH + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(profile, f, indent=2, sort_keys=True)
    f.write("\n")
    f.flush()
    os.fsync(f.fileno())
  os.chmod(tmp, 0o644)
  os.replace(tmp, PROFILE_PATH)


def _mean_vec(vectors):
  return [statistics.fmean(v[i] for v in vectors) for i in range(3)]


def _norm(v):
  return math.sqrt(sum(x * x for x in v))


def _unit(v):
  n = _norm(v)
  if n < 1e-9:
    raise ValueError("zero vector")
  return [x / n for x in v]


def _dot(a, b):
  return sum(x * y for x, y in zip(a, b))


def _cross(a, b):
  return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _mat_vec(m, v):
  return [_dot(row, v) for row in m]


def _mat_mul(a, b):
  bt = list(zip(*b))
  return [[_dot(row, col) for col in bt] for row in a]


def _rotation_between(a, b):
  """Smallest 3D rotation taking unit vector a to unit vector b."""
  a, b = _unit(a), _unit(b)
  v = _cross(a, b)
  c = max(-1.0, min(1.0, _dot(a, b)))
  s = _norm(v)
  if s < 1e-8:
    if c > 0:
      return IDENTITY
    axis = _unit(_cross(a, [1.0, 0.0, 0.0] if abs(a[0]) < 0.8 else [0.0, 1.0, 0.0]))
    return [[2 * axis[i] * axis[j] - (1.0 if i == j else 0.0) for j in range(3)] for i in range(3)]
  k = [[0.0, -v[2], v[1]], [v[2], 0.0, -v[0]], [-v[1], v[0], 0.0]]
  k2 = _mat_mul(k, k)
  return [[(1.0 if i == j else 0.0) + k[i][j] + k2[i][j] * ((1.0 - c) / (s * s)) for j in range(3)] for i in range(3)]


def _inspect_stationary(samples):
  if len(samples) < 180:
    return None, "too_few_samples"
  gyro_raw = [[float(s[i]) for i in range(1, 4)] for s in samples]
  accel_raw = [[float(s[i]) for i in range(4, 7)] for s in samples]
  accel_norms = [_norm(v) for v in accel_raw]
  norm_med = statistics.median(accel_norms)
  if 0.75 <= norm_med <= 1.25:
    accel_scale = G0
    unit_name = "g"
  elif 7.0 <= norm_med <= 12.5:
    accel_scale = 1.0
    unit_name = "m/s2"
  else:
    return None, "accel_units_unrecognized"

  accel_norm_sd = statistics.pstdev(accel_norms) * accel_scale
  gyro_sd = max(statistics.pstdev([v[i] for v in gyro_raw]) for i in range(3))
  if accel_norm_sd > 0.8 or gyro_sd > 2.5:
    return None, "vehicle_not_stationary"

  gravity_sensor = [x * accel_scale for x in _mean_vec(accel_raw)]
  gravity_mag = _norm(gravity_sensor)
  if not 8.5 <= gravity_mag <= 11.2:
    return None, "gravity_magnitude_out_of_range"
  return {
    "gyro_raw": gyro_raw,
    "accel_scale": accel_scale,
    "unit_name": unit_name,
    "accel_norm_sd": accel_norm_sd,
    "gyro_sd": gyro_sd,
    "gravity_sensor": gravity_sensor,
    "gravity_mag": gravity_mag,
    "up_sensor": _unit(gravity_sensor),
    "count": len(samples),
  }, "ok"


def evaluate_stationary(samples, previous):
  """Non-destructive check of stationary IMU samples against a saved profile."""
  info, reason = _inspect_stationary(samples)
  if info is None:
    return {"ok": False, "reason": reason}
  if not previous:
    return {"ok": True, "has_previous": False, "angle_deg": 0.0, "d_roll_deg": 0.0, "d_pitch_deg": 0.0, "scale_matches": True}
  rotation = [[float(x) for x in row] for row in previous["sensor_to_vehicle"]]
  current_up = _unit(_mat_vec(rotation, info["up_sensor"]))
  angle_deg = math.degrees(math.acos(max(-1.0, min(1.0, current_up[2]))))
  d_pitch_deg = math.degrees(math.atan2(current_up[0], current_up[2]))
  d_roll_deg = math.degrees(math.atan2(current_up[1], current_up[2]))
  previous_scale = float(previous.get("accel_scale_mps2_per_unit", info["accel_scale"]))
  scale_matches = abs(previous_scale - info["accel_scale"]) <= max(0.02, previous_scale * 0.01)
  return {
    "ok": True,
    "has_previous": True,
    "angle_deg": angle_deg,
    "d_roll_deg": d_roll_deg,
    "d_pitch_deg": d_pitch_deg,
    "scale_matches": scale_matches,
  }


def calibrate_stationary(samples, previous=None, gyro_scale=math.pi / 180.0, force_recalibrate=False):
  """samples are [timestamp, gx, gy, gz, ax, ay, az] in vendor units."""
  info, reason = _inspect_stationary(samples)
  if info is None:
    return None, reason

  up_sensor = info["up_sensor"]
  accel_scale = info["accel_scale"]
  xy_calibrated = False

  if previous:
    rotation = [[float(x) for x in row] for row in previous["sensor_to_vehicle"]]
    current_up = _unit(_mat_vec(rotation, up_sensor))
    angle_deg = math.degrees(math.acos(max(-1.0, min(1.0, current_up[2]))))
    previous_scale = float(previous.get("accel_scale_mps2_per_unit", accel_scale))
    scale_matches = abs(previous_scale - accel_scale) <= max(0.02, previous_scale * 0.01)
    if not force_recalibrate and angle_deg <= 8.0 and scale_matches:
      return previous, "profile_valid"
    if force_recalibrate or angle_deg > 8.0:
      correction = _rotation_between(current_up, [0.0, 0.0, 1.0])
      rotation = _mat_mul(correction, rotation)
      orientation_status = "gravity_corrected"
      xy_status = "pending_motion_learning"
      xy_calibrated = False
    else:
      orientation_status = "accel_scale_corrected"
      xy_status = previous.get("xy_status", "provisional_sensor_x_forward")
      xy_calibrated = bool(previous.get("xy_calibrated", False))
  else:
    forward = [1.0 - up_sensor[0] * up_sensor[0], -up_sensor[0] * up_sensor[1], -up_sensor[0] * up_sensor[2]]
    if _norm(forward) < 0.2:
      forward = [-up_sensor[1] * up_sensor[0], 1.0 - up_sensor[1] * up_sensor[1], -up_sensor[1] * up_sensor[2]]
    forward = _unit(forward)
    left = _unit(_cross(up_sensor, forward))
    rotation = [forward, left, up_sensor]
    orientation_status = "gravity_calibrated"
    xy_status = "provisional_sensor_x_forward"
    xy_calibrated = False

  bias = _mean_vec(info["gyro_raw"])
  profile = {
    "version": 1,
    "created_unix": (previous or {}).get("created_unix", int(time.time())),
    "checked_unix": int(time.time()),
    "sensor_to_vehicle": rotation,
    "accel_scale_mps2_per_unit": accel_scale,
    "accel_input_unit": info["unit_name"],
    "gyro_scale_rps_per_unit": gyro_scale,
    "gyro_bias_sensor_raw": bias,
    "gravity_sensor_mps2": info["gravity_sensor"],
    "gravity_magnitude_mps2": info["gravity_mag"],
    "stationary_samples": info["count"],
    "stationary_accel_norm_std_mps2": info["accel_norm_sd"],
    "stationary_gyro_std_raw": info["gyro_sd"],
    "orientation_status": orientation_status,
    "xy_status": xy_status,
    "xy_calibrated": xy_calibrated,
    "calibration_policy": "3stage_instant_boot_drift_guard_auto_xy",
  }
  return profile, "ok"
