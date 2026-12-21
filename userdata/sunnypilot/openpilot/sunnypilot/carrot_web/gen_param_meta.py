#!/usr/bin/env python3
"""Regenerate param_meta.py from the on-device settings UI.

The web parameter panel shows raw Param keys by default, which means a Chinese
(or any non-English) user sees ``CarrotVisionEnabled`` instead of the translated
label already used by the on-device settings screen.  This tool walks the UI
source, pairs every Param key with the title/description strings used for it,
and writes the resulting msgid mapping into ``param_meta.py``.

Run from the repository root:

    python3 openpilot/sunnypilot/carrot_web/gen_param_meta.py
"""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
UI_ROOTS = [
  ROOT / "openpilot/selfdrive/ui",
  ROOT / "openpilot/system/ui",
]
PARAMS_KEYS = ROOT / "openpilot/common/params_keys.h"
OUT = Path(__file__).resolve().with_name("param_meta.py")

_DESC_SECOND = {"toggle_item_sp", "multiple_button_item_sp"}

# Settings that are wired through custom callbacks (or have no title in the
# on-device layout) but still deserve a human readable label in the web panel.
# Msgids are kept in web_strings.py so the translation extractor sees them.
_EXTRA_META = {
  "AccelPersonality": "Acceleration Personality",
  "AccelPersonalityEnabled": "Custom Acceleration Personality",
  "BackupManager_CreateBackup": "Backup Settings",
  "BackupManager_RestoreVersion": "Restore Settings",
  "Brightness": "Brightness",
  "CameraDebugExpGain": "Camera Exposure Gain",
  "CameraDebugExpTime": "Camera Exposure Time",
  "DisableDriverCameraIR": "Disable IR Driver Camera",
  "DisableLogging": "Disable Logging",
  "DisablePowerDown": "Disable Power Down",
  "DoQuit": "Quit",
  "DoReboot": "Reboot",
  "DoShutdown": "Power Off",
  "DoUninstall": "Uninstall",
  "ForcePowerDown": "Force Power Down",
  "GsmApn": "APN Setting",
  "InitialCruiseSpeedKph": "Initial Max Speed",
  "IsDriverViewEnabled": "Driver Camera Preview",
  "IsLiveStreaming": "Live Streaming",
  "LanguageSetting": "Language",
  "LivestreamEncoderBitrate": "Livestream Bitrate",
  "LivestreamRequestKeyframe": "Request Keyframe",
  "MapAdvisorySpeedLimit": "Map Advisory Speed Limit",
  "MapSpeedLimit": "Map Speed Limit",
  "ModelRunnerOverride": "v2 Model Runner",
  "NavDestination": "Navigation Destination",
  "NetworkMetered": "Metered Network",
  "ObdMultiplexingChanged": "OBD Multiplexing Changed",
  "ObdMultiplexingEnabled": "OBD Multiplexing",
  "OffroadMode": "Offroad Mode",
  "OnroadUploads": "Onroad Uploads",
  "PlanplusControl": "Planplus",
  "PrimeType": "Prime Type",
  "QuietMode": "Quiet Mode",
  "SnoozeUpdate": "Snooze Update",
  "SpeedLimitValueOffset": "Speed Limit Value Offset",
  "TorqueControlTune": "Torque Control Tune Version",
  # Developer / build information.
  "GitBranch": ("Git Branch", "Git branch of the running build."),
  "GitCommit": ("Git Commit", "Commit hash of the running build."),
  "GitCommitDate": ("Git Commit Date", "Date of the running build commit."),
  "GitDiff": ("Git Working Tree Changes", "Shows whether the working tree has uncommitted changes."),
  "GitRemote": ("Git Remote", "Git remote used for updates."),
  "HardwareSerial": ("Hardware Serial", "Serial number of the device hardware."),
  "IsDevelopmentBranch": ("Development Branch", "Whether the running build comes from a development branch."),
  "IsReleaseBranch": ("Release Branch", "Whether the running build comes from the release branch."),
  "IsReleaseSpBranch": ("sunnypilot Release Branch", "Whether the running build comes from the sunnypilot release branch."),
  "IsTestedBranch": ("Tested Branch", "Whether the running build comes from a tested branch."),
  "UbloxAvailable": ("u-blox GPS Detected", "Whether a u-blox GPS receiver is available."),
  # Device state.
  "AlwaysOnDMLock": ("Always-On Driver Monitoring Lock", "Locks the always-on driver monitoring setting."),
  "OnroadScreenOffBrightnessMigrated": ("Onroad Screen-Off Brightness Migrated",
                                        "Internal marker for the onroad screen-off brightness migration."),
  "OnroadScreenOffTimerMigrated": ("Onroad Screen-Off Timer Migrated",
                                   "Internal marker for the onroad screen-off timer migration."),
  # Hardware and calibration.
  "CarBatteryCapacity": ("Vehicle Battery Capacity", "Battery capacity reported by the vehicle."),
  "CarList": ("Supported Vehicle List", "List of supported vehicles for the selected platform."),
  "CarPlatformBundle": ("Vehicle Platform Bundle", "Platform bundle used to identify the vehicle."),
  # IMU installation calibration (BYD onboard IMU bridge). ImuCalibState is a live status row:
  # ui_schema renders it read-only with the option labels. Msgids are Chinese on purpose - the
  # on-device UI is Chinese-first (same convention as the vehicle settings layout).
  "ImuCalibState": ("IMU 标定状态", "IMU 安装矩阵在线标定的实时状态(由 BYD 传感器桥上报)。"),
  # HD map (in-vehicle local HD data source). Same rows as the on-device 地图 settings page;
  # the toggle/rows are callback-wired there, so the labels live here.
  "BydHdMapEnable": ("启用高精地图", "使用车机本地高精数据源: 导航限速、车道引导与高精定位。"),
  "BydHdMapDebugLog": ("高精地图调试日志", "开启后数据桥每秒输出连接与订阅诊断。"),
  "BydNavDestRequest": ("目的地请求", '一次性触发: 写入 {"lat","lon","seq"} JSON, 数据桥据此向车机导航发起算路。'),
  "BydNavDestStatus": ("目的地请求状态", "数据桥对最近一次目的地请求的处理结果(只读)。"),
  "BydNavPreferences": ("导航路线", "车机可给出多条备选路线, 选路在车机端完成; 此处显示当前路线编号与备选数量(只读)。"),
  # NOA lane guidance (nav_lane_guidance). Labels live here because the rows are
  # callback-wired / not present in the raylib layouts.
  "BydNoaLaneGuidance": ("导航车道引导", "沿导航推荐车道自动变道(逐道执行, 变道后强制沉降复核)。"),
  "BydNoaLanePrep": ("变道预备", "推荐车道暂时无法标定时, 先向导航侧向准备一个车道。"),
  "BydNoaLaneProofPrompt": ("右侧变道需确认", "高速/快速路无车道清单时的向右变道仅提示, 由驾驶员打灯执行。"),
  "BydNoaBasePrepDist": ("变道窗口上限", "开始准备变道时距路口的最大距离(米, 0=不限制)。"),
  "BydNoaLaneScalePerLane": ("每车道提前量", "每多跨越一个车道追加的提前量比例(50=默认)。"),
  "EcamIntrinsics": ("E-Camera Intrinsics", "Calibration intrinsics for the external camera."),
  "FcamCalibResult": ("Front Camera Calibration Result", "Result of the front camera calibration."),
  "FcamIntrinsics": ("Front Camera Intrinsics", "Calibration intrinsics for the front camera."),
  "FcamLiveActive": ("Front Camera Live Calibration", "Whether live front camera calibration is active."),
  "LiveParameters": ("Live Vehicle Parameters", "Learned vehicle parameters from real-time driving."),
  "PandaHeartbeatLost": ("Panda Heartbeat Lost", "Whether communication with the panda interface was lost."),
  "WideCalibActive": ("Wide Camera Calibration Active", "Whether wide camera calibration is running."),
  "WideCalibResult": ("Wide Camera Calibration Result", "Result of the wide camera calibration."),
  # Lateral control state.
  "LagdValueCache": ("Live Torque Delay Cache", "Cached learned steering delay values."),
  "TorqueControlTuneMigrated": ("Torque Control Tune Migrated", "Internal marker for the torque tune migration."),
  # Model management.
  "ChestnutActive": ("Chestnut Model Active", "Whether the Chestnut model is active."),
  "ChestnutLoading": ("Chestnut Model Loading", "Whether the Chestnut model is loading."),
  "ChestnutRetry": ("Chestnut Model Retry", "Requests a retry for the Chestnut model."),
  "ModelManager_ActiveBundle": ("Active Model Bundle", "Currently active driving model bundle."),
  "ModelManager_ActiveBundleChestnut": ("Active Chestnut Bundle", "Currently active Chestnut model bundle."),
  "ModelManager_ActiveBundleUSBGPU": ("Active USB GPU Bundle", "Currently active model bundle for the USB GPU."),
  "ModelManager_ActiveJson": ("Active Model Metadata", "Metadata for the active model."),
  "ModelManager_ClearCache": ("Clear Model Cache", "Deletes downloaded model files."),
  "ModelManager_DownloadRef": ("Model Download Reference", "Reference used to download the selected model."),
  "ModelManager_Favs": ("Favorite Models", "Models marked as favorites."),
  "ModelManager_LastSyncTime": ("Model List Last Sync", "Last time the model list was synced."),
  "ModelManager_LastSyncTime_Chestnut": ("Chestnut List Last Sync", "Last time the Chestnut model list was synced."),
  "ModelManager_ModelsCache": ("Model Cache", "Cached list of available models."),
  "ModelManager_ModelsCache_Chestnut": ("Chestnut Model Cache", "Cached list of available Chestnut models."),
  "ModelRunnerTypeCache": ("Model Runner Cache", "Cached model runner type."),
  "Offroad_ChestnutBranch": ("Chestnut Branch", "Branch used by the Chestnut model."),
  "Offroad_ChestnutModelError": ("Chestnut Model Error", "Error reported by the Chestnut model."),
  "Offroad_ChestnutNotDetected": ("Chestnut Not Detected", "Whether the Chestnut hardware was not detected."),
  "Offroad_ChestnutOverheated": ("Chestnut Overheated", "Whether the Chestnut hardware overheated."),
  "Offroad_ChestnutPcieUnavailable": ("Chestnut PCIe Unavailable", "Whether the Chestnut PCIe link is unavailable."),
  "Offroad_ChestnutUncompiled": ("Chestnut Model Not Compiled", "Whether the Chestnut model needs compilation."),
  "Offroad_ChestnutUpdateFailed": ("Chestnut Update Failed", "Whether the Chestnut update failed."),
  "Offroad_ChestnutUsbSlow": ("Chestnut USB Slow", "Whether the Chestnut USB link is slow."),
  # Navigation and map data.
  "Mapd_ClearCache": ("Clear Map Cache", "Deletes downloaded map data."),
  "MapdVersion": ("Map Data Version", "Version of the installed map data."),
  "MapTargetVelocities": ("Map Target Velocities", "Target velocities received from the map."),
  "OsmDbUpdatesCheck": ("Check for Map Updates", "Starts a map data update check."),
  "OSMDownloadBounds": ("Map Download Bounds", "Geographic bounds of the map download."),
  "OsmDownloadedDate": ("Map Download Date", "Date the map data was downloaded."),
  "OSMDownloadLocations": ("Map Download Locations", "Locations selected for map download."),
  "OSMDownloadProgress": ("Map Download Progress", "Progress of the map download."),
  "OsmLocal": ("Local Map Data", "Whether local OpenStreetMap data is available."),
  "OsmLocationName": ("Map Region Code", "Code of the selected map region."),
  "OsmLocationTitle": ("Map Region Name", "Display name of the selected map region."),
  "OsmLocationUrl": ("Map Region URL", "OpenStreetMap URL of the selected region."),
  "OsmStateName": ("Map State Code", "Code of the selected map state."),
  "OsmStateTitle": ("Map State Name", "Display name of the selected map state."),
  "OsmWayTest": ("Test OSM Road Lookup", "Tests road name lookup from OpenStreetMap."),
  "RoadName": ("Current Road Name", "Road name resolved from the map for the current position."),
  # Network and Sunnylink.
  "CompletedSunnylinkConsentVersion": ("Sunnylink Consent Version",
                                       "Version of the Sunnylink consent that was accepted."),
  "GithubSshKeys": ("GitHub SSH Keys", "Whether GitHub SSH keys are configured."),
  "GithubUsername": ("GitHub Username", "GitHub username used for SSH access."),
  "LastSunnylinkPingTime": ("Sunnylink Last Ping", "Last time the device contacted Sunnylink."),
  "SunnylinkDongleId": ("Sunnylink Dongle ID", "Dongle ID registered with Sunnylink."),
  "SunnylinkTempFault": ("Sunnylink Temporary Fault", "Temporary Sunnylink connection fault."),
  # Recording.
  "RecordFrontLock": ("Driver Camera Recording Lock", "Locks the driver camera recording setting."),
  # Runtime and diagnostics.
  "BootCount": ("Boot Count", "Number of times the device has booted."),
  "ControlsReady": ("Controls Ready", "Whether the controls process is ready."),
  "CurrentBootlog": ("Current Boot Log", "Log file for the current boot."),
  "CurrentRoute": ("Current Route", "Route currently being recorded."),
  "DriverLockoutCount": ("Driver Lockout Count", "Number of driver monitoring lockouts."),
  "DriverTooDistracted": ("Driver Too Distracted", "Whether driver monitoring detected distraction."),
  "FirmwareQueryDone": ("Firmware Query Done", "Whether the firmware query finished."),
  "IsEngaged": ("Engaged", "Whether openpilot is currently engaged."),
  "IsOffroad": ("Offroad", "Whether the device is offroad."),
  "IsRhdDetected": ("Right-Hand Drive Detected", "Whether the vehicle is right-hand drive."),
  "LastAgnosPowerMonitorShutdown": ("Last Power Monitor Shutdown",
                                    "Last shutdown reported by the power monitor."),
  "LastAthenaPingTime": ("Last Athena Ping", "Last time the device contacted Athena."),
  "LastGPSPositionFused": ("Last Fused GPS Position", "Last GPS position after sensor fusion."),
  "LastManagerExitReason": ("Last Manager Exit Reason", "Reason the manager process last exited."),
  "LastOffroadStatusPacket": ("Last Offroad Status Packet", "Last offroad status packet received."),
  "LastPowerDropDetected": ("Last Power Drop", "Last detected power drop event."),
  "Notifications": ("Notifications", "Pending device notifications."),
  "Offroad_CarUnrecognized": ("Vehicle Not Recognized", "Whether the vehicle model is unrecognized."),
  "Offroad_ConnectivityNeeded": ("Connectivity Needed", "Whether an internet connection is required."),
  "Offroad_ConnectivityNeededPrompt": ("Connectivity Prompt", "Whether to show the connectivity prompt."),
  "Offroad_DriverMonitoringUncertain": ("Driver Monitoring Uncertain",
                                        "Whether driver monitoring is uncertain."),
  "Offroad_ExcessiveActuation": ("Excessive Actuation", "Whether excessive actuation was detected."),
  "Offroad_Recalibration": ("Recalibration Required", "Whether camera recalibration is required."),
  "Offroad_TemperatureTooHigh": ("Temperature Too High", "Whether the device is too hot."),
  "Offroad_TiciSupport": ("TICI Support", "Whether this device is a TICI model."),
  "Offroad_UnregisteredHardware": ("Unregistered Hardware", "Whether the hardware is unregistered."),
  "Offroad_UploadsIgnored": ("Uploads Ignored", "Whether uploads are currently ignored."),
  "OnroadCycleRequested": ("Onroad Cycle Requested", "Whether an onroad restart was requested."),
  "RouteCount": ("Route Count", "Number of recorded routes."),
  "TripStatsData": ("Trip Statistics", "Aggregated trip statistics."),
  "UptimeOffroad": ("Offroad Uptime", "Time spent offroad since the last boot."),
  "UptimeOnroad": ("Onroad Uptime", "Time spent onroad since the last boot."),
  # System, terms and onboarding.
  "CompletedTrainingVersion": ("Completed Training Version", "Version of the completed driver training."),
  "DongleId": ("Dongle ID", "Unique device dongle identifier."),
  "HasAcceptedTerms": ("Terms Accepted", "Whether the terms of service were accepted."),
  "HasAcceptedTermsSP": ("sunnypilot Terms Accepted", "Whether the sunnypilot terms were accepted."),
  "InstallDate": ("Install Date", "Date the software was installed."),
  "Offroad_Pairing": ("Pairing Required", "Whether device pairing is required."),
  "PairingEmail": ("Pairing Email", "Email used for device pairing."),
  "PairingProvider": ("Pairing Provider", "Provider used for device pairing."),
  "ParamsVersion": ("Parameters Version", "Version of the parameter storage format."),
  "TermsVersion": ("Terms Version", "Version of the accepted terms."),
  "TrainingVersion": ("Training Version", "Version of the driver training."),
  "Version": ("Software Version", "Currently installed software version."),
  # Updates.
  "LastUpdateException": ("Last Update Error", "Error from the last update attempt."),
  "LastUpdateRouteCount": ("Routes at Last Update", "Route count when the last update ran."),
  "LastUpdateTime": ("Last Update Time", "Time of the last update."),
  "LastUpdateUptimeOnroad": ("Onroad Uptime at Last Update", "Onroad uptime when the last update ran."),
  "Offroad_OSMUpdateRequired": ("Map Update Required", "Whether a map data update is required."),
  "Offroad_UpdateFailed": ("Update Failed", "Whether the last update failed."),
  "UpdateAvailable": ("Update Available", "Whether a software update is available."),
  "UpdateFailedCount": ("Update Failure Count", "Number of failed update attempts."),
  "UpdaterAvailableBranches": ("Available Branches", "Branches available for update."),
  "UpdaterCurrentDescription": ("Current Build Description", "Description of the installed build."),
  "UpdaterFetchAvailable": ("Fetch Updates", "Whether update fetching is available."),
  "UpdaterLastFetchTime": ("Last Update Check", "Last time updates were checked."),
  "UpdaterNewDescription": ("New Build Description", "Description of the available build."),
  "UpdaterState": ("Updater State", "Current state of the updater."),
  "UpdaterTargetBranch": ("Update Target Branch", "Branch selected for updates."),
  "UpdaterTargetRemote": ("Update Target Remote", "Remote selected for updates."),
  # Vision and speed limit detections.
  "NextMapSpeedLimit": ("Next Map Speed Limit", "Upcoming speed limit from the map."),
  "VASMAnnotationConfig": ("VASM Annotation Configuration", "Configuration for VASM annotations."),
  "VASMConfidenceThreshold": ("VASM Confidence Threshold",
                              "Minimum confidence for VASM speed limit signs."),
  "VASMLastUpdateMonoTime": ("VASM Last Update Time", "Timestamp of the last VASM update."),
  "VASMLeftActive": ("VASM Left Active", "Whether a left-side VASM sign is active."),
  "VASMLeftConfidence": ("VASM Left Confidence", "Confidence of the left-side VASM detection."),
  "VASMRightActive": ("VASM Right Active", "Whether a right-side VASM sign is active."),
  "VASMRightConfidence": ("VASM Right Confidence", "Confidence of the right-side VASM detection."),
  "VASMSmoothSeconds": ("VASM Smoothing Time", "Smoothing window for VASM speed limits."),
  "VASMTimestampEof": ("VASM End-of-Frame Timestamp", "End-of-frame timestamp for the last VASM update."),
  "VisionSpeedLimit": ("Vision Speed Limit", "Speed limit detected by the vision model."),
  "VisionSpeedLimitConfidence": ("Vision Speed Limit Confidence", "Confidence of the vision speed limit."),
  "VisionSpeedLimitEndOfLimit": ("Vision End-of-Limit Sign",
                                 "Whether an end-of-speed-limit sign was detected."),
  "VisionSpeedLimitSignKind": ("Vision Speed Limit Sign Type",
                               "Type of speed limit sign detected by vision."),
  "VisionSpeedLimitStatus": ("Vision Speed Limit Status", "Status of vision speed limit detection."),
  "VisionSpeedLimitStream": ("Vision Speed Limit Stream",
                             "Whether the vision speed limit stream is active."),
  "VisionSpeedLimitSupportCount": ("Vision Speed Limit Support Count",
                                   "Number of supporting detections."),
  "VisionSpeedLimitSupportSpeed": ("Vision Speed Limit Support Speed",
                                   "Speed supporting the detected limit."),
  "VisionTrafficLightConfidence": ("Traffic Light Confidence",
                                   "Confidence of the traffic light detection."),
  "VisionTrafficLightCount": ("Traffic Light Count", "Number of traffic lights detected."),
  "VisionTrafficLightSource": ("Traffic Light Source", "Source of the traffic light detection."),
  "VisionTrafficLightState": ("Traffic Light State", "Current detected traffic light state."),
  "VisionTrafficLightTimestamp": ("Traffic Light Timestamp",
                                  "Timestamp of the last traffic light detection."),
}


