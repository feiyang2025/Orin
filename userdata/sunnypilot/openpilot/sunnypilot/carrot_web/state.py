"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
"""Compact HUD state for the sunnypilot Vision page.

The browser only needs a handful of numbers, so we read the latest sample of a
few conflated cereal topics and flatten them into one small JSON document. This
keeps the page independent of capnp and the full cereal schema: the video flows
over WebRTC and this snapshot is polled over plain HTTP.
"""


import glob
import json
import logging
import math
import threading
import time
from typing import Any

import numpy as np

log = logging.getLogger("carrot_web")

# Order matters only for readability of the snapshot while debugging.
SERVICES = (
  "carState",
  "selfdriveState",
  "selfdriveStateSP",
  "radarState",
  "deviceState",
  "pandaState",
  "longitudinalPlanSP",
  "controlsState",
  "carControl",
  "carOutput",
  "carParams",
  "liveMapDataSP",
  "onroadEvents",
  "modelV2",
  "modelDataV2SP",
  "gpsLocation",
  "gpsLocationExternal",
  "gpsLocationSP",
  "narrowRoadCameraState",
  "extrinsicsCalibration",
  "bydNavInfo",
  "bydHdLocalization",
)

# The stock camera has no calibrated intrinsics of its own; these are the
# fallbacks the on-device UI and modeld also use.
# Fallbacks for a machine that cannot look the device camera up: the tici road
# camera, the same one openpilot's simulator maps ("pc", "unknown") onto.
FALLBACK_CAMERA = (1928, 1208)
FALLBACK_INTRINSICS = ((2648.0, 0.0, 964.0), (0.0, 2648.0, 604.0), (0.0, 0.0, 1.0))
DEFAULT_HEIGHT = 1.22  # calib frame origin above the road, same as HEIGHT_INIT
_CAMERA_TTL = 5.0
CALIBRATED = 1  # cereal ExtrinsicsCalibration.Status.calibrated
MS_TO_KPH = 3.6
MS_TO_MPH = 2.23694
KM_TO_MILE = 0.621371

# selfdrive/ui/onroad/{augmented_road_view,model_renderer}.py: the narrow road
# stream is drawn at 1.1x into the content rect, and the model is cut off at the
# distances below before being turned into polygons.
AR_ZOOM = 1.1
INF_POINT = (1000.0, 0.0, 0.0)
MIN_DRAW_DISTANCE = 10.0
MAX_DRAW_DISTANCE = 100.0
LANE_LINE_WIDTHS = (0.025, 0.025, 0.025, 0.025)
ROAD_EDGE_WIDTH = 0.025
PATH_HALF_WIDTH = {"active": 0.9, "idle": 0.40}

# cached by _version(); None means "not read yet"
_VERSION: str | None = None


class _FirstOrderFilter:
  """common.filter_simple.FirstOrderFilter, with the poll interval measured here."""

  def __init__(self, value: float, rc: float) -> None:
    self.x = value
    self.rc = rc
    self._at: float | None = None

  def update(self, value: float) -> float:
    now = time.monotonic()
    dt = 1.0 / 30.0 if self._at is None else min(max(now - self._at, 1e-3), 0.5)
    self._at = now
    alpha = dt / (self.rc + dt)
    self.x = (1.0 - alpha) * self.x + alpha * value
    return self.x


# Band width eases between 0.4 m and 0.9 m when lateral control comes up.
_path_width = _FirstOrderFilter(PATH_HALF_WIDTH["idle"], 0.1)
_camera_cache: dict[tuple[str, str], tuple[float, tuple[int, int, Any]]] = {}

# UI toggles that live in Params, mirroring what UIStateSP.update_params reads with
# the defaults from common/params_keys.h, so an untouched device looks the same here.
DEFAULT_UI = {
  "isMetric": False,
  "speedLimitMode": 1,
  "rocketFuel": False,
  "torqueBar": False,
  "rainbowPath": False,
  "blindSpot": False,
  "turnSignals": False,
  "roadName": False,
  "standstillTimer": False,
  "hideVEgoUI": False,
  "chevronInfo": 4,
  "cameraOffset": 0.0,
  "alphaLongitudinalEnabled": False,
}


def _read(obj: Any, *path: str, default: Any = None) -> Any:
  cur = obj
  for key in path:
    if cur is None:
      return default
    if isinstance(cur, dict):
      cur = cur.get(key)
    else:
      cur = getattr(cur, key, None)
  return default if cur is None else cur


def _number(value: Any, default: float = 0.0) -> float:
  try:
    return float(value)
  except (TypeError, ValueError):
    return default


def _text(value: Any) -> str:
  if value is None:
    return ""
  if isinstance(value, str):
    return value
  # capnp enum readers expose the enumerant name through .raw or as a string
  raw = getattr(value, "raw", None)
  if isinstance(raw, str):
    return raw
  return str(value)


_orin_temp_cache: tuple[float, float | None] = (0.0, None)

_arc_meta_cache: tuple[float, dict[str, Any]] = (0.0, {})


def _read_param_short(name: str) -> str:
  try:
    with open(f"/applog/sunnypilot/params/d/{name}", "r", encoding="utf-8", errors="ignore") as f:
      return f.read(128).strip()
  except Exception:
    return ""


def _format_year_range(years: Any) -> str:
  if isinstance(years, str) and years.strip():
    return years.strip()
  if isinstance(years, list) and years:
    ys = sorted(str(y).strip() for y in years if str(y).strip())
    if not ys:
      return ""
    if len(ys) == 1 or ys[0] == ys[-1]:
      return ys[0]
    a, b = ys[0], ys[-1]
    if len(a) == 4 and len(b) == 4 and a[:2] == b[:2]:
      return f"{a}-{b[2:]}"
    return f"{a}-{b}"
  return ""


def _arc_meta() -> dict[str, Any]:
  global _arc_meta_cache
  now = time.monotonic()
  if now - _arc_meta_cache[0] < 2.5 and _arc_meta_cache[1]:
    return _arc_meta_cache[1]
  gap_raw = _read_param_short("LongitudinalPersonality")
  gap_val: int | None = None
  if gap_raw.isdigit():
    gap_val = max(0, min(3, int(gap_raw)))
  v_make = ""
  v_year = ""
  v_title = ""
  try:
    with open("/applog/sunnypilot/params/d/CarPlatformBundle", "r", encoding="utf-8", errors="ignore") as f:
      b = json.loads(f.read(2048))
    if isinstance(b, dict):
      v_make = str(b.get("make") or b.get("brand") or "").strip()
      v_year = _format_year_range(b.get("year"))
      model = str(b.get("model") or "").strip()
      name = str(b.get("name") or "").strip()
      if v_make and model:
        v_title = f"{v_make} {model}"
      elif name:
        v_title = name
      elif b.get("platform"):
        v_title = str(b.get("platform")).replace("_", " ")
  except Exception:
    pass
  meta = {
    "vehicleBranch": _read_param_short("GitBranch"),
    "vehicleModel": _read_param_short("PcModelName"),
    "followGap": gap_val,
    "vehicleMake": v_make,
    "vehicleYear": v_year,
    "vehicleTitle": v_title,
  }
  _arc_meta_cache = (now, meta)
  return meta




