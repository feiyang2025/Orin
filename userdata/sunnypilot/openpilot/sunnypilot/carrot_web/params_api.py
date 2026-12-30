"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""

"""Read/write access to Params for the sunnypilot Vision settings panel.

This intentionally exposes the persistent, text-editable settings so a device
can be configured from a browser without the on-device UI. Bytes blobs and
secrets are never listed or written.

Parameters are grouped into a small, ordered set of categories so the panel
does not become a 300-row wall. The grouping is name based and deterministic;
unknown keys fall back to ``Other``.
"""

import datetime
import json
from collections import Counter

from openpilot.common.hardware import PC
from openpilot.common.params import Params, ParamKeyType
from openpilot.selfdrive.modeld.helpers import chestnut_present
from openpilot.selfdrive.modeld.model_registry import scan_pc_models
from openpilot.sunnypilot.carrot_web.param_meta import PARAM_META, tr_noop
from openpilot.sunnypilot.carrot_web.ui_schema import SETTINGS
from openpilot.sunnypilot.models.fetcher import get_cached_bundles
from openpilot.sunnypilot.models.helpers import ACTIVE_BUNDLE_KEYS, get_selected_bundle

# Bearer tokens and key material must never leave the device through the page.
EXCLUDED_KEYS = {"AccessToken", "SecOCKey", "AssistNowToken",
                 # One-shot request params consumed by the BYD IMU bridge; they are triggered
                 # through dedicated action buttons (imu_confirm_up / imu_recalibration), never
                 # edited as free values.
                 "InstallationCalibConfirmUp", "InstallationCalibrationReset"}
# Volatile caches and pid files are not user settings.
EXCLUDED_PREFIXES = ("ApiCache_", "Athenad", "Cache_", "SunnylinkCache_")
EXCLUDED_SUFFIXES = ("Pid",)

EDITABLE_TYPES = {
  ParamKeyType.BOOL,
  ParamKeyType.INT,
  ParamKeyType.FLOAT,
  ParamKeyType.STRING,
  ParamKeyType.TIME,
  ParamKeyType.JSON,
}

# Ordered categories for the panel. Every exposed key lands in exactly one.
GROUP_ORDER = [
  ("carrot_vision", "sunnypilot Vision"),
  ("lateral", "Lateral & Torque"),
  ("longitudinal", "Longitudinal & ACC"),
  ("mads", "MADS"),
  ("lane_change", "Blinker & Lane Change"),
  ("vehicle", "Vehicle Brand"),
  ("models", "Models"),
  ("vision", "Vision & Speed Limit"),
  ("navigation", "Navigation & Map"),
  ("device", "Device & UI"),
  ("recording", "Recording & Uploads"),
  ("network", "Network & Sunnylink"),
  ("updates", "Updates & Power"),
  ("developer", "Developer"),
  ("hardware", "Hardware & Calibration"),
  ("system", "Version & Onboarding"),
  ("runtime", "Runtime & Diagnostics"),
  ("other", "Other"),
]

# First match wins. A token matches as a prefix; tokens of four or more
# characters may also match anywhere in the key so variants such as
# LiveTorqueParams* still land in the torque group.
_GROUP_RULES = [
  ("carrot_vision", ("CarrotVision", "Livestream", "IsLiveStreaming")),
  ("mads", ("Mads", "TeslaCoopSteering", "TeslaMadsScreenButton")),
  ("lane_change", ("Blinker", "AutoLaneChange", "RoadEdgeLaneChange", "LaneTurn", "IsLdw", "BlindSpot")),
  ("lateral", ("Torque", "Lateral", "Planplus", "NeuralNetworkLateral", "EnforceTorqueControl", "CustomTorqueParams", "Lagd")),
  ("longitudinal", ("AccelPersonality", "CustomAcc", "Longitudinal", "HyundaiLongitudinal", "InitialCruiseSpeed",
                    "DisengageOnAccelerator", "RocketFuel", "StandstillTimer", "IntelligentCruiseButtonManagement",
                    "LeadDepartAlert", "GreenLightAlert", "AlphaLongitudinal")),
  ("vehicle", ("Toyota", "Subaru", "Tesla", "Obd")),
  ("models", ("ModelManager", "ModelRunner", "Blendful", "Chestnut", "PcModel")),
  ("vision", ("VisionSpeedLimit", "VisionTrafficLight", "VisionSign", "VASM", "TrafficLight", "SpeedLimit",
              "MapSpeedLimit", "MapAdvisorySpeedLimit", "SmartCruiseControlVision", "SmartCruiseControlMap")),
  ("navigation", ("Osm", "OSM", "Navigation", "NavDestination", "MapTarget", "Mapd", "NextMap", "RoadName",
                  "Byd", "MapDisplay")),
  ("recording", ("Record", "DisableLogging", "OnroadUploads")),
  ("network", ("Sunnylink", "Gsm", "Network", "SshEnabled", "AdbEnabled", "EnableCopyparty", "Github")),
  ("updates", ("Update", "Updater", "BackupManager", "DoReboot", "DoShutdown", "DoQuit", "DoUninstall",
               "ForcePowerDown", "DisablePowerDown", "MaxTimeOffroad", "QuickBootToggle", "SnoozeUpdate",
               "PandaFlash", "PrimeType")),
  ("device", ("OnroadScreenOff", "AlwaysOnDM", "Show", "DisableDriverCameraIR", "IsMetric", "IsDriverViewEnabled",
              "QuietMode", "RainbowMode", "ScreenSaver", "Brightness", "LanguageSetting", "InteractivityTimeout",
              "ChevronInfo", "TorqueBar", "HideVEgoUI", "TrueVEgoUI", "VisionSignSnapshot", "OffroadMode",
              "HeadlessMode", "OpenpilotEnabledToggle")),
  ("developer", ("CameraDebug", "JoystickDebugMode", "DevUIInfo", "IsDevelopmentBranch", "Git", "Github",
                "HardwareSerial", "UbloxAvailable", "IsTestedBranch", "IsReleaseBranch", "IsReleaseSpBranch")),
  ("hardware", ("Fcam", "Ecam", "WideCalib", "CarPlatform", "CarList", "CarBatteryCapacity", "CameraOffset",
               "LiveParameters", "DeviceBootMode", "PandaHeartbeatLost", "ImuCalib", "InstallationCalib")),
  ("system", ("Version", "InstallDate", "HasAccepted", "Completed", "Training", "Terms", "DongleId", "Pairing")),
  ("runtime", ("IsEngaged", "IsOffroad", "IsRhdDetected", "ControlsReady", "ParamsVersion", "BootCount",
              "CurrentRoute", "CurrentBootlog", "Last", "Uptime", "Athenad", "ApiCache", "Offroad_",
              "SunnylinkCache", "RouteCount", "TripStats", "Notifications", "DriverLockoutCount",
              "DriverTooDistracted", "FirmwareQueryDone", "OnroadCycleRequested")),
]