def _valid_keys() -> set[str]:
  text = PARAMS_KEYS.read_text(encoding="utf-8")
  return set(re.findall(r'^\s*\{"([A-Za-z0-9_]+)"', text, re.MULTILINE))


def _fragments(node, consts: dict) -> list[str] | None:
  """Return the list of translatable msgid fragments for an expression."""
  if node is None:
    return None
  if isinstance(node, ast.Constant) and isinstance(node.value, str):
    return [node.value]
  if isinstance(node, ast.JoinedStr):
    parts = []
    for value in node.values:
      if isinstance(value, ast.Constant):
        parts.append(str(value.value))
      else:
        return None
    return ["".join(parts)]
  if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
    left = _fragments(node.left, consts)
    right = _fragments(node.right, consts)
    if left is not None and right is not None:
      return left + right
    return None
  if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("tr", "tr_noop"):
    if node.args:
      return _fragments(node.args[0], consts)
    return None
  if isinstance(node, ast.Lambda):
    return _fragments(node.body, consts)
  if isinstance(node, ast.Name) and isinstance(consts.get(node.id), list):
    return consts[node.id]
  if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
    table = consts.get(node.value.id)
    if isinstance(table, dict):
      index = node.slice
      if isinstance(index, ast.Constant):
        return table.get(index.value)
  return None


