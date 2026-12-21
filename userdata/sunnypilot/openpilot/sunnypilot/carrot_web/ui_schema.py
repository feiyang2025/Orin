"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""

"""Control metadata mirrored from the on-device settings UI.

The web panel used to render every Param as a free-form text field.  The
on-device UI already knows better: booleans are switches, small integer ranges
are ``- value +`` steppers with a unit-aware label, fixed enumerations are
segmented buttons, and some rows are actions rather than values.

This module is the single place that describes that mapping for the settings
the web panel exposes.  It is intentionally data-only: ``params_api`` evaluates
the visibility/enable rules against the current Params and ships the result to
the browser.  Keys that are not listed keep the generic text/number control.

Values in ``min``/``max``/``step`` are the numbers the on-device
``OptionControlSP`` works with.  ``scale=100`` means the stored Param is a
float while the UI steps in hundredths (mirroring ``use_float_scaling``).
``map`` maps the UI index to the stored value (mirroring ``value_map``).
"""

from typing import Any

from openpilot.sunnypilot.carrot_web.param_meta import tr_noop

# ---------------------------------------------------------------------------
# Param-driven conditions
#
# Each rule is (key, op[, operand]) and every rule has to hold.  ``key`` is a
# Param name; values are read with return_default=True.  A few computed keys are
# provided by params_api: IsOffroad, IsEngaged, HasLongitudinalControl,
# TinygradRunner, ActiveBundle, TorqueSlidersEnabled, StopAndGoAvailable,
# ICBMAvailable, ICBMEnabled, LongitudinalOrICBM, CustomAccAvailable,
# SLAvailable, HasBSM, AlphaLongAvailable, ToyotaTSS2Available,
# SubaruStopAndGoAvailable, TeslaHasVehicleBus, PcmCruise, Brand (lowercase
# car brand, "" until CarParamsPersistent exists).
# ---------------------------------------------------------------------------
Rule = tuple

