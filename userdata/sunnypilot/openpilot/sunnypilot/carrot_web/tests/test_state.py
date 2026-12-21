"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from itertools import pairwise
import tempfile
import time
from pathlib import Path

import openpilot.sunnypilot.carrot_web.state as carrot_state
from openpilot.sunnypilot.carrot_web.state import build_model, build_state, TripTracker


def test_build_state_flattens_topics():
  state = build_state({
    "carState": {"vEgo": 10.0, "aEgo": -0.5, "steeringAngleDeg": 2.5},
    "selfdriveState": {"enabled": True, "active": True, "state": "active", "alertText1": "Take control"},
    "radarState": {"leadOne": {"status": True, "dRel": 20.0, "vRel": -1.0, "vLead": 9.0}},
    "deviceState": {"started": True},
  })

  assert state["ok"] is True
  assert state["onroad"] is True
  assert state["enabled"] is True
  assert state["active"] is True
  assert state["state"] == "active"
  assert state["alert"] == "Take control"
  assert state["vEgoKph"] == 36.0
  assert state["lead"] == {"dRel": 20.0, "vRel": -1.0, "vLead": 9.0, "radar": False, "prob": 0.0}


def test_build_state_hides_inactive_lead():
  state = build_state({"radarState": {"leadOne": {"status": False, "dRel": 20.0}}})
  assert state["lead"] is None


def test_build_state_is_empty_without_messages():
  state = build_state({})
  assert state["ok"] is False
  assert state["vEgoKph"] == 0.0
  assert state["lead"] is None
  assert state["speedLimitKph"] is None
  assert state["vCruiseKph"] == 0.0


def test_build_state_reports_onroad_hud_values():
  state = build_state({
    "carState": {"vEgo": 20.0, "vCruise": 25.0, "steeringAngleDeg": 1.8},
    "deviceState": {"cpuTempC": [44.0, 47.5], "networkType": "cell4G"},
    "longitudinalPlanSP": {"speedLimit": {"resolver": {
      "speedLimitValid": True, "speedLimitFinal": 22.22,
    }}},
    "pandaState": {"voltage": 14100},
    "gpsLocation": {"satelliteCount": 8},
  })

  assert state["vCruiseKph"] == 90.0
  assert state["speedLimitKph"] == 80
  assert state["cpuTempC"] == 47.5
  assert state["networkType"] == "cell4G"
  assert state["voltageV"] == 14.1
  assert state["satCount"] == 8
  # The deprecated deviceState group carries no reading here, so the bar hides it.
  assert state["ambientTempC"] == -999.0


def test_build_state_hides_missing_device_readings():
  state = build_state({
    "deviceState": {"deprecated": {"ambientTempC": 0.0}},
  })
  assert state["satCount"] == -1
  assert state["voltageV"] == -1.0
  assert state["ambientTempC"] == -999.0

  state = build_state({"deviceState": {"deprecated": {"ambientTempC": 22.0}}})
  assert state["ambientTempC"] == 22.0


def test_build_state_ignores_stale_speed_limit():
  state = build_state({
    "longitudinalPlanSP": {"speedLimit": {"resolver": {
      "speedLimitValid": False, "speedLimitFinal": 22.22,
    }}},
  })
  assert state["speedLimitKph"] is None


def _line(lengths: list[float], y: float) -> dict[str, list[float]]:
  return {"x": lengths, "y": [y] * len(lengths), "z": [0.0] * len(lengths)}


def _model_messages() -> dict:
  """A flat straight road, the shape selfdrive/modeld publishes."""
  xs = [round(i * 1.5, 3) for i in range(33)]  # 0..48 m ahead
  return {
    "modelV2": {
      "frameId": 42,
      "position": _line(xs, 0.0),
      "laneLines": [_line(xs, -1.8), _line(xs, 1.8), _line(xs, -9.0), _line(xs, 9.0)],
      "laneLineProbs": [1.0, 0.5, 0.0, 0.0],
      "roadEdges": [_line(xs, -6.0), _line(xs, 6.0)],
      "roadEdgeStds": [0.1, 0.9],
      "acceleration": {"x": [0.5] * len(xs)},
    },
    "radarState": {"leadOne": {"present": True, "dRel": 24.0, "yRel": 0.5, "vRel": -2.0, "vLead": 18.0}},
    "deviceState": {"deviceType": "pc", "started": True},
    "narrowRoadCameraState": {"sensor": "unknown"},
    "extrinsicsCalibration": {"calStatus": 1, "rpyCalib": [0.0, 0.0, 0.0], "height": [1.22]},
    "carParams": {"openpilotLongitudinalControl": True},
    "selfdriveState": {"state": "active", "enabled": True, "active": True},
  }