def _resolve_consts(tree: ast.Module) -> dict:
  consts: dict = {}
  for node in tree.body:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
      _store_const(consts, node.targets[0].id, node.value)
    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
      _store_const(consts, node.target.id, node.value)
  return consts


def _store_const(consts: dict, name: str, value) -> None:
  if isinstance(value, ast.Dict):
    table = {}
    for key, item in zip(value.keys, value.values):
      if isinstance(key, ast.Constant) and isinstance(key.value, str):
        fragments = _fragments(item, consts)
        if fragments is not None:
          table[key.value] = fragments
    consts[name] = table
  else:
    fragments = _fragments(value, consts)
    if fragments is not None:
      consts[name] = fragments


def _call_name(node: ast.Call) -> str:
  if isinstance(node.func, ast.Attribute):
    return node.func.attr
  if isinstance(node.func, ast.Name):
    return node.func.id
  return ""


def _single(node, consts) -> str | None:
  fragments = _fragments(node, consts)
  if fragments is not None and len(fragments) == 1:
    return fragments[0]
  return None


def _param_from_state(kwargs: dict, consts) -> str | None:
  """Pull ``"Key"`` out of ``initial_state=self._params.get_bool("Key")``."""
  for name in ("initial_state", "state"):
    node = kwargs.get(name)
    for child in ast.walk(node) if node is not None else []:
      if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and child.func.attr in (
        "get", "get_bool", "get_int", "get_float", "get_type",
      ) and child.args:
        return _single(child.args[0], consts)
  return None