def _orin_cpu_temp_c() -> float | None:
  """Read Orin CPU-therm (or hottest thermal zone) from sysfs when deviceState.cpuTempC is absent."""
  global _orin_temp_cache
  now = time.monotonic()
  if now - _orin_temp_cache[0] < 2.0:
    return _orin_temp_cache[1]
  best: float | None = None
  cpu_val: float | None = None
  try:
    for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
      try:
        raw = float(open(p).read().strip())
        c = raw / 1000.0 if raw > 200.0 else raw
        if not (0.0 < c < 140.0):
          continue
        ty = ""
        try:
          ty = open(p.replace("/temp", "/type")).read().strip().lower()
        except Exception:
          pass
        if "cpu" in ty:
          cpu_val = c
        if best is None or c > best:
          best = c
      except Exception:
        continue
  except Exception:
    pass
  val = round(cpu_val if cpu_val is not None else best, 1) if (cpu_val is not None or best is not None) else None
  _orin_temp_cache = (now, val)
  return val


def _hottest(value: Any) -> float | None:
  """Some deviceState temperatures are per-core lists; report the hottest."""
  if value is None or isinstance(value, (int, float)):
    return value
  if isinstance(value, (str, bytes)):
    return None
  # capnp list readers are iterable but are not Python lists.
  try:
    readings = [float(item) for item in value if item is not None]
  except (TypeError, ValueError):
    return None
  return max(readings) if readings else None


def _avg(value: Any) -> float | None:
  """Same as _hottest, but the mean; deviceState.cpuUsagePercent is per core."""
  if value is None or isinstance(value, (int, float)):
    return value
  if isinstance(value, (str, bytes)):
    return None
  try:
    readings = [float(item) for item in value if item is not None]
  except (TypeError, ValueError):
    return None
  return round(sum(readings) / len(readings), 1) if readings else None


def _pct(value: Any) -> float:
  """A percentage that reports -1 when the device never published it."""
  return -1.0 if value is None else round(_number(value), 1)


def _sat_count(gps: Any) -> int:
  """Satellites in the raw ublox fix, or -1 when the topic is not present."""
  value = _read(gps, "satelliteCount")
  return int(value) if value is not None and int(value) > 0 else -1


def _panda_voltage(panda: Any) -> float:
  """Panda supply voltage in volts; cereal reports millivolts."""
  value = _read(panda, "voltage")
  if value is None:
    return -1.0
  millivolts = _number(value)
  return round(millivolts / 1000.0, 1) if millivolts > 0 else -1.0


def _ambient_temp(device: Any) -> float:
  """Outside temperature when the device publishes one; -999 means 'hide it'.

  ``ambientTempC`` sits in the deprecated group of deviceState and is not filled
  on every platform, so a zero there is "no reading", not 0 °C.
  """
  value = _read(device, "deprecated", "ambientTempC")
  if value is None:
    return -999.0
  celsius = _number(value)
  if abs(celsius) < 0.05 or not -40.0 <= celsius <= 60.0:
    return -999.0
  return round(celsius, 1)


# NVIDIA Jetson exposes the GPU devfreq node here; ``cur_freq`` is in Hz.  Desktops
# have no such node, so the readout simply hides.  One second of caching keeps the
# 20 Hz state poll from hitting sysfs on every frame.
_GPU_DEVFREQ_GLOB = "/sys/devices/platform/gpu.0/devfreq/*/cur_freq"
_GPU_CLOCK_TTL = 1.0
_gpu_clock_cache = (0.0, -1.0)  # (monotonic stamp, MHz)
_gpu_clock_lock = threading.Lock()


def _gpu_clock_mhz() -> int:
  """Current Orin GPU clock in MHz, or -1 when this machine has no GPU devfreq."""
  global _gpu_clock_cache
  now = time.monotonic()
  with _gpu_clock_lock:
    stamp, cached = _gpu_clock_cache
    if now - stamp < _GPU_CLOCK_TTL:
      return int(cached)
  mhz = -1
  try:
    for path in sorted(glob.glob(_GPU_DEVFREQ_GLOB)):
      with open(path, encoding="ascii") as handle:
        hertz = int(handle.read().strip())
      if hertz > 0:
        mhz = int(round(hertz / 1e6))
        break
  except (OSError, ValueError):
    mhz = -1
  with _gpu_clock_lock:
    _gpu_clock_cache = (now, float(mhz))
  return mhz


def _steering_torque_nm(car: Any) -> float:
  """EPS steering torque in Nm; -999 means 'hide it'.

  ``steeringTorqueEps`` is reported in N·dm (the developer UI's unit), so divide
  by ten.  The cockpit row shows the magnitude, one decimal.
  """
  value = _read(car, "steeringTorqueEps")
  if value is None:
    return -999.0
  return round(abs(_number(value)) / 10.0, 1)


def _speed_limit_kph(longitudinal: Any) -> int | None:
  """Final resolved speed limit in km/h, or None when it is not valid.

  ``speedLimitFinal`` is stored in m/s, like every other speed in cereal.
  """
  resolver = _read(longitudinal, "speedLimit", "resolver")
  if not _read(resolver, "speedLimitValid", default=False):
    return None
  raw = _number(_read(resolver, "speedLimitFinal")) or _number(_read(resolver, "speedLimit"))
  return round(raw * 3.6) if raw > 0 else None


def _lead_present(lead: Any) -> bool:
  """LeadData.present; older captures call the same thing ``status``."""
  if lead is None:
    return False
  present = _read(lead, "present", default=None)
  return bool(_read(lead, "status", default=False) if present is None else present)


def _has_longitudinal_control(car_params: Any, settings: dict[str, Any]) -> bool:
  """UIState.update_params: the Alpha switch wins when the car offers it."""
  if _read(car_params, "alphaLongitudinalAvailable", default=False):
    return bool(settings.get("alphaLongitudinalEnabled", False))
  return bool(_read(car_params, "openpilotLongitudinalControl", default=False))


def _topic(messages: dict[str, Any], name: str) -> Any:
  """Return the payload of a cereal event, or the object itself for tests.

  ``messaging.recv_one_or_none`` hands back a top-level ``log.Event`` reader
  where the actual payload lives under the topic name (``msg.deviceState``).
  The unit tests pass plain dicts, so keep those working too.
  """
  msg = messages.get(name)
  if msg is None:
    return None
  return getattr(msg, name, msg)