GROUP_LABELS = dict(GROUP_ORDER)

# The Models page is a curated selector, not a wall of manager bookkeeping.
# Raw Param mechanics stay writable through the API but are not listed.
MODEL_SELECT_KEY = "ModelSelection"
MODEL_VISIBLE_KEYS = {"Blendful", "ModelRunnerOverride"}
PC_MODEL_REF_PREFIX = "PC "

# Complex JSON is mostly runtime state and lookup tables. Only real settings are
# editable as JSON text; everything else is shown read-only so the panel does
# not turn into a wall of editable raw JSON.
JSON_EDIT_KEYS = {"VASMAnnotationConfig"}
CAR_LIST_KEY = "CarList"

_TRUE = {"1", "true", "on", "yes", "y"}

# Keys registered without an explicit default string report ``None`` from
# get_default_value(); fall back to the natural zero value so a freshly unset
# bool/int/float/string is not shown as "modified".
_ZERO_DEFAULTS = {
  ParamKeyType.BOOL: False,
  ParamKeyType.INT: 0,
  ParamKeyType.FLOAT: 0.0,
  ParamKeyType.STRING: "",
}


def _key_name(key) -> str:
  return key.decode() if isinstance(key, bytes) else str(key)


def _is_exposed(name: str) -> bool:
  return not (
    name in EXCLUDED_KEYS
    or name.startswith(EXCLUDED_PREFIXES)
    or name.endswith(EXCLUDED_SUFFIXES)
  )


def _group_for(name: str) -> str:
  # Runtime bookkeeping that also happens to look like a setting.
  if name.startswith(("ApiCache_", "SunnylinkCache_", "Athenad")) or name.endswith("Pid"):
    return "runtime"
  for group, tokens in _GROUP_RULES:
    for token in tokens:
      if name.startswith(token) or (len(token) >= 4 and token in name):
        return group
  return "other"


def _is_model_mechanic(name: str) -> bool:
  """Selection/download bookkeeping the dropdown replaces."""
  return _group_for(name) == "models" and name not in MODEL_VISIBLE_KEYS


def _pc_model_ref(name: str) -> str:
  return f"{PC_MODEL_REF_PREFIX}{name}"


def model_choices(params: Params | None = None) -> list[dict]:
  """Local compiled packages plus the cached downloadable bundles."""
  params = params or Params()
  choices: list[dict] = []
  seen: set[str] = set()

  def add(value: str, label: str, group: str) -> None:
    # The empty ref is the stock/small model, so it has to be a real choice.
    if value not in seen:
      seen.add(value)
      choices.append({"value": value, "label": label, "group": group})

  if PC:
    add("", tr_noop("Stock (small)"), tr_noop("Local Models"))
    try:
      for name in sorted(scan_pc_models()):
        add(_pc_model_ref(name), name, tr_noop("Local Models"))
    except Exception:
      pass

  try:
    sources = [("qcom", "")]
    if chestnut_present():
      sources.append(("chestnut", " (big)"))
    for source, suffix in sources:
      try:
        bundles = get_cached_bundles(params, source)
      except Exception:
        continue
      for bundle in bundles:
        add(bundle.ref, f"{bundle.displayName}{suffix}", tr_noop("Catalog Models"))
  except Exception:
    pass

  return choices