def test_build_model_uses_the_onroad_camera_frame():
  model = build_model(_model_messages())
  frame = model["frame"]

  assert model["ok"] is True
  # The overlay has to assume whatever frame modeld warped against, which is the
  # device camera config, not the resolution of the stream we publish.
  from openpilot.common.transformations.camera import DEVICE_CAMERAS
  device = DEVICE_CAMERAS[("pc", "unknown")]
  camera = device.wide_road if model["cameraMode"] == "wide" else device.narrow_road
  assert (frame["w"], frame["h"]) == (camera.width, camera.height)
  assert (camera.width, camera.height) == (1920, 1080)  # BYD X2 VisionIPC
  assert frame["ground"]["height"] == 1.22
  assert len(model["path"]["distanceM"]) == len(model["path"]["left"])
  assert model["path"]["distanceM"][-1] == 38.0
  assert frame["zoom"] == 1.1
  # A straight-ahead calib puts the vanishing point on the principal point.
  assert model["path"]["left"]
  assert abs(model["frame"]["vp"][0] - frame["cx"]) < 1.0
  assert abs(model["frame"]["vp"][1] - frame["cy"]) < 1.0


def test_build_model_path_gets_shorter_ahead_of_a_lead():
  messages = _model_messages()
  far = build_model(messages)
  lead_x = [p for p in far["path"]["left"] if p is not None]

  # dRel 24 m: the band is cut at 2*24 - 10 = 38 m, so 26 samples plus the
  # interpolated end, one point per side.
  assert len(far["path"]["left"]) == 27
  assert len(far["path"]["right"]) == len(far["path"]["left"])

  messages["radarState"]["leadOne"] = {"present": False}
  no_lead = build_model(messages)
  assert len(no_lead["path"]["left"]) > len(far["path"]["left"])
  assert lead_x


def test_build_model_band_narrows_towards_the_horizon():
  model = build_model(_model_messages())
  band = [(left, right) for left, right in zip(model["path"]["left"], model["path"]["right"], strict=True)
          if left and right]
  widths = [right[0] - left[0] for left, right in band]
  heights = [point[1] for point, _ in band]

  assert len(band) > 5
  assert all(a > b for a, b in pairwise(widths))
  assert all(a > b for a, b in pairwise(heights))
  # Straight ahead: the band stays on the principal axis.
  assert all(abs((left[0] + right[0]) / 2.0 - model["frame"]["cx"]) < 1.0 for left, right in band)
  # Only the path band is pushed down onto the road plane.
  assert band[0][0][1] > model["frame"]["cy"]


def test_build_model_keeps_lane_geometry():
  model = build_model(_model_messages())

  assert len(model["laneLines"]) == 4
  assert len(model["roadEdges"]) == 2
  assert model["laneLines"][0]["prob"] == 1.0
  assert model["roadEdges"][1]["std"] == 0.9

  near = next((left, right) for left, right in zip(model["laneLines"][0]["left"],
                                                   model["laneLines"][0]["right"], strict=True) if left and right)
  assert near[1][0] > near[0][0]

  # Lane lines and road edges are projected without the path's height offset, so
  # a lane line at 1.8 m off the axis lands left of a road edge at 6 m.
  edge_near = next((left, right) for left, right in zip(model["roadEdges"][0]["left"],
                                                        model["roadEdges"][0]["right"], strict=True) if left and right)
  assert edge_near[0][0] < near[0][0]