def _status(selfdrive: Any, selfdrive_sp: Any, events: Any) -> str:
  """Mirror UIStateSP.update_status so the browser can pick the border colour."""
  state = _text(_read(selfdrive, "state"))
  enabled = bool(_read(selfdrive, "enabled", default=False))
  mads = _read(selfdrive_sp, "mads")
  mads_state = _text(_read(mads, "state"))
  mads_enabled = bool(_read(mads, "enabled", default=False))
  mads_available = bool(_read(mads, "available", default=False))

  if state == "preEnabled":
    return "override"
  if state == "overriding":
    if not mads_available:
      return "override"
    for event in events or ():
      if _read(event, "overrideLongitudinal", default=False):
        return "override"
  if mads_state in ("paused", "overriding"):
    return "override"

  if not mads_available:
    return "engaged" if enabled else "disengaged"
  if not mads_enabled and not enabled:
    return "disengaged"
  if mads_enabled and enabled:
    return "engaged"
  if mads_enabled:
    return "lat_only"
  return "long_only"


def _convert_limit(value: Any) -> float:
  """Speed limits are logged in m/s and displayed in the active unit."""
  return round(_number(value) * MS_TO_KPH, 1)


def _alert(selfdrive: Any) -> dict[str, Any]:
  return {
    "text1": _text(_read(selfdrive, "alertText1")),
    "text2": _text(_read(selfdrive, "alertText2")),
    "size": _text(_read(selfdrive, "alertSize", default="none")) or "none",
    "status": _text(_read(selfdrive, "alertStatus", default="normal")) or "normal",
    "type": _text(_read(selfdrive, "alertType")),
  }


def _compass_deg(gps: Any) -> float:
  """Course over ground in degrees, or -1 when there is no usable fix."""

  if gps is None or not (bool(_read(gps, "hasFix", default=False)) or bool(_read(gps, "gpsOK", default=False))):
    return -1.0
  return round(_number(_read(gps, "bearingDeg")) % 360.0, 1)


def _version() -> str:
  """sunnypilot's version, read once; the onroad header prints the same string."""
  global _VERSION
  if _VERSION is None:
    try:
      from openpilot.common.version import get_version
      _VERSION = get_version()
    except Exception:
      log.exception("unable to read the sunnypilot version")
      _VERSION = ""
  return _VERSION


class TripTracker:
  """Distance and duration of the current drive, the way the onroad trip card counts.

  Integration uses wall-clock stamps instead of message counts, so a page polling
  at 1 Hz and a page polling at 10 Hz report the same trip. Everything resets when
  the device leaves onroad, which is also what the onroad card does between drives.
  """

  #: a poll that arrives after a longer gap is a gap, not a long straight
  MAX_STEP_S = 2.0
  #: an average speed is meaningless for the first metres of a drive
  MIN_SAMPLE_S = 5.0

  def __init__(self) -> None:
    self._at: float | None = None
    self._distance_m = 0.0
    self._duration_s = 0.0

  def update(self, onroad: bool, v_ego: float) -> dict[str, float]:
    if not onroad:
      self._at = None
      self._distance_m = 0.0
      self._duration_s = 0.0
      return {"distanceM": -1.0, "durationS": -1.0, "avgKph": -1.0}
    now = time.monotonic()
    if self._at is not None:
      step = min(self.MAX_STEP_S, max(0.0, now - self._at))
      self._distance_m += max(0.0, v_ego) * step
      self._duration_s += step
    self._at = now
    avg = self._distance_m / self._duration_s * 3.6 if self._duration_s >= self.MIN_SAMPLE_S else -1.0
    return {"distanceM": round(self._distance_m, 1), "durationS": round(self._duration_s, 1),
            "avgKph": round(avg, 1)}