def _selected_model_ref(params: Params, choices: list[dict]) -> str:
  values = {choice["value"] for choice in choices}
  download = params.get("ModelManager_DownloadRef")
  if download and download in values:
    return download
  if PC:
    try:
      # Only an explicit local-package pick is shown as selected. The Param's
      # default is not a user choice, and treating it as one made the selector
      # claim BigVIEW was active after the user picked the small/Default model.
      name = params.get("PcModelName")
    except Exception:
      name = None
    if name and _pc_model_ref(str(name)) in values:
      return _pc_model_ref(str(name))
  for source in ("chestnut", "qcom"):
    bundle = get_selected_bundle(params, source)
    if bundle is not None and bundle.ref in values:
      return bundle.ref
  return choices[0]["value"] if choices else ""


def _model_selection_entry(params: Params, choices: list[dict]) -> dict:
  selected = _selected_model_ref(params, choices)
  return {
    "key": MODEL_SELECT_KEY,
    "type": "string",
    "value": selected,
    "default": selected,
    "modified": False,
    "group": "models",
    "label": tr_noop("Model"),
    "description": [tr_noop("Select which model modeld loads. Local packages are loaded directly; catalog models are downloaded first.")],
    "widget": "select",
    "visible": True,
    "enabled": True,
    "options": choices,
  }


def _apply_model_selection(value, params: Params) -> None:
  ref = str(value or "").strip()

  if ref.startswith(PC_MODEL_REF_PREFIX):
    # A local package drives through the stock runner; clear the bundle slots
    # so modeld does not keep running a downloaded bundle instead.
    pc_name = ref[len(PC_MODEL_REF_PREFIX):]
    params.put("PcModelName", pc_name, block=True)
    for key in ACTIVE_BUNDLE_KEYS.values():
      params.remove(key)
    params.remove("ModelRunnerOverride")
    params.remove("ModelManager_DownloadRef")
    # If switching between local TRT big models (e.g. BigVIEW <-> N16_Nav): restart the TRT daemon
    # (it picks the plan from PcModelName), wait for its new meta, then restart modeld so the
    # client re-maps the new shm layout. manager respawns modeld automatically.
    if pc_name in ("BigVIEW", "N16_Nav"):
      try:
        import subprocess
        script = (
          "rm -f /dev/shm/op_trt_big_meta.json; "
          "systemctl restart trt-daemon-bigview.service; "
          "for i in $(seq 1 60); do [ -f /dev/shm/op_trt_big_meta.json ] && break; sleep 0.5; done; "
          "sleep 0.5; pkill -f '[s]elfdrive.modeld.modeld' || true"
        )
        subprocess.Popen(["/bin/bash", "-c", script], start_new_session=True)
      except Exception:
        pass
  elif ref:
    # Keep the current bundle active until the manager finishes the download,
    # matching the on-device picker.
    params.remove("PcModelName")
    params.put("ModelManager_DownloadRef", ref, block=True)
  else:
    params.remove("PcModelName")
    for key in ACTIVE_BUNDLE_KEYS.values():
      params.remove(key)
    params.remove("ModelManager_DownloadRef")


def _jsonable(value):
  if isinstance(value, datetime.datetime):
    return value.isoformat()
  if isinstance(value, bytes):
    return None
  return value


def _safe_default(params: Params, name: str):
  try:
    default = _jsonable(params.get_default_value(name))
  except Exception:
    default = None
  if default is None:
    try:
      default = _ZERO_DEFAULTS.get(params.get_type(name))
    except Exception:
      default = None
  return default


_TINYGRAD_RUNNER = 1