def test_build_model_projects_leads_and_flags_control_state():
  model = build_model(_model_messages())

  assert len(model["leads"]) == 1
  assert model["leads"][0]["dRel"] == 24.0
  assert model["leads"][0]["vRel"] == -2.0
  assert model["leads"][0]["point"] is not None
  assert model["longControl"] is True
  assert model["lateralActive"] is True
  assert 0.4 <= model["path"]["halfWidth"] <= 0.9
  assert model["accelX"][:2] == [0.5, 0.5]


def test_build_model_without_model_still_describes_the_frame():
  model = build_model({"deviceState": {"deviceType": "pc"}, "narrowRoadCameraState": {"sensor": "unknown"}})

  assert model["ok"] is False
  assert model["path"]["left"] == []
  assert model["frame"]["w"] > 0 and model["frame"]["cx"] > 0


def test_build_state_carries_the_hud_payload():
  state = build_state({
    "carState": {"vEgo": 20.0, "vEgoCluster": 72.0, "vCruise": 25.0, "vCruiseCluster": 90.0,
                 "leftBlindspot": True, "aEgo": -1.2},
    "selfdriveState": {"state": "active", "enabled": True, "active": True, "alertText1": "Brake"},
    "deviceState": {"started": True},
    "longitudinalPlanSP": {
      "speedLimit": {"resolver": {"speedLimitValid": True, "speedLimit": 22.22, "source": "map"}},
      "smartCruiseControl": {"vision": {"state": "engaged"}},
    },
    "liveMapDataSP": {"roadName": "Mission St", "speedLimitAhead": 20.0, "speedLimitAheadValid": True,
                      "speedLimitAheadDistance": 120.0},
    "carOutput": {"actuatorsOutput": {"torque": 0.4}},
  }, {"isMetric": True, "torqueBar": True, "chevronInfo": 4})
  hud = state["hud"]

  assert hud["status"] == "engaged"
  assert hud["speed"] == 72.0
  assert hud["setSpeed"] == 90.0
  assert hud["speedLimit"]["limit"] == 80.0
  assert hud["speedLimit"]["source"] == "map"
  assert hud["speedLimit"]["ahead"] == 72.0
  assert hud["scc"]["vision"] == "engaged"
  assert hud["roadName"] == "Mission St"
  assert hud["turnSignals"]["leftBlindspot"] is True
  assert hud["torque"] == -0.4
  assert hud["toggles"]["torqueBar"] is True
  assert hud["toggles"]["chevronInfo"] == 4


def test_build_state_cockpit_rows_have_a_source():
  """Everything the cockpit cards print must come from a message, including the
  values that make a row disappear when the device never published it."""
  state = build_state({
    "carState": {"vEgo": 24.0, "yawRate": 0.05, "aEgo": -0.5},
    "selfdriveState": {"state": "active", "enabled": True, "active": True},
    "selfdriveStateSP": {"mads": {"state": "enabled", "enabled": True, "available": True}},
    "deviceState": {"started": True, "cpuTempC": [45.0, 47.0], "cpuUsagePercent": [10, 20],
                    "memoryUsagePercent": 41, "networkType": "cell4G"},
    "gpsLocationSP": {"hasFix": True, "bearingDeg": 315.4},
    "modelDataV2SP": {"laneTurnDirection": "turnLeft", "modelCurvature": 0.002},
    "liveMapDataSP": {"speedLimitValid": True, "speedLimit": 22.2},
    "radarState": {"leadOne": {"present": True, "dRel": 38.0, "vRel": -1.0, "vLead": 22.0,
                               "radar": True, "modelProb": 0.9},
                   "radarErrors": {"canError": False}},
  }, {"isMetric": True})
  hud = state["hud"]

  assert hud["yawRate"] == 0.05
  assert hud["latAccel"] == round(24.0 * 0.05, 3)
  assert hud["compassDeg"] == 315.4
  assert hud["gpsOk"] is True
  assert hud["mapSpeedLimitKph"] == round(22.2 * 3.6, 2)
  assert hud["turnDirection"] == "turnLeft"
  assert hud["mads"] == {"available": True, "enabled": True, "state": "enabled"}
  assert hud["radarOk"] is True
  assert state["lead"]["radar"] is True
  assert state["networkType"] == "cell4G"
  assert state["cpuTempC"] == 47.0
  assert state["cpuUsagePct"] == 15.0
  assert state["version"]