def build_state(messages: dict[str, Any], ui: dict[str, Any] | None = None,
                trip: TripTracker | None = None) -> dict[str, Any]:
  """Flatten the latest cereal samples into the compact HUD payload."""
  settings = {**DEFAULT_UI, **(ui or {})}
  is_metric = bool(settings["isMetric"])
  car = _topic(messages, "carState")
  selfdrive = _topic(messages, "selfdriveState")
  selfdrive_sp = _topic(messages, "selfdriveStateSP")
  radar = _topic(messages, "radarState")
  device = _topic(messages, "deviceState")
  panda = _topic(messages, "pandaState")
  longitudinal = _topic(messages, "longitudinalPlanSP")
  car_control = _topic(messages, "carControl")
  car_output = _topic(messages, "carOutput")
  car_params = _topic(messages, "carParams")
  live_map = _topic(messages, "liveMapDataSP")
  model_sp = _topic(messages, "modelDataV2SP")
  gps_sp = _topic(messages, "gpsLocationSP")
  gps_raw = _topic(messages, "gpsLocation")

  lead = _read(radar, "leadOne")
  lead_payload = None
  if lead is not None and _lead_present(lead):
    lead_payload = {
      "dRel": round(_number(_read(lead, "dRel")), 2),
      "vRel": round(_number(_read(lead, "vRel")), 2),
      "vLead": round(_number(_read(lead, "vLead")), 2),
      "radar": bool(_read(lead, "radar", default=False)),
      "prob": round(_number(_read(lead, "modelProb")), 2),
    }

  # A radar fault is reported per source; the cockpit skin only needs to know
  # whether any of them is complaining.
  radar_errors = _read(radar, "radarErrors")
  radar_ok = radar_errors is not None and not any(
    bool(_read(radar_errors, name, default=False))
    for name in ("canError", "radarFault", "wrongConfig", "radarUnavailableTemporary"))

  v_ego = _number(_read(car, "vEgo"))
  v_ego_cluster = _number(_read(car, "vEgoCluster"))
  v_cruise = _number(_read(car, "vCruise"))
  v_cruise_cluster = _number(_read(car, "vCruiseCluster"))
  speed_conversion = MS_TO_KPH if is_metric else MS_TO_MPH
  # carState.vEgoCluster is already in the display unit; vEgo is m/s.
  display_speed = v_ego_cluster if v_ego_cluster != 0.0 else v_ego * speed_conversion
  # Both set-speed fields are logged in the display unit (km/h).
  set_speed = v_cruise_cluster if v_cruise_cluster != 0.0 else v_cruise
  if not is_metric and set_speed > 0:
    set_speed *= KM_TO_MILE
  cruise_available = set_speed != -1
  is_cruise_set = 0 < set_speed < 255

  state = _text(_read(selfdrive, "state"))
  status = _status(selfdrive, selfdrive_sp, _topic(messages, "onroadEvents"))
  alert = _text(_read(selfdrive, "alertText1"))

  mads = _read(selfdrive_sp, "mads")
  resolver = _read(longitudinal, "speedLimit", "resolver")
  assist = _read(longitudinal, "speedLimit", "assist")
  limit_valid = bool(_read(resolver, "speedLimitValid", default=False))
  limit_last_valid = bool(_read(resolver, "speedLimitLastValid", default=False))
  scc = _read(longitudinal, "smartCruiseControl")
  e2e = _read(longitudinal, "e2eAlerts")

  actuator_torque = _read(car_output, "actuatorsOutput", "torque")
  if actuator_torque is None:
    actuator_torque = _read(car_control, "actuators", "torque")

  hud = {
    "status": status,
    "enabled": bool(_read(selfdrive, "enabled", default=False)),
    "active": bool(_read(selfdrive, "active", default=False)),
    "isMetric": is_metric,
    "onroad": bool(_read(device, "started", default=False)),
    "speed": round(max(0.0, display_speed), 1),
    "setSpeed": round(set_speed, 1) if set_speed > 0 else -1,
    "cruiseAvailable": cruise_available,
    "cruiseSet": is_cruise_set,
    "reverse": _text(_read(car, "gearShifter")) == "reverse",
    "alert": _alert(selfdrive),
    "hasLongitudinalControl": _has_longitudinal_control(car_params, settings),
    "setSpeedAssist": {
      "active": bool(_read(assist, "active", default=False)),
      "state": _text(_read(assist, "state", default="disabled")) or "disabled",
      "override": bool(_read(car_control, "cruiseControl", "override", default=False)),
    },
    "speedLimit": {
      "mode": int(_number(settings["speedLimitMode"])),
      "valid": limit_valid,
      "lastValid": limit_last_valid,
      "limit": _convert_limit(_read(resolver, "speedLimit")),
      "last": _convert_limit(_read(resolver, "speedLimitLast")),
      "offset": _convert_limit(_read(resolver, "speedLimitOffset")),
      "finalLast": _convert_limit(_read(resolver, "speedLimitFinalLast")),
      "source": _text(_read(resolver, "source", default="none")) or "none",
      "ahead": _convert_limit(_read(live_map, "speedLimitAhead")),
      "aheadValid": bool(_read(live_map, "speedLimitAheadValid", default=False)),
      "aheadDistance": round(_number(_read(live_map, "speedLimitAheadDistance")), 1),
      "assistState": _text(_read(assist, "state", default="disabled")) or "disabled",
    },
    "scc": {
      "vision": _text(_read(scc, "vision", "state", default="disabled")) or "disabled",
      "map": _text(_read(scc, "map", "state", default="disabled")) or "disabled",
    },
    "turnSignals": {
      "leftBlinker": bool(_read(car, "leftBlinker", default=False)),
      "rightBlinker": bool(_read(car, "rightBlinker", default=False)),
      "leftBlindspot": bool(_read(car, "leftBlindspot", default=False)),
      "rightBlindspot": bool(_read(car, "rightBlindspot", default=False)),
    },
    "roadName": _text(_read(live_map, "roadName")),
    "radarOk": radar_ok,
    "mads": {
      "available": bool(_read(mads, "available", default=False)),
      "enabled": bool(_read(mads, "enabled", default=False)),
      "state": _text(_read(mads, "state", default="")) or "",
    },
    "yawRate": round(_number(_read(car, "yawRate")), 4),
    # Lateral acceleration from the speed and the yaw rate, the same way the
    # onroad card derives it when the car has no accelerometer of its own.
    "latAccel": round(v_ego * _number(_read(car, "yawRate")), 3),
    "turnDirection": _text(_read(model_sp, "laneTurnDirection", default="none")) or "none",
    "compassDeg": _compass_deg(gps_sp),
    "gpsOk": bool(_read(gps_sp, "gpsOK", default=False)) or bool(_read(gps_sp, "hasFix", default=False)),
    "mapSpeedLimitKph": (_number(_read(live_map, "speedLimit")) * MS_TO_KPH
                         if bool(_read(live_map, "speedLimitValid", default=False)) else -1.0),
    "e2e": {
      "greenLight": bool(_read(e2e, "greenLightAlert", default=False)),
      "leadDepart": bool(_read(e2e, "leadDepartAlert", default=False)),
      "standstill": bool(_read(car, "standstill", default=False)),
    },
    "accel": round(_number(_read(car, "aEgo")), 2),
    "torque": round(-_number(actuator_torque), 3),
    "toggles": {
      "torqueBar": bool(settings["torqueBar"]),
      "rocketFuel": bool(settings["rocketFuel"]),
      "rainbowPath": bool(settings["rainbowPath"]),
      "blindSpot": bool(settings["blindSpot"]),
      "turnSignals": bool(settings["turnSignals"]),
      "roadName": bool(settings["roadName"]),
      "standstillTimer": bool(settings["standstillTimer"]),
      "hideVEgoUI": bool(settings["hideVEgoUI"]),
      "chevronInfo": int(_number(settings["chevronInfo"])),
    },
  }

  update_camera_speed(v_ego)
  gps_ext = _topic(messages, "gpsLocationExternal") or gps_raw
  gnss_live = None
  try:
    with open("/run/carrot-byd-nav-live/state.json", encoding="utf-8") as _gf:
      gnss_live = json.load(_gf)
  except Exception:
    gnss_live = None

  gps_payload = None
  if gps_ext is not None or gnss_live is not None:
    has_fix = bool(gnss_live.get("fix")) if isinstance(gnss_live, dict) else bool(_read(gps_ext, "hasFix", default=False))
    if isinstance(gnss_live, dict):
      try:
        stamp = float(gnss_live["ts"])
        has_fix = has_fix and -1 <= time.time() - (stamp / 1000 if stamp > 1e11 else stamp) <= 2
      except (KeyError, ValueError, TypeError):
        has_fix = False
    else:
      event = messages.get("gpsLocationExternal") or messages.get("gpsLocation")
      if hasattr(event, "logMonoTime"):
        has_fix = has_fix and 0 <= time.monotonic_ns() - event.logMonoTime <= 2_000_000_000
    lat = gnss_live.get("latitude") if isinstance(gnss_live, dict) and gnss_live.get("latitude") is not None else (_number(_read(gps_ext, "latitude")) if gps_ext is not None else 0.0)
    lon = gnss_live.get("longitude") if isinstance(gnss_live, dict) and gnss_live.get("longitude") is not None else (_number(_read(gps_ext, "longitude")) if gps_ext is not None else 0.0)
    alt = round(_number(_read(gps_ext, "altitude")), 1) if gps_ext is not None else 0.0
    h_acc = gnss_live.get("accuracy") if isinstance(gnss_live, dict) and gnss_live.get("accuracy") is not None else (round(_number(_read(gps_ext, "horizontalAccuracy")), 2) if gps_ext is not None else None)
    sats = gnss_live.get("satellites") if isinstance(gnss_live, dict) and gnss_live.get("satellites") is not None else int(_number(_read(gps_ext, "satelliteCount")))
    rtk_raw = gnss_live.get("rtk") if isinstance(gnss_live, dict) and gnss_live.get("rtk") else ("NO_FIX" if not has_fix else "SINGLE")
    hdop = gnss_live.get("hdop") if isinstance(gnss_live, dict) else None
    vdop = gnss_live.get("vdop") if isinstance(gnss_live, dict) else None
    pdop = gnss_live.get("pdop") if isinstance(gnss_live, dict) else None
    diff_age = gnss_live.get("diff_age") if isinstance(gnss_live, dict) else None
    bearing = gnss_live.get("bearing") if isinstance(gnss_live, dict) and gnss_live.get("bearing") is not None else (round(_number(_read(gps_ext, "bearingDeg")), 1) if gps_ext is not None else 0.0)
    spd = gnss_live.get("speed") if isinstance(gnss_live, dict) and gnss_live.get("speed") is not None else (round(_number(_read(gps_ext, "speed")), 2) if gps_ext is not None else 0.0)
    hd = messages.get("bydHdLocalization")
    loc = _topic(messages, "bydHdLocalization")
    lane_locked = bool(has_fix and hd is not None and _read(loc, "valid") and _read(loc, "laneValid")
                       and 0 <= time.monotonic_ns() - _read(hd, "logMonoTime", default=0) <= 1_000_000_000)
    gps_payload = {
      "laneLocked": lane_locked,
      "lat": round(float(lat or 0.0), 6),
      "lon": round(float(lon or 0.0), 6),
      "alt": alt,
      "hasFix": has_fix,
      "hAcc": h_acc,
      "satellites": int(sats or 0),
      "rtkState": str(rtk_raw),
      "hdop": hdop,
      "vdop": vdop,
      "pdop": pdop,
      "diffAge": diff_age,
      "speed": round(float(spd or 0.0), 2),
      "bearingDeg": round(float(bearing or 0.0), 1),
    }
    # Overlay standalone RTK module (/run/rtk_client/status.json) with strict quality gate;
    # automatically fall back to clean OEM SINGLE when diff missing, satellite count low,
    # accuracy worse than threshold, baseline > 50km, or altitude diverges > 20m.
    try:
      with open("/run/rtk_client/status.json", encoding="utf-8") as _rf:
        _rs = json.load(_rf)
      _r_age = time.time() - (float(_rs.get("ts", 0)) / 1000.0)
      if isinstance(_rs, dict) and _r_age <= 5.0 and _rs.get("alive"):
        _dc = bool(_rs.get("diff_connected"))
        _rq = int(_rs.get("q") or 0)
        _ns = int(_rs.get("ns") or 0)
        _bl = _rs.get("baseline_m")
        _ha = float(_rs["h_acc"]) if _rs.get("h_acc") is not None else 999.0
        _ralt = float(_rs["alt"]) if _rs.get("alt") is not None else None
        _salt = float(gps_payload["alt"]) if gps_payload.get("alt") is not None else None
        _alt_ok = (_ralt is not None and _salt is not None and abs(_ralt - _salt) <= 60.0)
        _bl_ok = (_bl is None or float(_bl) <= 50000.0)
        _qual_ok = (
          (_rq == 1 and _ns >= 6 and _ha <= 0.15)
          or (_rq == 2 and _ns >= 7 and _ha <= 0.5)
        )
        _use_rtk = (
          _dc and _bl_ok and _qual_ok and _alt_ok
          and _rs.get("lat") is not None and _rs.get("lon") is not None
        )
        gps_payload["rtkSource"] = _rs.get("provider") if _dc else None
        gps_payload["stationId"] = _rs.get("station_id")
        gps_payload["baselineM"] = _bl
        gps_payload["rtkRatio"] = _rs.get("ratio")
        gps_payload["rtkDiffConnected"] = _dc
        gps_payload["rtkUsed"] = _use_rtk
        gps_payload["rtkRawState"] = str(_rs.get("rtk") or "NO_FIX")
        gps_payload["rtkNs"] = _ns
        if _use_rtk:
          gps_payload["singleLat"] = gps_payload["lat"]
          gps_payload["singleLon"] = gps_payload["lon"]
          gps_payload["singleAlt"] = gps_payload["alt"]
          gps_payload["singleHAcc"] = gps_payload["hAcc"]
          gps_payload["lat"] = round(float(_rs["lat"]), 7)
          gps_payload["lon"] = round(float(_rs["lon"]), 7)
          if _ralt is not None:
            gps_payload["alt"] = round(_ralt, 2)
          gps_payload["hAcc"] = round(_ha, 3)
          gps_payload["rtkState"] = str(_rs.get("rtk") or gps_payload["rtkState"])
          if _rs.get("diff_age") is not None:
            gps_payload["diffAge"] = _rs["diff_age"]
        else:
          if not _dc:
            gps_payload["rtkFallbackReason"] = "未连接差分"
          elif not _bl_ok:
            gps_payload["rtkFallbackReason"] = "基线超限"
          elif _rq not in (1, 2):
            gps_payload["rtkFallbackReason"] = "锁星不足(%d颗)" % _ns
          elif not _qual_ok:
            gps_payload["rtkFallbackReason"] = "精度不足(%.2fm,%d颗)" % (_ha, _ns)
          elif not _alt_ok:
            gps_payload["rtkFallbackReason"] = "高程偏离(%.1fm)" % (_ralt if _ralt is not None else 0.0)
    except Exception:
      pass

  obs_list: list[dict[str, Any]] = []
  obs_in_lane: dict[str, Any] | None = None
  try:
    with open("/run/carrot-byd-nav-live/obstacles.json", encoding="utf-8") as _of:
      _od = json.load(_of)
    if isinstance(_od, dict) and (time.time() - float(_od.get("ts", 0))) < 2.5:
      obs_list = list(_od.get("obstacles") or [])
      obs_in_lane = _od.get("inLane") if isinstance(_od.get("inLane"), dict) else None
  except Exception:
    pass

  return {
    "ok": bool(messages),
    "ts": time.time(),  # noqa: TID251 - wall clock for the browser HUD
    "onroad": hud["onroad"],
    "enabled": hud["enabled"],
    "active": hud["active"],
    "state": state,
    "status": status,
    "alert": alert,
    "mapDisplayMode": int(_number(settings.get("mapDisplayMode", 0))),
    "cameraMode": "wide" if is_active_camera_wide() else "narrow",
    "gps": gps_payload,
    "obstacles": obs_list,
    "inLaneObstacle": obs_in_lane,
    "vEgo": round(v_ego, 3),
    "vEgoKph": round(v_ego * 3.6, 1),
    "vCruiseKph": round(v_cruise * 3.6, 1),
    "speedLimitKph": _speed_limit_kph(longitudinal),
    "aEgo": round(_number(_read(car, "aEgo")), 3),
    "steeringAngleDeg": round(_number(_read(car, "steeringAngleDeg")), 2),
    "steeringAngleDesiredDeg": (round(_number(_read(car_control, "actuators", "steeringAngleDeg")), 2)
                                if _read(car_control, "actuators", "steeringAngleDeg") is not None else None),
    "gearShifter": _text(_read(car, "gearShifter")),
    "vehicleName": (_text(_read(car_params, "carFingerprint")) if (_text(_read(car_params, "carFingerprint")).upper() not in ("", "MOCK"))
                    else _arc_meta().get("vehicleTitle", "")),
    "vehicleMake": _arc_meta().get("vehicleMake", ""),
    "vehicleYear": _arc_meta().get("vehicleYear", ""),
    "vehicleBranch": _arc_meta().get("vehicleBranch", ""),
    "vehicleModel": _arc_meta().get("vehicleModel", ""),
    "followGap": _arc_meta().get("followGap"),
    "steeringTorqueNm": _steering_torque_nm(car),
    "cpuTempC": _hottest(_read(device, "cpuTempC")) or _orin_cpu_temp_c(),
    "cpuUsagePct": _avg(_read(device, "cpuUsagePercent")),
    "gpuUsagePct": _pct(_read(device, "gpuUsagePercent")),
    "gpuClockMhz": _gpu_clock_mhz(),
    "memoryUsagePct": _pct(_read(device, "memoryUsagePercent")),
    "powerDrawW": round(_number(_read(device, "powerDrawW")), 1),
    # Readings the cockpit bar wants but that not every build publishes.  Each
    # one keeps a "missing" sentinel (-1 / -999) and the browser hides the row
    # instead of printing a zero it made up.
    "satCount": _sat_count(gps_raw),
    "voltageV": _panda_voltage(panda),
    "ambientTempC": _ambient_temp(device),
    "thermalStatus": _text(_read(device, "thermalStatus", default="ok")) or "ok",
    "fanSpeedPct": _number(_read(device, "fanSpeedPercentDesired"), -1.0) if _read(device, "fanSpeedPercentDesired") is not None else -1.0,
    "networkType": _text(_read(device, "networkType")),
    "networkStrength": _text(_read(device, "networkStrength")),
    "version": _version(),
    "trip": trip.update(hud["onroad"], v_ego) if trip is not None else None,
    "lead": lead_payload,
    "hud": hud,
  }