class _ConditionContext:
  """Resolves Param values and the few computed values used by ui_schema."""

  def __init__(self, params: Params):
    self._params = params
    self._cache: dict[str, object] = {}
    self._has_long: bool | None = None
    self._cp = None
    self._cp_loaded = False
    self._cp_sp = None
    self._cp_sp_loaded = False

  def _get(self, name: str):
    if name not in self._cache:
      try:
        self._cache[name] = self._params.get(name, return_default=True)
      except Exception:
        self._cache[name] = None
    return self._cache[name]

  def _car_params(self):
    """Parse CarParamsPersistent, or None when the car has never been seen."""
    if self._cp_loaded:
      return self._cp
    self._cp_loaded = True
    try:
      raw = self._get("CarParamsPersistent")
      if raw:
        from openpilot.cereal import messaging
        from opendbc.car.structs import car
        self._cp = messaging.log_from_bytes(raw, car.CarParams)
    except Exception:
      self._cp = None
    return self._cp

  def _car_params_sp(self):
    if self._cp_sp_loaded:
      return self._cp_sp
    self._cp_sp_loaded = True
    try:
      raw = self._get("CarParamsSPPersistent")
      if raw:
        from openpilot.cereal import messaging
        from opendbc.car.structs import structs
        self._cp_sp = messaging.log_from_bytes(raw, structs.CarParamsSP)
    except Exception:
      self._cp_sp = None
    return self._cp_sp

  def _has_longitudinal(self) -> bool:
    if self._has_long is not None:
      return self._has_long
    cp = self._car_params()
    if cp is not None:
      self._has_long = bool(cp.openpilotLongitudinalControl)
      return self._has_long
    self._has_long = bool(self._get("AlphaLongitudinalEnabled"))
    return self._has_long

  def _icbm_available(self) -> bool:
    cp_sp = self._car_params_sp()
    return bool(cp_sp is not None and cp_sp.intelligentCruiseButtonManagementAvailable)

  def _icbm_enabled(self) -> bool:
    return self._icbm_available() and bool(self._get("IntelligentCruiseButtonManagement"))

  def get(self, name: str):
    if name == "IsOffroad":
      return bool(self._get("IsOffroad"))
    if name == "IsEngaged":
      return bool(self._get("IsEngaged"))
    if name == "Brand":
      cp = self._car_params()
      return (getattr(cp, "brand", "") or "").lower() if cp is not None else ""
    if name == "HasLongitudinalControl":
      return self._has_longitudinal()
    if name == "PcmCruise":
      cp = self._car_params()
      return bool(cp is not None and cp.pcmCruise)
    if name == "ICBMAvailable":
      return self._icbm_available()
    if name == "ICBMEnabled":
      return self._icbm_enabled()
    if name == "LongitudinalOrICBM":
      return self._has_longitudinal() or self._icbm_enabled()
    if name == "CustomAccAvailable":
      cp = self._car_params()
      not_pcm = bool(cp is not None and not cp.pcmCruise)
      return (self._has_longitudinal() and not_pcm) or self._icbm_enabled()
    if name == "SLAvailable":
      cp = self._car_params()
      brand = (getattr(cp, "brand", "") or "").lower() if cp is not None else ""
      if brand == "rivian":
        return False
      if brand == "tesla" and bool(self._get("IsReleaseSpBranch")):
        return False
      return self._has_longitudinal() or self._icbm_enabled()
    if name == "HasBSM":
      cp = self._car_params()
      if cp is None:
        return False
      try:
        from opendbc.sunnypilot.car.interfaces import has_bsm
        return bool(has_bsm(cp, self._car_params_sp()))
      except Exception:
        return False
    if name == "AlphaLongAvailable":
      if self._get("CarPlatformBundle"):
        return True
      cp = self._car_params()
      return bool(cp is not None and cp.alphaLongitudinalAvailable)
    if name == "ToyotaTSS2Available":
      cp = self._car_params()
      if cp is None or (getattr(cp, "brand", "") or "").lower() != "toyota":
        return False
      if bool(self._get("ToyotaEnforceStockLongitudinal")) or bool(self._get("IsEngaged")):
        return False
      try:
        from opendbc.car.toyota.values import ToyotaFlags
        return self._has_longitudinal() and bool(cp.flags & ToyotaFlags.TSS2)
      except Exception:
        return False
    if name == "SubaruStopAndGoAvailable":
      if self._get("CarPlatformBundle"):
        return True
      cp = self._car_params()
      if cp is None or (getattr(cp, "brand", "") or "").lower() != "subaru":
        return False
      try:
        from opendbc.car.subaru.values import SubaruFlags
        blocked = SubaruFlags.GLOBAL_GEN2 | SubaruFlags.HYBRID
        return not bool(cp.flags & blocked)
      except Exception:
        return False
    if name == "TeslaHasVehicleBus":
      cp_sp = self._car_params_sp()
      cp = self._car_params()
      if cp is None or (getattr(cp, "brand", "") or "").lower() != "tesla" or cp_sp is None:
        return False
      try:
        from opendbc.sunnypilot.car.tesla.values import TeslaFlagsSP
        return bool(cp_sp.flags & TeslaFlagsSP.HAS_VEHICLE_BUS)
      except Exception:
        return False
    if name == "TinygradRunner":
      override = self._get("ModelRunnerOverride")
      if override is not None:
        try:
          return int(override) == _TINYGRAD_RUNNER
        except (TypeError, ValueError):
          return False
      try:
        return int(self._get("ModelRunnerTypeCache") or -1) == _TINYGRAD_RUNNER
      except (TypeError, ValueError):
        return False
    if name == "ActiveBundle":
      return bool(self._get("ModelManager_ActiveBundle") or self._get("ModelManager_ActiveBundleChestnut"))
    if name == "TorqueSlidersEnabled":
      return bool(self._get("TorqueParamsOverrideEnabled")) or bool(self._get("IsOffroad"))
    if name == "StopAndGoAvailable":
      return (self._has_longitudinal()
              and not bool(self._get("ToyotaEnforceStockLongitudinal"))
              and not bool(self._get("IsEngaged")))
    return self._get(name)


def _rule_holds(ctx: _ConditionContext, rule: tuple) -> bool:
  key, op = rule[0], rule[1]
  operand = rule[2] if len(rule) > 2 else None
  value = ctx.get(key)
  try:
    if op == "truthy":
      return bool(value)
    if op == "falsy":
      return not bool(value)
    if op == "eq":
      return value == operand
    if op == "ne":
      return value != operand
    if op == "in":
      return value in operand
    if op == "not_in":
      return value not in operand
    if op == "gt":
      return value is not None and float(value) > operand
    if op == "gte":
      return value is not None and float(value) >= operand
    if op == "lt":
      return value is not None and float(value) < operand
    if op == "lte":
      return value is not None and float(value) <= operand
  except (TypeError, ValueError):
    return False
  return False