def test_build_state_without_a_fix_has_no_compass():
  hud = build_state({"gpsLocationSP": {"hasFix": False, "gpsOK": False, "bearingDeg": 90.0}})["hud"]
  assert hud["compassDeg"] == -1.0
  assert hud["gpsOk"] is False


def test_build_state_reports_steering_torque_in_nm():
  """The EPS torque arrives in N·dm; the card prints Nm, so it is divided by ten."""
  state = build_state({"carState": {"steeringTorqueEps": -7.3}})
  assert state["steeringTorqueNm"] == 0.7

  # The topic is gone: the row has to hide instead of drawing a made-up zero.
  assert build_state({})["steeringTorqueNm"] == -999.0
  assert build_state({"carState": {}})["steeringTorqueNm"] == -999.0


def test_gpu_clock_reads_the_nvidia_devfreq_node():
  """Orin publishes its GPU clock through devfreq in Hz; desktops have no node."""
  pattern = carrot_state._GPU_DEVFREQ_GLOB
  cache = carrot_state._gpu_clock_cache
  try:
    with tempfile.TemporaryDirectory() as tmp:
      freq = Path(tmp) / "cur_freq"
      freq.write_text("1300000000\n", encoding="ascii")
      carrot_state._GPU_DEVFREQ_GLOB = str(freq)
      carrot_state._gpu_clock_cache = (0.0, -1.0)
      assert carrot_state._gpu_clock_mhz() == 1300

    carrot_state._GPU_DEVFREQ_GLOB = str(Path(tmp) / "missing" / "cur_freq")
    carrot_state._gpu_clock_cache = (0.0, -1.0)
    assert carrot_state._gpu_clock_mhz() == -1
  finally:
    carrot_state._GPU_DEVFREQ_GLOB = pattern
    carrot_state._gpu_clock_cache = cache


def test_trip_tracker_counts_the_current_drive():
  tracker = TripTracker()
  first = tracker.update(True, 20.0)
  assert first["distanceM"] == 0.0  # the first sample only starts the clock
  assert first["avgKph"] == -1.0    # too little of a drive to average yet

  tracker._at = time.monotonic() - 10.0
  second = tracker.update(True, 20.0)
  # A ten second gap between polls is a gap, not a long straight: the step is
  # clamped, so the card never jumps forward when the page was in a background tab.
  assert second["durationS"] == round(TripTracker.MAX_STEP_S, 1)
  assert second["distanceM"] == round(20.0 * TripTracker.MAX_STEP_S, 1)
  assert second["avgKph"] == -1.0  # too little of a drive to average yet

  tracker._at = time.monotonic() - TripTracker.MAX_STEP_S
  third = tracker.update(True, 20.0)
  assert third["avgKph"] == -1.0
  tracker._at = time.monotonic() - TripTracker.MAX_STEP_S
  fourth = tracker.update(True, 20.0)
  assert fourth["durationS"] == round(3 * TripTracker.MAX_STEP_S, 1)
  assert fourth["distanceM"] == round(3 * TripTracker.MAX_STEP_S * 20.0, 1)
  assert fourth["avgKph"] == round(20.0 * 3.6, 1)

  # Leaving onroad is the end of the drive: the next card starts from nothing.
  assert tracker.update(False, 0.0) == {"distanceM": -1.0, "durationS": -1.0, "avgKph": -1.0}


def test_build_model_reports_the_curve_and_lead_source():
  model = build_model({
    "modelV2": {"position": {"x": [0.0, 10.0, 20.0, 30.0], "y": [0.0] * 4, "z": [0.0] * 4}},
    "modelDataV2SP": {"modelCurvature": 1 / 850.0, "laneTurnDirection": "turnRight"},
    "radarState": {"leadOne": {"present": True, "dRel": 30.0, "yRel": 0.0, "radar": True}},
  }, {"isMetric": True})

  assert model["curvature"] == round(1 / 850.0, 6)
  assert model["turnDirection"] == "turnRight"
  assert model["leads"][0]["radar"] is True