# Speed-based camera mode hysteresis (shared between mjpeg.py and model projection):
# Low speed (< 36 km/h) -> 120° wide-angle; High speed (> 50 km/h) -> 30° telephoto.
WIDE_CAM_MAX_SPEED_MPS = 10.0     # 36 km/h
NARROW_CAM_MIN_SPEED_MPS = 13.89  # 50 km/h
_want_wide_cam = True
_actual_wide_cam: bool | None = None


def update_camera_speed(v_ego_mps: float) -> bool:
  global _want_wide_cam
  if v_ego_mps > NARROW_CAM_MIN_SPEED_MPS:
    _want_wide_cam = False
  elif v_ego_mps < WIDE_CAM_MAX_SPEED_MPS:
    _want_wide_cam = True
  return _want_wide_cam


def want_wide_camera() -> bool:
  return _want_wide_cam


def set_actual_camera_wide(is_wide: bool) -> None:
  global _actual_wide_cam
  _actual_wide_cam = is_wide


def is_active_camera_wide() -> bool:
  return _actual_wide_cam if _actual_wide_cam is not None else _want_wide_cam


def _camera_config(device_type: str, sensor: str, wide: bool = False) -> tuple[int, int, Any]:
  """(frame width, frame height, K) for the active road camera (wide 120° or narrow 30°)."""
  key = (device_type, sensor, wide)
  now = time.monotonic()
  cached = _camera_cache.get(key)
  if cached is not None and now - cached[0] < _CAMERA_TTL:
    return cached[1]

  try:
    from openpilot.common.transformations.camera import DEVICE_CAMERAS, get_camera_intrinsics_matrix

    config = DEVICE_CAMERAS.get((device_type, sensor)) or DEVICE_CAMERAS[("pc", "unknown")]
    if wide and getattr(config, "wide_road", None) is not None:
      cam = config.wide_road
      value = (cam.width, cam.height, get_camera_intrinsics_matrix("EcamIntrinsics", cam))
    else:
      cam = config.narrow_road
      value = (cam.width, cam.height, get_camera_intrinsics_matrix("FcamIntrinsics", cam))
  except Exception:
    log.exception("camera config unavailable; using the tici road camera defaults")
    value = (FALLBACK_CAMERA[0], FALLBACK_CAMERA[1], np.array(FALLBACK_INTRINSICS, dtype=np.float32))
  _camera_cache[key] = (now, value)
  return value