def _widget_for(name: str, key_type: ParamKeyType) -> str:
  widget = SETTINGS.get(name, {}).get("widget")
  if widget:
    return widget
  if key_type == ParamKeyType.BOOL:
    return "switch"
  if key_type == ParamKeyType.JSON:
    return "json" if name in JSON_EDIT_KEYS else "info"
  if key_type in (ParamKeyType.INT, ParamKeyType.FLOAT):
    return "number"
  return "text"


def _entry(params: Params, name: str, ctx: _ConditionContext | None = None) -> dict:
  key_type = params.get_type(name)
  default = _safe_default(params, name)
  try:
    # Effective value: fall back to the registered default when unset.
    value = _jsonable(params.get(name, return_default=True))
  except Exception:
    value = None
  if value is None and default is not None:
    # get() reports None for keys registered without a default string even
    # though they are unset, so treat them as the zero/default value.
    value = default
  meta = PARAM_META.get(name, {})
  spec = SETTINGS.get(name, {})
  ctx = ctx or _ConditionContext(params)
  # A "<Param>Lock" key pins the setting; the on-device list disables the row.
  locked = bool(ctx.get(name + "Lock"))
  entry = {
    "key": name,
    "type": key_type.name.lower(),
    "value": value,
    "default": default,
    "modified": value != default,
    "group": _group_for(name),
    "label": meta.get("label"),
    "description": meta.get("description"),
    "widget": _widget_for(name, key_type),
    "visible": all(_rule_holds(ctx, rule) for rule in spec.get("show_if", ())),
    "enabled": not locked and not spec.get("readonly") and all(_rule_holds(ctx, rule) for rule in spec.get("enable_if", ())),
    "readonly": bool(spec.get("readonly")),
  }
  for field in ("min", "max", "step", "step_metric", "scale", "format", "map", "options",
                "switch_on", "switch_off"):
    if field in spec:
      entry[field] = spec[field]
  # Some segmented controls disable individual buttons instead of the whole row
  # (e.g. Speed Limit Assist without longitudinal control).
  option_rules = spec.get("option_enable_if")
  if option_rules:
    entry["disabled_options"] = [
      value for value, rules in option_rules
      if not all(_rule_holds(ctx, rule) for rule in rules)
    ]
  return entry


def list_params(params: Params | None = None) -> list[dict]:
  params = params or Params()
  ctx = _ConditionContext(params)
  result = []
  for raw_key in params.all_keys():
    name = _key_name(raw_key)
    if not _is_exposed(name) or _is_model_mechanic(name):
      continue
    try:
      key_type = params.get_type(name)
    except Exception:
      continue
    if key_type not in EDITABLE_TYPES:
      continue
    result.append(_entry(params, name, ctx))
  result.sort(key=lambda item: item["key"].lower())
  return result


def _has_model_params(items: list[dict]) -> bool:
  return any(item["key"] in MODEL_VISIBLE_KEYS or _is_model_mechanic(item["key"]) for item in items)


NOA_NAV_INPUT_KEY = "BydNoaModelNavInput"
NOA_NAV_INPUT_PATH = "/applog/sunnypilot/params/d/BydNoaModelNavInput"
BIGVIEW_PRECISION_KEY = "BigViewPrecision"
BIGVIEW_PRECISION_PATH = "/applog/sunnypilot/params/d/BigViewPrecision"
BIGVIEW_PRECISION_PLANS = {
  "fp16": "/userdata/sunnypilot/tmpwork/big_fp16_opt.plan",
  "fp32": "/userdata/sunnypilot/tmpwork/big_f32.plan",
}
PATH_BAND_KEY = "OPPathBand"
PATH_BAND_PATH = "/applog/sunnypilot/params/d/OPPathBand"
AR_ARROW_KEY = "ARArrowOverlay"
AR_ARROW_PATH = "/applog/sunnypilot/params/d/ARArrowOverlay"
BAND_OPACITY_KEY = "OPBandOpacity"
BAND_OPACITY_PATH = "/applog/sunnypilot/params/d/OPBandOpacity"
ARROW_OPACITY_KEY = "ARArrowOpacity"
ARROW_OPACITY_PATH = "/applog/sunnypilot/params/d/ARArrowOpacity"


def _read_pct_param(path: str, default: int) -> int:
  try:
    with open(path, "r", encoding="utf-8") as f:
      v = int(float(f.read().strip()))
      return max(10, min(100, v))
  except Exception:
    return default


def _write_pct_param(path: str, val, default: int) -> int:
  import os
  try:
    v = int(float(val))
  except Exception:
    v = default
  v = max(10, min(100, v))
  os.makedirs(os.path.dirname(path), exist_ok=True)
  tmp = path + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    f.write(str(v))
  os.chmod(tmp, 0o666)
  os.replace(tmp, path)
  return v