def _remember(meta: dict, key: str, title: str | None, description: list[str] | None, valid: set[str]) -> None:
  if key not in valid or not title:
    return
  entry = meta.setdefault(key, {})
  entry.setdefault("label", title)
  if description and any(fragment for fragment in description):
    entry.setdefault("description", description)


def extract() -> dict[str, dict]:
  valid = _valid_keys()
  meta: dict[str, dict] = {}
  files = []
  for root in UI_ROOTS:
    for dirpath, dirnames, filenames in os.walk(root):
      dirnames[:] = sorted(name for name in dirnames if name not in ("__pycache__", "tests"))
      for filename in sorted(filenames):
        if filename.endswith(".py"):
          files.append(Path(dirpath) / filename)
  # Prefer the main (non-mici) layout when the same Param appears in both.
  files.sort(key=lambda path: ("/mici/" in str(path), str(path)))

  for path in files:
    try:
      tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
      continue
    consts = _resolve_consts(tree)

    # Keyword/positional widget calls.
    for node in ast.walk(tree):
      if not isinstance(node, ast.Call):
        continue
      name = _call_name(node)
      kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
      key = None
      if "param" in kwargs:
        key = _single(kwargs["param"], consts)
      elif "param_name" in kwargs:
        key = _single(kwargs["param_name"], consts)
      elif name in ("BigParamControl", "BigCircleParamControl", "BigMultiParamToggle") and len(node.args) > 1:
        key = _single(node.args[1], consts)
      elif name == "option_item_sp" and len(node.args) > 1:
        key = _single(node.args[1], consts)
      else:
        key = _param_from_state(kwargs, consts)
      if not key:
        continue

      title = None
      description = None
      if name in ("toggle_item_sp", "option_item_sp", "multiple_button_item_sp", "toggle_item"):
        if node.args:
          title = _single(node.args[0], consts)
        if name in _DESC_SECOND and len(node.args) > 1:
          description = _fragments(node.args[1], consts)
        if "description" in kwargs:
          description = _fragments(kwargs["description"], consts)
        if "title" in kwargs:
          title = _single(kwargs["title"], consts)
      elif name in ("BigParamControl", "BigMultiParamToggle"):
        if node.args:
          title = _single(node.args[0], consts)
        if "description" in kwargs:
          description = _fragments(kwargs["description"], consts)
      elif name == "BigCircleParamControl":
        title = _single(kwargs.get("title"), consts)
        if "description" in kwargs:
          description = _fragments(kwargs["description"], consts)
      else:
        title = _single(kwargs.get("title"), consts)
        description = _fragments(kwargs.get("description"), consts)
      _remember(meta, key, title, description, valid)

    # Table driven layouts: {"Param": (title, description, ...)}.
    for node in ast.walk(tree):
      if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        continue
      if isinstance(node, ast.Assign):
        if len(node.targets) != 1:
          continue
        target = node.targets[0]
      else:
        target = node.target
      if isinstance(target, ast.Attribute):
        name = target.attr
      elif isinstance(target, ast.Name):
        name = target.id
      else:
        continue
      if not name.endswith(("_toggle_defs", "_defs", "_definitions")):
        continue
      value = node.value
      if not isinstance(value, ast.Dict):
        continue
      for dict_key, item in zip(value.keys, value.values):
        if not (isinstance(dict_key, ast.Constant) and isinstance(dict_key.value, str)):
          continue
        key = dict_key.value
        if key not in valid:
          continue
        label = None
        description = None
        if isinstance(item, (ast.Tuple, ast.List)) and item.elts:
          label = _single(item.elts[0], consts)
          if len(item.elts) > 1:
            description = _fragments(item.elts[1], consts)
        _remember(meta, key, label, description, valid)

  for key, value in _EXTRA_META.items():
    if isinstance(value, str):
      label, description = value, None
    else:
      label, description = value
      if isinstance(description, str):
        description = [description]
    _remember(meta, key, label, description, valid)

  return meta


def render(meta: dict[str, dict]) -> str:
  lines = [
    '"""Generated by gen_param_meta.py. Do not edit by hand.',
    "",
    "Maps a Param key to the translated msgid used by the on-device settings UI,",
    "so the web panel can show labels and descriptions instead of raw keys.",
    '"""',
    "",
    "",
    "def tr_noop(message: str) -> str:",
    "  return message",
    "",
    "",
    "PARAM_META = {",
  ]
  for key in sorted(meta):
    entry = meta[key]
    lines.append(f"  {key!r}: {{")
    lines.append(f"    'label': tr_noop({entry['label']!r}),")
    if "description" in entry:
      fragments = ", ".join(f"tr_noop({fragment!r})" for fragment in entry["description"])
      lines.append(f"    'description': [{fragments}],")
    lines.append("  },")
  lines.append("}")
  lines.append("")
  return "\n".join(lines)


def main() -> None:
  meta = extract()
  OUT.write_text(render(meta), encoding="utf-8")
  print(f"wrote {OUT} ({len(meta)} params)")


if __name__ == "__main__":
  main()