def _project(transform: Any, x: float, y: float, z: float) -> list[float] | None:
  """One car-space point into road-camera pixels, or None behind the camera."""
  point = transform @ np.array((x, y, z), dtype=np.float32)
  if abs(float(point[2])) < 1e-6:
    return None
  return [round(float(point[0] / point[2]), 1), round(float(point[1] / point[2]), 1)]


def _raw_points(data: Any, camera_offset: float) -> list[tuple[float, float, float]]:
  """model_renderer._update_raw_points: x/y/z columns, CameraOffset added to y."""
  if data is None:
    return []
  columns = [_read(data, axis, default=()) or () for axis in ("x", "y", "z")]
  return [(float(x), float(y) + camera_offset, float(z)) for x, y, z in zip(*columns, strict=False)]


def _path_index(points: list[tuple[float, float, float]], distance: float) -> int:
  idx = 0
  for i, point in enumerate(points):
    if point[0] <= distance:
      idx = i
    else:
      break
  return idx


def _clip_line(points: list[tuple[float, float, float]], max_idx: int, max_distance: float) -> list[tuple[float, float, float]]:
  """The truncation half of _map_line_to_polygon, interpolated end included."""
  kept = list(points[:max_idx + 1])
  if 0 < max_idx < len(points) - 1:
    (x0, y0, z0), (x1, y1, z1) = points[max_idx], points[max_idx + 1]
    span = x1 - x0
    y = y0 + (max_distance - x0) * (y1 - y0) / span if span else y0
    z = z0 + (max_distance - x0) * (z1 - z0) / span if span else z0
    kept.append((max_distance, y, z))
  return [point for point in kept if point[0] >= 0]


def _sides(transform: Any, points: list[tuple[float, float, float]], half_width: float,
           z_offset: float) -> tuple[list[Any], list[Any]]:
  """Project both edges of a line, the offsets array of _map_line_to_polygon."""
  left, right = [], []
  for x, y, z in points:
    left.append(_project(transform, x, y - half_width, z + z_offset))
    right.append(_project(transform, x, y + half_width, z + z_offset))
  return left, right