def _band_opacity_entry() -> dict:
  cur = _read_pct_param(BAND_OPACITY_PATH, 68)
  return {
    "key": BAND_OPACITY_KEY,
    "type": "int",
    "value": cur,
    "default": 68,
    "modified": cur != 68,
    "group": "navigation",
    "label": "规划底带透明度（%）",
    "description": [
      "微调默认/彩虹轨迹底带的透明度（10%~100%，推荐 60%~75%）。实时生效，方便上路调出最优比例。"
    ],
    "widget": "int",
    "min": 10,
    "max": 100,
    "step": 5,
    "unit": "%",
    "visible": True,
    "enabled": True,
  }


def _arrow_opacity_entry() -> dict:
  cur = _read_pct_param(ARROW_OPACITY_PATH, 95)
  return {
    "key": ARROW_OPACITY_KEY,
    "type": "int",
    "value": cur,
    "default": 95,
    "modified": cur != 95,
    "group": "navigation",
    "label": "AR 箭头透明度（%）",
    "description": [
      "微调 AR 流动中轴箭头的透明度（10%~100%，推荐 80%~100%）。实时生效，避免夜间刺眼或与底带互抢。"
    ],
    "widget": "int",
    "min": 10,
    "max": 100,
    "step": 5,
    "unit": "%",
    "visible": True,
    "enabled": True,
  }


def _read_path_band() -> str:
  try:
    with open(PATH_BAND_PATH, "r", encoding="utf-8") as f:
      v = f.read().strip()
      return v if v in ("0", "1") else "0"
  except Exception:
    return "0"


def _write_path_band(val) -> str:
  import os
  s = "1" if str(val).strip() == "1" else "0"
  os.makedirs(os.path.dirname(PATH_BAND_PATH), exist_ok=True)
  tmp = PATH_BAND_PATH + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    f.write(s)
  os.chmod(tmp, 0o666)
  os.replace(tmp, PATH_BAND_PATH)
  return s


def _path_band_entry() -> dict:
  cur = _read_path_band()
  return {
    "key": PATH_BAND_KEY,
    "type": "string",
    "value": cur,
    "default": "0",
    "modified": cur != "0",
    "group": "navigation",
    "label": "OP 规划底带",
    "description": [
      "选择左侧实景画面中间规划轨的底带样式：模型默认（青绿/随皮肤）或特斯拉彩虹（自动降透明以融合 AR 箭头）。"
    ],
    "widget": "select",
    "options": [
      {"value": "0", "label": "模型默认（青绿 / 随皮肤）"},
      {"value": "1", "label": "特斯拉彩虹（融合降透明）"},
    ],
    "visible": True,
    "enabled": True,
  }


def _read_ar_arrow() -> bool:
  try:
    with open(AR_ARROW_PATH, "r", encoding="utf-8") as f:
      return f.read().strip() != "0"
  except Exception:
    return True


def _write_ar_arrow(val: bool) -> bool:
  import os
  os.makedirs(os.path.dirname(AR_ARROW_PATH), exist_ok=True)
  tmp = AR_ARROW_PATH + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    f.write("1" if val else "0")
  os.chmod(tmp, 0o666)
  os.replace(tmp, AR_ARROW_PATH)
  return bool(val)


def _ar_arrow_entry() -> dict:
  cur = _read_ar_arrow()
  return {
    "key": AR_ARROW_KEY,
    "type": "bool",
    "value": cur,
    "default": True,
    "modified": not cur,
    "group": "navigation",
    "label": "AR 流动箭头叠加",
    "description": [
      "可独立叠加在默认或彩虹底带上方：直行显示高对比流动中轴箭头（彩虹底带自动配纯白描边箭），转弯前 300m 自动压暗底带切明黄并悬浮转向大箭头。"
    ],
    "widget": "switch",
    "visible": True,
    "enabled": True,
  }


def _read_noa_nav_input() -> bool:
  try:
    with open(NOA_NAV_INPUT_PATH, "r", encoding="utf-8") as f:
      return f.read().strip() == "1"
  except Exception:
    return False


def _write_noa_nav_input(val: bool) -> bool:
  import os
  os.makedirs(os.path.dirname(NOA_NAV_INPUT_PATH), exist_ok=True)
  tmp = NOA_NAV_INPUT_PATH + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    f.write("1" if val else "0")
  os.chmod(tmp, 0o666)
  os.replace(tmp, NOA_NAV_INPUT_PATH)
  return bool(val)


def _read_bigview_precision() -> str:
  try:
    with open(BIGVIEW_PRECISION_PATH, "r", encoding="utf-8") as f:
      val = f.read().strip().lower()
    if val in BIGVIEW_PRECISION_PLANS:
      return val
  except Exception:
    pass
  return "fp16"


def _write_bigview_precision(val) -> str:
  import os
  norm = str(val or "").strip().lower()
  if norm not in BIGVIEW_PRECISION_PLANS:
    raise ValueError(f"invalid BigViewPrecision: {val!r} (expected fp16 or fp32)")
  os.makedirs(os.path.dirname(BIGVIEW_PRECISION_PATH), exist_ok=True)
  tmp = BIGVIEW_PRECISION_PATH + ".tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    f.write(norm)
  os.chmod(tmp, 0o666)
  os.replace(tmp, BIGVIEW_PRECISION_PATH)
  return norm