SETTINGS: dict[str, dict[str, Any]] = {
  # -- Display -------------------------------------------------------------
  "OnroadScreenOffBrightness": {
    "widget": "option", "min": 0, "max": 22, "step": 1, "format": "brightness",
  },
  "OnroadScreenOffTimer": {
    "widget": "option", "min": 0, "max": 15, "step": 1, "format": "seconds",
    "map": {0: 3, 1: 5, 2: 7, 3: 10, 4: 15, 5: 30,
            6: 60, 7: 120, 8: 180, 9: 240, 10: 300, 11: 360,
            12: 420, 13: 480, 14: 540, 15: 600},
    "enable_if": [("OnroadScreenOffBrightness", "not_in", (0, 1))],
  },
  "InteractivityTimeout": {
    "widget": "option", "min": 0, "max": 120, "step": 10, "format": "seconds_default",
  },
  "ScreenSaverTimeout": {
    "widget": "option", "min": 60, "max": 600, "step": 60, "format": "minutes_short",
    "show_if": [("ScreenSaverEnabled", "truthy")],
  },

  # -- Device --------------------------------------------------------------
  "MaxTimeOffroad": {
    "widget": "option", "min": 0, "max": 11, "step": 1, "format": "offroad_time",
    "map": {0: 0, 1: 5, 2: 10, 3: 15, 4: 30, 5: 60, 6: 120,
            7: 180, 8: 300, 9: 600, 10: 1440, 11: 1800},
  },
  "DeviceBootMode": {
    "widget": "choice", "options": ["Default", "Offroad"],
  },

  # -- IMU 安装标定 (BYD 内置 IMU 桥, 见 system/sensord/byd_sensor_bridge.py) -----
  # 与设备端"车辆"设置页同一套语义; 存储值就是按钮下标(0/1/2), 无需 map。
  "InstallationCalibMode": {
    "widget": "choice", "options": ["自动标定", "手动标定", "禁用标定"],
  },
  # Read-only live status row: the bridge's calibration state machine decides what it says,
  # the option label at the stored index is what the user sees (``readonly`` also suppresses
  # the per-row reset button).
  "ImuCalibState": {
    "widget": "choice", "readonly": True,
    "options": ["已就绪",
                "正在标定 (本车首次，需要直线行驶并轻加速)",
                "正在重新标定 (需要直线行驶并轻加速)",
                "标定已禁用 (发布原始数据)",
                "等待确认：已捕获平地重力候选，请确认路面水平"],
  },

  # -- BYD HD 地图 (Momenta MFR 总线, 见 mapd/byd/bridge.py) ---------------------
  # 存储值就是按钮下标(0/1/2), 与设备端"车辆"设置页一致。
  "MapDisplayMode": {
    "widget": "choice", "options": ["不显示", "分屏显示", "独立显示"],
  },
  # INT 开关(0/1); 前端 switch 走 _coerce 回写 int, 与 raylib 端互兼容。
  "BydHdMapEnable": {
    "widget": "switch",
  },
  # 目的地请求是一次性触发键: 保留 JSON 编辑行便于手工/调试发送({"lat","lon","seq"}),
  # 正常入口是 /api/destination (APK/WebUI)。
  "BydNavDestRequest": {
    "widget": "json",
  },
  # byd_map_bridge 的目的地请求处理结果, 只读展示。
  "BydNavDestStatus": {
    "widget": "info", "readonly": True,
  },
  # NOA 车道引导(nav_lane_guidance, modeld 内): 三个 INT 开关 + 两个窗口参数。
  "BydNoaLaneGuidance": {
    "widget": "switch",
  },
  "BydNoaLanePrep": {
    "widget": "switch",
  },
  "BydNoaLaneProofPrompt": {
    "widget": "switch",
  },
  "BydNoaBasePrepDist": {
    "widget": "option", "min": 0, "max": 2000, "step": 50, "scale": 100,
  },
  "BydNoaLaneScalePerLane": {
    "widget": "option", "min": 10, "max": 200, "step": 10, "scale": 100,
  },

  # -- Models --------------------------------------------------------------
  "LaneTurnValue": {
    "widget": "option", "min": 500, "max": 2000, "step": 100, "step_metric": 62,
    "scale": 100, "format": "lane_turn",
    "show_if": [("LaneTurnDesire", "truthy"), ("ShowAdvancedControls", "truthy")],
  },
  "LagdToggleDelay": {
    "widget": "option", "min": 5, "max": 50, "step": 1, "scale": 100, "format": "seconds_2",
    "show_if": [("LagdToggle", "falsy"), ("ShowAdvancedControls", "truthy")],
  },
  "CameraOffset": {
    "widget": "option", "min": -35, "max": 35, "step": 1, "scale": 100, "format": "camera_offset",
    "show_if": [("ActiveBundle", "truthy")],
  },
  # The on-device row is a toggle; the Param itself stores 1 (tinygrad) / 2 (stock).
  "ModelRunnerOverride": {
    "widget": "switch", "switch_on": 1, "switch_off": 2,
  },

  # -- Steering ------------------------------------------------------------
  "Mads": {
    "enable_if": [("IsOffroad", "truthy")],
  },
  # Sub-page rows: only reachable while MADS is on, and only editable offroad.
  "MadsMainCruiseAllowed": {
    "show_if": [("Mads", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  "MadsUnifiedEngagementMode": {
    "show_if": [("Mads", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  "MadsAutoEngageLateral": {
    "show_if": [("Mads", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  # Stored as INT but presented as a switch on-device.
  "BlinkerPauseLateralControl": {
    "widget": "switch",
  },
  "BlinkerMinLateralControlSpeed": {
    "widget": "option", "min": 0, "max": 255, "step": 5, "format": "speed_unit",
    "show_if": [("BlinkerPauseLateralControl", "truthy")],
  },
  "BlinkerLateralReengageDelay": {
    "widget": "option", "min": 0, "max": 10, "step": 1, "format": "seconds_short",
    "show_if": [("BlinkerPauseLateralControl", "truthy")],
  },
  "EnforceTorqueControl": {
    "enable_if": [("IsOffroad", "truthy"), ("NeuralNetworkLateralControl", "falsy")],
  },
  "NeuralNetworkLateralControl": {
    "enable_if": [("IsOffroad", "truthy"), ("EnforceTorqueControl", "falsy"),
                  ("LateralJerkTorqueController", "falsy")],
  },
  "MadsSteeringMode": {
    "widget": "choice", "options": ["Remain Active", "Pause", "Disengage"],
    "show_if": [("Mads", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  "AutoLaneChangeTimer": {
    "widget": "option", "min": -1, "max": 5, "step": 1, "format": "auto_lane_change",
  },
  # Upstream's stock initial cruise speed stepper, restyled in sunnypilot.
  # The Param is km/h; the on-device options are display units step 5.
  "InitialCruiseSpeedKph": {
    "widget": "option", "min": 40, "max": 145, "step": 8, "step_metric": 5, "format": "speed_kph",
    "show_if": [("HasLongitudinalControl", "truthy"), ("PcmCruise", "falsy")],
  },
  "AutoLaneChangeBsmDelay": {
    "enable_if": [("HasBSM", "truthy"), ("AutoLaneChangeTimer", "gt", 0)],
  },
  "LateralJerkTorqueController": {
    "show_if": [("EnforceTorqueControl", "truthy")],
    "enable_if": [("IsOffroad", "truthy"), ("NeuralNetworkLateralControl", "falsy")],
  },
  "LiveTorqueParamsToggle": {
    "show_if": [("EnforceTorqueControl", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  "LiveTorqueParamsRelaxedToggle": {
    "show_if": [("EnforceTorqueControl", "truthy")],
    "enable_if": [("IsOffroad", "truthy"), ("LiveTorqueParamsToggle", "truthy")],
  },
  "CustomTorqueParams": {
    "show_if": [("EnforceTorqueControl", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  "TorqueParamsOverrideEnabled": {
    "show_if": [("CustomTorqueParams", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  "TorqueParamsOverrideLatAccelFactor": {
    "widget": "option", "min": 1, "max": 500, "step": 1, "scale": 100, "format": "torque_accel",
    "show_if": [("CustomTorqueParams", "truthy")],
    "enable_if": [("TorqueSlidersEnabled", "truthy")],
  },
  "TorqueParamsOverrideFriction": {
    "widget": "option", "min": 1, "max": 100, "step": 1, "scale": 100, "format": "torque_friction",
    "show_if": [("CustomTorqueParams", "truthy")],
    "enable_if": [("TorqueSlidersEnabled", "truthy")],
  },

  # -- Cruise / speed limit ------------------------------------------------
  # ICBM only exists on platforms that advertise it and are not already on
  # sunnypilot longitudinal; the on-device row is offroad-only.
  "IntelligentCruiseButtonManagement": {
    "enable_if": [("ICBMAvailable", "truthy"), ("HasLongitudinalControl", "falsy"),
                  ("IsOffroad", "truthy")],
  },
  # Smart Cruise Control needs either sunnypilot longitudinal or ICBM.
  "SmartCruiseControlVision": {
    "enable_if": [("LongitudinalOrICBM", "truthy")],
  },
  "SmartCruiseControlMap": {
    "enable_if": [("LongitudinalOrICBM", "truthy")],
  },
  "CustomAccIncrementsEnabled": {
    "enable_if": [("CustomAccAvailable", "truthy"), ("IsOffroad", "truthy")],
  },
  "CustomAccShortPressIncrement": {
    "widget": "option", "min": 1, "max": 10, "step": 1,
    "show_if": [("CustomAccIncrementsEnabled", "truthy")],
    "enable_if": [("CustomAccAvailable", "truthy"), ("IsOffroad", "truthy")],
  },
  "CustomAccLongPressIncrement": {
    "widget": "option", "min": 1, "max": 3, "step": 1, "map": {1: 1, 2: 5, 3: 10},
    "show_if": [("CustomAccIncrementsEnabled", "truthy")],
    "enable_if": [("CustomAccAvailable", "truthy"), ("IsOffroad", "truthy")],
  },
  "SpeedLimitMode": {
    "widget": "choice", "options": ["Off", "Info", "Warning", "Assist"],
    # Assist is only selectable when longitudinal/ICBM is available, exactly
    # like the on-device segmented control that disables that one button.
    "option_enable_if": [(3, [("SLAvailable", "truthy")])],
  },
  "SpeedLimitOffsetType": {
    "widget": "choice", "options": ["None", "Fixed", "%", "China"],
  },
  "SpeedLimitPolicy": {
    "widget": "choice", "options": ["Car Only", "Map Only", "Car First", "Map First", "Combined", "Vision First", "Vision Only"],
  },
  "SpeedLimitValueOffset": {
    "widget": "option", "min": -30, "max": 30, "step": 1, "format": "speed_offset",
    # Only Fixed and Percent offsets use a numeric value.
    "show_if": [("SpeedLimitOffsetType", "in", (1, 2))],
  },
  "TrafficLightDetectMode": {
    "widget": "choice", "options": ["Off", "Warning", "Brake"],
  },
  "TrafficLightSkip": {
    "widget": "option", "min": 1, "max": 60, "step": 1,
  },

  # -- Toggles page --------------------------------------------------------
  "LongitudinalPersonality": {
    "widget": "choice", "options": ["Aggressive", "Standard", "Relaxed"],
    "enable_if": [("HasLongitudinalControl", "truthy")],
  },
  # These three restart sunnypilot when the car is powered on, so the on-device
  # toggles refuse to change while engaged.
  "OpenpilotEnabledToggle": {"enable_if": [("IsEngaged", "falsy")]},
  "RecordFront": {"enable_if": [("IsEngaged", "falsy")]},
  "RecordAudio": {"enable_if": [("IsEngaged", "falsy")]},

  # -- Visuals -------------------------------------------------------------
  "ChevronInfo": {
    "widget": "choice", "options": ["Off", "Distance", "Speed", "Time", "All"],
    "enable_if": [("HasLongitudinalControl", "truthy")],
  },
  "DevUIInfo": {
    "widget": "choice", "options": ["Off", "Bottom", "Right", "Right & Bottom"],
  },

  # -- Developer -----------------------------------------------------------
  "EnableGithubRunner": {
    "show_if": [("ShowAdvancedControls", "truthy")],
  },
  "EnableCopyparty": {
    "show_if": [("ShowAdvancedControls", "truthy")],
  },
  "PandaFlashEnabled": {
    "show_if": [("ShowAdvancedControls", "truthy")],
  },
  "QuickBootToggle": {
    "show_if": [("ShowAdvancedControls", "truthy")],
    "enable_if": [("DisableUpdates", "truthy")],
  },
  # Base developer page: every toggle is offroad-only unless noted.
  "AdbEnabled": {"enable_if": [("IsOffroad", "truthy")]},
  "SshEnabled": {"enable_if": [("IsOffroad", "truthy")]},
  "JoystickDebugMode": {"enable_if": [("IsOffroad", "truthy")]},
  "LateralManeuverMode": {"enable_if": [("IsOffroad", "truthy")]},
  "LongitudinalManeuverMode": {
    "enable_if": [("IsOffroad", "truthy"), ("HasLongitudinalControl", "truthy")],
  },
  "AlphaLongitudinalEnabled": {
    "show_if": [("AlphaLongAvailable", "truthy")],
    "enable_if": [("IsEngaged", "falsy")],
  },
  # Software / Sunnylink
  "DisableUpdates": {
    "show_if": [("ShowAdvancedControls", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  "SunnylinkEnabled": {"enable_if": [("IsOffroad", "truthy")]},
  "EnableSunnylinkUploader": {"enable_if": [("SunnylinkEnabled", "truthy")]},

  # -- Vehicle brand -------------------------------------------------------
  "TeslaMadsScreenButton": {
    "widget": "choice", "options": ["Off", "3-Finger", "4-Finger", "5-Finger"],
    "show_if": [("TeslaHasVehicleBus", "truthy")],
    "enable_if": [("IsOffroad", "truthy")],
  },
  "HyundaiLongitudinalTuning": {
    "widget": "choice", "options": ["Off", "Dynamic", "Predictive"],
    "show_if": [("AlphaLongAvailable", "truthy")],
    "enable_if": [("HasLongitudinalControl", "truthy"), ("IsOffroad", "truthy")],
  },
  "TeslaCoopSteering": {
    "enable_if": [("IsOffroad", "truthy")],
  },
  # Brand pages only exist for the detected brand on the device, so the
  # brand-specific rows stay hidden until the matching car has been seen.
  "ToyotaStopAndGoHack": {
    "show_if": [("Brand", "eq", "toyota")],
    "enable_if": [("StopAndGoAvailable", "truthy")],
  },
  "ToyotaTSS2Smooth": {
    "show_if": [("Brand", "eq", "toyota")],
    "enable_if": [("ToyotaTSS2Available", "truthy")],
  },
  "ToyotaEnforceStockLongitudinal": {
    "show_if": [("Brand", "eq", "toyota")],
    "enable_if": [("IsEngaged", "falsy")],
  },
  "ToyotaEnhancedBsm": {
    "show_if": [("Brand", "eq", "toyota")],
  },
  "ToyotaAutoHold": {
    "show_if": [("Brand", "eq", "toyota")],
  },
  "ToyotaTSS2Long": {
    "show_if": [("Brand", "eq", "toyota")],
  },
  "ToyotaDriveMode": {
    "show_if": [("Brand", "eq", "toyota")],
  },
  "SubaruStopAndGo": {
    "enable_if": [("SubaruStopAndGoAvailable", "truthy"), ("IsOffroad", "truthy")],
  },
  "SubaruStopAndGoManualParkingBrake": {
    "enable_if": [("SubaruStopAndGoAvailable", "truthy"), ("IsOffroad", "truthy")],
  },
}

# Actions are rows with a button instead of a value.  ``button`` may be
# overridden by the runtime state (for example START/STOP/ RUNNING…).
ACTIONS: dict[str, dict[str, Any]] = {
  "calib_fcam_run": {
    "group": "hardware",
    "title": tr_noop("FCAM Calibration"),
    "button": tr_noop("RUN"),
    "description": [
      tr_noop("Analyze radar-vision lead distance, lane width, and IMU-model curvature "),
      tr_noop("to verify the telephoto (narrow road) camera intrinsic calibration. "),
      tr_noop("Requires recent drive logs."),
    ],
  },
  "calib_fcam_live": {
    "group": "hardware",
    "title": tr_noop("FCAM Live Calibration"),
    "button": tr_noop("START"),
    "description": [
      tr_noop("Toggle ON before driving: collects radar-vision lead distance, lane "),
      tr_noop("width, and IMU-model curvature data during the drive. "),
      tr_noop("Auto-computes FCAM calibration on shutdown and saves the result."),
    ],
  },
  "calib_wide": {
    "group": "hardware",
    "title": tr_noop("Wide Calibration"),
    "button": tr_noop("START"),
    "description": [
      tr_noop("Collects narrow/wide camera stereo matches during driving and "),
      tr_noop("estimates the wide-angle (ECAM) focal length. "),
      tr_noop("STOP: computes ECAM intrinsics; no prompt appears if data is insufficient."),
    ],
  },
  "calib_view": {
    "group": "hardware",
    "title": tr_noop("Camera Calibration"),
    "button": tr_noop("VIEW"),
    "description": [
      tr_noop("View current FCAM and ECAM intrinsic focal lengths, "),
      tr_noop("and extrinsic calibration (roll/pitch/yaw)."),
    ],
  },
  "reset_calibration": {
    "group": "hardware",
    "title": tr_noop("Reset Calibration"),
    "button": tr_noop("RESET"),
    "description": [
      tr_noop("sunnypilot requires the device to be mounted within 4° left or right and within 5° up or 9° down."),
    ],
    "confirm": tr_noop("Are you sure you want to reset calibration?"),
  },
  "imu_confirm_up": {
    "group": "hardware",
    "title": tr_noop("确认水平路面 (IMU)"),
    "button": tr_noop("确认"),
    "description": [
      tr_noop("重力基准只在车辆静止于水平路面时可信: 加速度计在 2% 坡上停车读数和在平路上完全一样。"),
      tr_noop("已捕获平地重力候选时才会显示本按钮; 确认后基准永久保存, 之后所有标定都以它为准。"),
    ],
  },
  "imu_recalibration": {
    "group": "hardware",
    "title": tr_noop("IMU 重新标定"),
    "button": tr_noop("重置"),
    "description": [
      tr_noop("清除已保存的 IMU 安装矩阵与重力基准并重新标定, 在重新安装陀螺仪传感器后使用。"),
      tr_noop("清除后需要在静止 + 直线加速条件下行驶才能重新生成安装矩阵, 且需再次确认水平路面。"),
    ],
    "confirm": tr_noop("确认要清除已保存的 IMU 安装矩阵并重新标定吗？"),
  },
  "reboot": {
    "group": "device",
    "title": tr_noop("Reboot"),
    "button": tr_noop("REBOOT"),
    "description": [tr_noop("Restart the device.")],
    "confirm": tr_noop("Are you sure you want to reboot?"),
  },
  "power_off": {
    "group": "device",
    "title": tr_noop("Power Off"),
    "button": tr_noop("POWER OFF"),
    "description": [tr_noop("Shut the device down.")],
    "confirm": tr_noop("Are you sure you want to power off?"),
  },
  "reset_settings": {
    "group": "device",
    "title": tr_noop("Reset Settings"),
    "button": tr_noop("RESET"),
    "description": [
      tr_noop("Reset all sunnypilot settings to default. Once the settings are reset, there is no going back."),
    ],
    "confirm": tr_noop("Are you sure you want to reset all sunnypilot settings to default? Once the settings are reset, there is no going back."),
  },
  "view_error_log": {
    "group": "developer",
    "title": tr_noop("Error Log"),
    "button": tr_noop("VIEW"),
    "description": [tr_noop("View the error log for sunnypilot crashes.")],
  },
}