def build_model(messages: dict[str, Any], ui: dict[str, Any] | None = None) -> dict[str, Any]:
  """Project the latest modelV2 the way ModelRenderer does, in road-camera pixels.

  Everything that only depends on the device (intrinsics, rpyCalib, camera
  height, which lane is being followed) is done here.  What depends on the
  window - the AR view's zoom and vanishing-point offset, the clip region, the
  polygon assembly - the browser does, exactly like the onroad renderer does with
  its rect.  That is what puts the overlay on the same pixels the panel shows.
  """
  from openpilot.common.transformations.camera import view_frame_from_device_frame
  from openpilot.common.transformations.orientation import rot_from_euler

  ui = ui or {}
  model = _topic(messages, "modelV2")
  position = _read(model, "position")
  camera = _topic(messages, "narrowRoadCameraState")
  device = _topic(messages, "deviceState")
  calibration = _topic(messages, "extrinsicsCalibration")

  device_type = _text(_read(device, "deviceType", default="pc")) or "pc"
  sensor = _text(_read(camera, "sensor", default="unknown")) or "unknown"
  use_wide = is_active_camera_wide()
  width, height, intr = _camera_config(device_type, sensor, wide=use_wide)
  # BYD imageCodec already crops 4K->1080p; keep AR_ZOOM (1.1) instead of 2.0 so wide view stays sharp & wide
  zoom = AR_ZOOM

  payload: dict[str, Any] = {
    "ok": False,
    "ts": time.time(),  # noqa: TID251 - wall clock so the browser can expire the overlay
    "cameraMode": "wide" if use_wide else "narrow",
    "frame": {"w": width, "h": height, "cx": float(intr[0, 2]), "cy": float(intr[1, 2]),
              "zoom": zoom, "vp": None},
    "path": {"left": [], "right": []},
    "laneLines": [],
    "roadEdges": [],
    "leads": [],
    "accelX": [round(float(a), 3) for a in (_read(model, "acceleration", "x", default=()) or ())],
    "lateralActive": False,
    "longControl": False,
    "curvature": 0.0,
    "turnDirection": "none",
  }

  # The AR view keeps an uncalibrated device at identity, so do the same.
  euler = np.zeros(3, dtype=np.float32)
  rpy = _read(calibration, "rpyCalib")
  status = _read(calibration, "calStatus")
  calibrated = rpy is not None and len(rpy) >= 3 and _number(getattr(status, "raw", status)) == CALIBRATED
  if calibrated:
    euler = np.array(list(rpy)[:3], dtype=np.float32)
  if use_wide:
    wide_euler = _read(calibration, "wideFromDeviceEuler")
    w_rot = rot_from_euler(np.array(list(wide_euler)[:3], dtype=np.float32)) if wide_euler is not None and len(wide_euler) >= 3 else np.eye(3, dtype=np.float32)
    transform = intr @ view_frame_from_device_frame @ w_rot @ rot_from_euler(euler)
  else:
    transform = intr @ view_frame_from_device_frame @ rot_from_euler(euler)

  # Same vanishing point the device uses to keep the horizon inside the frame.
  far = transform @ np.array(INF_POINT, dtype=np.float32)
  if abs(float(far[2])) > 1e-6:
    payload["frame"]["vp"] = [round(float(far[0] / far[2]), 1), round(float(far[1] / far[2]), 1)]

  camera_offset = float(ui.get("cameraOffset", 0.0) or 0.0)
  event = messages.get("modelV2")
  if hasattr(event, "logMonoTime") and not 0 <= time.monotonic_ns() - event.logMonoTime <= 1_200_000_000:
    return payload
  path_points = _raw_points(position, camera_offset)
  if not path_points:
    return payload

  heights = _read(calibration, "height")
  z_offset = float(heights[0]) if heights is not None and len(heights) else DEFAULT_HEIGHT

  if calibrated and 0.5 < z_offset < 4 and np.isfinite(transform).all():
    payload["frame"]["ground"] = {"matrix": transform.tolist(), "height": z_offset, "offset": camera_offset}

  car_params = _topic(messages, "carParams")
  long_control = _has_longitudinal_control(car_params, ui)

  ssp = _topic(messages, "selfdriveStateSP")
  mads = _read(ssp, "mads")
  lateral_active = bool(_read(mads, "available", default=False) and _read(mads, "enabled", default=False)
                        and _text(_read(mads, "state")) != "paused")
  if not _read(mads, "available", default=False):
    status = _status(_topic(messages, "selfdriveState"), ssp, _topic(messages, "onroadEvents"))
    lateral_active = status in ("engaged", "lat_only")

  payload["ok"] = True
  payload["frameId"] = int(_number(_read(model, "frameId")))
  payload["lateralActive"] = lateral_active
  payload["longControl"] = long_control

  max_distance = min(max(path_points[-1][0], MIN_DRAW_DISTANCE), MAX_DRAW_DISTANCE)

  # Lane lines and road edges keep their own height: only the path band is moved
  # down to the road plane, matching _map_line_to_polygon's z_off arguments.
  probs = list(_read(model, "laneLineProbs", default=()) or ())
  for i, lane in enumerate(_read(model, "laneLines", default=()) or ()):
    prob = float(probs[i]) if i < len(probs) else 0.0
    points = _raw_points(lane, camera_offset)
    if not points:
      continue
    end = _path_index(points, max_distance)
    left, right = _sides(transform, _clip_line(points, end, max_distance),
                         LANE_LINE_WIDTHS[i % len(LANE_LINE_WIDTHS)] * prob, 0.0)
    payload["laneLines"].append({"prob": round(prob, 3), "left": left, "right": right})

  stds = list(_read(model, "roadEdgeStds", default=()) or ())
  for i, edge in enumerate(_read(model, "roadEdges", default=()) or ()):
    points = _raw_points(edge, camera_offset)
    if not points:
      continue
    end = _path_index(points, max_distance)
    left, right = _sides(transform, _clip_line(points, end, max_distance), ROAD_EDGE_WIDTH, 0.0)
    payload["roadEdges"].append({"std": float(stds[i]) if i < len(stds) else 1.0, "left": left, "right": right})

  radar = _topic(messages, "radarState")
  lead_one = _read(radar, "leadOne")

  # The band stops short of a lead, the way the device fades it out ahead of one.
  path_distance = max_distance
  if lead_one is not None and _lead_present(lead_one):
    lead_d = _number(_read(lead_one, "dRel")) * 2.0
    path_distance = min(max(lead_d - min(lead_d * 0.35, 10.0), 0.0), max_distance)

  half_width = _path_width.update(PATH_HALF_WIDTH["active"] if lateral_active else PATH_HALF_WIDTH["idle"])
  end = _path_index(path_points, path_distance)
  visible = _clip_line(path_points, end, path_distance)
  left, right = _sides(transform, visible, half_width, z_offset)
  # Preserve metric arc length for matching a turn to the calibrated path, even after screen clipping.
  arc = []
  last_x = last_y = length = 0.0
  for x, y, _ in visible:
    length += math.hypot(x - last_x, y - last_y)
    arc.append(round(length, 2))
    last_x, last_y = x, y
  payload["path"] = {"left": left, "right": right, "halfWidth": round(half_width, 3), "distanceM": arc,
                     "xyM": [[round(x, 3), round(y - camera_offset, 3)] for x, y, _ in visible]}

  for name in ("leadOne", "leadTwo"):
    lead = _read(radar, name)
    if lead is None or not _lead_present(lead):
      continue
    d_rel = _number(_read(lead, "dRel"))
    idx = _path_index(path_points, d_rel)
    z = path_points[idx][2] if idx < len(path_points) else 0.0
    payload["leads"].append({
      "dRel": round(d_rel, 2),
      "vRel": round(_number(_read(lead, "vRel")), 2),
      "vLead": round(_number(_read(lead, "vLead")), 2),
      # Which sensor the fusion is actually using for this lead; the cockpit
      # skin labels the lead card with it, so it has to come from the message.
      "radar": bool(_read(lead, "radar", default=False)),
      "prob": round(_number(_read(lead, "modelProb")), 2),
      "point": _project(transform, d_rel, -_number(_read(lead, "yRel")) + camera_offset, z + z_offset),
    })

  # Curve radius for the cockpit skin's banner. The model publishes the curvature
  # of the path it is drawing; anything flatter than a 2 km curve is a straight,
  # and the banner hides itself rather than showing a huge radius.
  model_sp = _topic(messages, "modelDataV2SP")
  curvature = _number(_read(model_sp, "modelCurvature")) or _number(_read(model_sp, "blendfulCurvature"))
  payload["curvature"] = round(curvature, 6)
  payload["turnDirection"] = _text(_read(model_sp, "laneTurnDirection", default="none")) or "none"

  return payload