def _live_trt_plan() -> str:
  try:
    with open("/dev/shm/op_trt_big_meta.json", "r", encoding="utf-8") as f:
      return str(json.load(f).get("plan") or "")
  except Exception:
    return ""


def _restart_bigview_daemon() -> None:
  import subprocess
  script = (
    "rm -f /dev/shm/op_trt_big_meta.json; "
    "systemctl restart trt-daemon-bigview.service; "
    "for i in $(seq 1 60); do [ -f /dev/shm/op_trt_big_meta.json ] && break; sleep 0.5; done; "
    "sleep 0.5; pkill -f '[s]elfdrive.modeld.modeld' || true"
  )
  try:
    subprocess.Popen(["/bin/bash", "-c", script], start_new_session=True)
  except Exception:
    pass


def _bigview_precision_entry() -> dict:
  cur = _read_bigview_precision()
  return {
    "key": BIGVIEW_PRECISION_KEY,
    "type": "string",
    "value": cur,
    "default": "fp16",
    "modified": cur != "fp16",
    "group": "models",
    "label": "BigVIEW 推理精度（FP16 / FP32）",
    "description": [
      "在 FP16 混合精度（big_fp16_opt.plan，推荐，约 18.5 ms）与 FP32 原始精度（big_f32.plan，备份，约 24.8 ms）之间一键切换，自动重启 TensorRT 引擎。请停车/退出巡航后操作。"
    ],
    "widget": "select",
    "visible": True,
    "enabled": True,
    "livePlan": _live_trt_plan(),
    "options": [
      {"value": "fp16", "label": "FP16 混合精度（推荐 ~18.5 ms）"},
      {"value": "fp32", "label": "FP32 原始精度（对比 ~24.8 ms）"},
    ],
  }


def _noa_nav_input_entry() -> dict:
  cur = _read_noa_nav_input()
  return {
    "key": NOA_NAV_INPUT_KEY,
    "type": "bool",
    "value": cur,
    "default": False,
    "modified": cur,
    "group": "navigation",
    "label": "开启高速 NOA（大模型导航融合）",
    "description": [
      "优先将高德高精车道图（lane_map.json）与全局最优车道带（lane_route.json，回退 road_accumulator.tsv / web_nav.json）输入 BigVIEW / N16 大模型，实现路口提前选道与转弯引导（默认关闭，建议上车核对上方灰度预览图对齐后再开启）。"
    ],
    "widget": "switch",
    "visible": True,
    "enabled": True,
  }


def catalog(params: Params | None = None) -> dict:
  """Return the grouped parameter catalog plus the category order."""
  params = params or Params()
  items = list_params(params)
  # Replace the ModelManager bookkeeping rows with one model dropdown.
  if _has_model_params(items):
    choices = model_choices(params)
    if choices:
      # Keep the selector at the top of the Models group.
      index = next((i for i, item in enumerate(items) if item["group"] == "models"), len(items))
      items.insert(index, _bigview_precision_entry())
      items.insert(index, _model_selection_entry(params, choices))
  # Inject NOA model nav input + decoupled OPPathBand/ARArrowOverlay + opacity tuning into navigation group.
  nav_idx = next((i for i, item in enumerate(items) if item["group"] == "navigation"), len(items))
  items.insert(nav_idx, _arrow_opacity_entry())
  items.insert(nav_idx, _band_opacity_entry())
  items.insert(nav_idx, _ar_arrow_entry())
  items.insert(nav_idx, _path_band_entry())
  items.insert(nav_idx, _noa_nav_input_entry())
  counts = Counter(item["group"] for item in items)
  groups = [
    {"id": group, "label": label, "count": counts[group]}
    for group, label in GROUP_ORDER
    if counts[group]
  ]
  return {"groups": groups, "params": items}


# Writing these restarts sunnypilot when the car is powered on.
RESTART_TOGGLES = {
  "OpenpilotEnabledToggle", "RecordFront", "RecordAudio",
  "ToyotaStopAndGoHack", "ToyotaTSS2Smooth", "ToyotaEnhancedBsm", "ToyotaAutoHold", "ToyotaTSS2Long",
}
TOYOTA_ENFORCE_STOCK = "ToyotaEnforceStockLongitudinal"


def _apply_side_effects(name: str, params: Params) -> None:
  """Mirror the non-storage effects of the on-device rows.

  The toggles page flags these keys as needing a restart, and the Quickboot row
  creates/removes the prebuilt marker file so the change actually takes effect.
  """
  if name in RESTART_TOGGLES:
    # Toyota only restarts when the toggle is turned on.
    if not name.startswith("Toyota") or bool(params.get(name, return_default=True)):
      try:
        params.put("OnroadCycleRequested", True, block=True)
      except Exception:
        pass
  elif name == TOYOTA_ENFORCE_STOCK:
    try:
      if bool(params.get(name, return_default=True)):
        # Enforcing factory longitudinal control clears the competing modes,
        # exactly like the on-device confirmation flow.
        for key in ("AlphaLongitudinalEnabled", "ToyotaStopAndGoHack", "ToyotaTSS2Smooth"):
          params.put(key, False, block=True)
      params.put("OnroadCycleRequested", True, block=True)
    except Exception:
      pass
  elif name == "HeadlessMode":
    # The on-device toggle turns the browser viewer on with headless mode:
    # there is no screen left to start it from. Turning headless off leaves
    # sunnypilot Vision as the user had it.
    if bool(params.get(name, return_default=True)):
      try:
        params.put("CarrotVisionEnabled", True, block=True)
      except Exception:
        pass
  elif name == "QuickBootToggle":
    try:
      import os
      from openpilot.common.hardware import PC
      from openpilot.common.hardware.hw import Paths
      path = os.path.join(Paths.comma_home(), "prebuilt") if PC else "/data/openpilot/prebuilt"
      if bool(params.get_bool("QuickBootToggle")):
        open(path, "a").close()
      elif os.path.exists(path):
        os.remove(path)
    except Exception:
      pass


def _coerce(key: str, key_type: ParamKeyType, value):
  if key_type == ParamKeyType.BOOL:
    if isinstance(value, bool):
      return value
    return str(value).strip().lower() in _TRUE
  if key_type == ParamKeyType.INT:
    return int(value)
  if key_type == ParamKeyType.FLOAT:
    return float(value)
  if key_type == ParamKeyType.STRING:
    return str(value)
  if key_type == ParamKeyType.TIME:
    if isinstance(value, datetime.datetime):
      return value
    return datetime.datetime.fromisoformat(str(value))
  if key_type == ParamKeyType.JSON:
    if isinstance(value, (dict, list)):
      return value
    text = str(value).strip()
    if not text:
      raise ValueError("empty JSON value")
    return json.loads(text)
  raise ValueError(f"unsupported param type: {key_type.name}")


def set_param(key: str, value, params: Params | None = None) -> dict:
  params = params or Params()
  name = _key_name(key)

  if name == MODEL_SELECT_KEY:
    _apply_model_selection(value, params)
    return _model_selection_entry(params, model_choices(params))

  if name == BIGVIEW_PRECISION_KEY:
    prec = _write_bigview_precision(value)
    cur_pc = str(params.get("PcModelName") or "").strip() if PC else ""
    if cur_pc != "N16_Nav":
      _restart_bigview_daemon()
    entry = _bigview_precision_entry()
    entry["targetPlan"] = BIGVIEW_PRECISION_PLANS[prec]
    return entry

  if name == NOA_NAV_INPUT_KEY:
    parsed_b = value if isinstance(value, bool) else str(value).strip().lower() in _TRUE
    _write_noa_nav_input(parsed_b)
    return _noa_nav_input_entry()

  if name == PATH_BAND_KEY:
    _write_path_band(value)
    return _path_band_entry()

  if name == AR_ARROW_KEY:
    parsed_b = value if isinstance(value, bool) else str(value).strip().lower() in _TRUE
    _write_ar_arrow(parsed_b)
    return _ar_arrow_entry()

  if name == BAND_OPACITY_KEY:
    _write_pct_param(BAND_OPACITY_PATH, value, 68)
    return _band_opacity_entry()

  if name == ARROW_OPACITY_KEY:
    _write_pct_param(ARROW_OPACITY_PATH, value, 95)
    return _arrow_opacity_entry()

  if not _is_exposed(name):
    raise PermissionError(f"{name} is not editable from the web")
  if SETTINGS.get(name, {}).get("readonly"):
    raise PermissionError(f"{name} is a read-only status row in the web UI")

  key_type = params.get_type(name)  # raises UnknownKeyName for unknown keys
  if key_type not in EDITABLE_TYPES:
    raise ValueError(f"{name} is a {key_type.name} value and cannot be edited as text")

  parsed = _coerce(name, key_type, value)
  params.put(name, parsed, block=True)
  _apply_side_effects(name, params)
  return _entry(params, name)


def reset_param(key: str, params: Params | None = None) -> dict:
  params = params or Params()
  name = _key_name(key)

  if name == MODEL_SELECT_KEY:
    _apply_model_selection("", params)
    return _model_selection_entry(params, model_choices(params))

  if name == BIGVIEW_PRECISION_KEY:
    _write_bigview_precision("fp16")
    cur_pc = str(params.get("PcModelName") or "").strip() if PC else ""
    if cur_pc != "N16_Nav":
      _restart_bigview_daemon()
    return _bigview_precision_entry()

  if name == NOA_NAV_INPUT_KEY:
    _write_noa_nav_input(False)
    return _noa_nav_input_entry()

  if name == PATH_BAND_KEY:
    _write_path_band("0")
    return _path_band_entry()

  if name == AR_ARROW_KEY:
    _write_ar_arrow(True)
    return _ar_arrow_entry()

  if name == BAND_OPACITY_KEY:
    _write_pct_param(BAND_OPACITY_PATH, 68, 68)
    return _band_opacity_entry()

  if name == ARROW_OPACITY_KEY:
    _write_pct_param(ARROW_OPACITY_PATH, 95, 95)
    return _arrow_opacity_entry()

  if not _is_exposed(name):
    raise PermissionError(f"{name} is not editable from the web")
  if SETTINGS.get(name, {}).get("readonly"):
    raise PermissionError(f"{name} is a read-only status row in the web UI")

  params.remove(name)
  return _entry(params, name)