class VisionStateStore:
  """Background reader that keeps the latest sample of each topic."""

  def __init__(self, poll_interval: float = 0.05):
    self._messages: dict[str, Any] = {}
    self._lock = threading.Lock()
    self._poll_interval = poll_interval
    self._stop = threading.Event()
    self._thread: threading.Thread | None = None
    self._ui_params_cache: dict[str, Any] | None = None
    self._ui_params_at = 0.0
    self._trip = TripTracker()

  def start(self) -> None:
    if self._thread is not None:
      return
    self._thread = threading.Thread(target=self._run, name="carrot-web-state", daemon=True)
    self._thread.start()

  def stop(self) -> None:
    self._stop.set()
    thread = self._thread
    self._thread = None
    if thread is not None:
      thread.join(timeout=1.0)

  def snapshot(self) -> dict[str, Any]:
    with self._lock:
      messages = dict(self._messages)
    return build_state(messages, self._ui_params(), self._trip)

  def raw(self, name: str) -> Any:
    """Latest stored capnp message for a service (reader object), None if never seen.
    Read-only access for the nav API; the object is replaced, never mutated, per update."""
    with self._lock:
      return self._messages.get(name)

  def _ui_params(self) -> dict[str, Any]:
    """Read the handful of Params that drive the onroad HUD, at most once a second."""
    now = time.monotonic()
    if self._ui_params_cache is not None and now - self._ui_params_at < 1.0:
      return self._ui_params_cache
    try:
      from openpilot.common.params import Params
      params = Params()
      values = {
        "isMetric": params.get_bool("IsMetric"),
        "speedLimitMode": int(float(params.get("SpeedLimitMode", return_default=True) or 0)),
        "rocketFuel": params.get_bool("RocketFuel"),
        "torqueBar": params.get_bool("TorqueBar"),
        "rainbowPath": params.get_bool("RainbowMode"),
        "blindSpot": params.get_bool("BlindSpot"),
        "turnSignals": params.get_bool("ShowTurnSignals"),
        "roadName": params.get_bool("RoadNameToggle"),
        "standstillTimer": params.get_bool("StandstillTimer"),
        "hideVEgoUI": params.get_bool("HideVEgoUI"),
        "chevronInfo": int(float(params.get("ChevronInfo", return_default=True) or 0)),
        # CameraOffset belongs to the carrot bundle; without one the param sits at 0.
        "cameraOffset": float(params.get("CameraOffset", return_default=True) or 0.0),
        "alphaLongitudinalEnabled": params.get_bool("AlphaLongitudinalEnabled"),
        "mapDisplayMode": int(float(params.get("MapDisplayMode", return_default=True) or 0)),
      }
    except Exception:
      log.exception("unable to read HUD Params; keeping defaults")
      values = dict(DEFAULT_UI)
    self._ui_params_cache = values
    self._ui_params_at = now
    return values

  def model_snapshot(self) -> dict[str, Any]:
    with self._lock:
      messages = dict(self._messages)
    try:
      return build_model(messages, self._ui_params())
    except Exception:
      log.exception("failed to project modelV2")
      width, height, intr = _camera_config("pc", "unknown")
      frame = {"w": width, "h": height, "cx": float(intr[0, 2]), "cy": float(intr[1, 2]), "zoom": AR_ZOOM, "vp": None}
      return {"ok": False, "ts": time.time(), "frame": frame,  # noqa: TID251
              "path": {"left": [], "right": []}, "laneLines": [], "roadEdges": [], "leads": [],
              "accelX": [], "lateralActive": False, "longControl": False}

  def _run(self) -> None:
    # Imported lazily so importing this module (e.g. in tests or on machines
    # without a cereal runtime) does not require capnp.
    try:
      from openpilot.cereal import messaging
    except Exception:
      log.exception("cereal messaging unavailable; HUD state disabled")
      return

    try:
      subs = {name: messaging.sub_sock(name, conflate=True) for name in SERVICES}
    except Exception:
      log.exception("unable to subscribe to HUD topics")
      return

    while not self._stop.is_set():
      for name, sock in subs.items():
        try:
          msg = messaging.recv_one_or_none(sock)
        except Exception:
          log.exception("failed reading %s", name)
          continue
        if msg is not None:
          if name == "carState":
            cs = getattr(msg, "carState", None)
            if cs is not None:
              update_camera_speed(max(0.0, _number(_read(cs, "vEgo"))))
          with self._lock:
            self._messages[name] = msg
      # HUD refresh is far below the topic rate, so cap the reader loop instead
      # of spinning while messages are flowing.
      time.sleep(self._poll_interval)
