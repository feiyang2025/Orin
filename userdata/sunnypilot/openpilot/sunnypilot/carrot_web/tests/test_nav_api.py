"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import time

import pytest

from openpilot.common.params import Params
from openpilot.sunnypilot.carrot_web import nav_api


class _FakeStore:
  def __init__(self, messages=None):
    self._messages = messages or {}

  def raw(self, name):
    return self._messages.get(name)


def _clear_dest_keys(params):
  for key in (nav_api.DEST_REQUEST_KEY, nav_api.DEST_STATUS_KEY):
    try:
      params.remove(key)
    except Exception:
      pass


class TestSetDestinationValidation:
  @pytest.mark.parametrize("lat,lon", [(0.0, 0.0), (95.0, 10.0), (10.0, 200.0), ("x", 1.0), (None, None)])
  def test_bad_coordinates_rejected_without_touching_params(self, lat, lon):
    params = Params()
    before = params.get(nav_api.DEST_REQUEST_KEY)
    result = nav_api.set_destination(lat, lon, params=params)
    assert result["ok"] is False
    assert result["state"] == "error"
    assert params.get(nav_api.DEST_REQUEST_KEY) == before


class TestSetDestinationFlow:
  def test_timeout_when_no_bridge(self):
    params = Params()
    _clear_dest_keys(params)
    try:
      result = nav_api.set_destination(22.5, 114.05, params=params, timeout=0.3)
      assert result["ok"] is False
      assert result["state"] == "timeout"
      # the request itself must still have been written for the bridge to pick up
      request = json.loads(params.get(nav_api.DEST_REQUEST_KEY))
      assert request["lat"] == 22.5 and request["lon"] == 114.05
    finally:
      _clear_dest_keys(params)

  def test_seq_increments_and_ack_matches(self):
    params = Params()
    _clear_dest_keys(params)
    try:
      def fake_bridge():
        # stands in for byd_map_bridge: answer every new request seq
        seen = set()
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
          raw = params.get(nav_api.DEST_REQUEST_KEY)
          if raw:
            seq = json.loads(raw).get("seq")
            if seq not in seen:
              seen.add(seq)
              params.put(nav_api.DEST_STATUS_KEY,
                         json.dumps({"seq": seq, "state": "sent", "detail": "ok",
                                     "lat": 22.5, "lon": 114.05}), block=True)
              if len(seen) >= 2:
                return
          time.sleep(0.05)

      import threading
      threading.Thread(target=fake_bridge, daemon=True).start()
      first = nav_api.set_destination(22.5, 114.05, params=params)
      assert first["ok"] is True and first["state"] == "sent"
      second = nav_api.set_destination(22.6, 114.1, params=params)
      assert second["ok"] is True
      assert second["seq"] == first["seq"] + 1
    finally:
      _clear_dest_keys(params)

  def test_stale_ack_does_not_satisfy_new_request(self):
    params = Params()
    _clear_dest_keys(params)
    try:
      params.put(nav_api.DEST_STATUS_KEY, json.dumps({"seq": 99, "state": "sent"}), block=True)
      result = nav_api.set_destination(22.5, 114.05, params=params, timeout=0.3)
      assert result["ok"] is False
      assert result["state"] == "timeout"
      assert result["seq"] != 99
    finally:
      _clear_dest_keys(params)


class TestStatus:
  def test_status_without_bridge(self):
    out = nav_api.status(_FakeStore(), params=Params())
    assert out["bridgeAlive"] is False
    assert out["nav"] is None
    assert "hdMapEnabled" in out

  def test_status_projects_nav_message(self):
    class _Nav:
      valid = True
      naviStatus = 1
      guideAction = 8
      distanceToNextGuidance = 123.4
      distanceToRamp = 0.0
      distanceToDestination = 5000.0
      roadClass = 0
      roadForm = 15
      mainSideRoad = 1
      speedLimitKph = 100.0
      speedLimitValid = True
      numberOfLanes = 3
      laneActions = [0, 0, 1]
      highlightLane = [False, True, False]
      trafficLightStatus = 0
      trafficLightDist = 0.0
      hasLocation = True
      latitude = 22.5
      longitude = 114.05
      routeCount = 3
      routeSelected = 101
      routeReq = 102
      routeSelOk = True

    class _Msg:
      bydNavInfo = _Nav()
      logMonoTime = time.monotonic_ns()

    out = nav_api.status(_FakeStore({"bydNavInfo": _Msg()}), params=Params())
    assert out["bridgeAlive"] is True
    nav = out["nav"]
    assert nav["naviStatusText"] == "导航中"
    assert nav["speedLimitKph"] == 100.0
    assert nav["highlightLane"] == [False, True, False]
    assert nav["routeCount"] == 3
    assert nav["routeSelected"] == 101
    assert nav["routeReq"] == 102
    assert nav["routeSelOk"] is True

  def test_status_handles_capnp_enum_navi_status(self):
    # 真 capnp 消息里 naviStatus 是 _DynamicEnum(int() 会 TypeError, .raw 才有值),
    # fake 成同形态; 之前只被 int fake 测试掩盖, e2e(假桥接真消息)暴露。
    class _EnumLike:
      raw = 1

    class _Nav2:
      __annotations__ = {}
      valid = True
      naviStatus = _EnumLike()
      guideAction = 8
      distanceToNextGuidance = 123.4
      distanceToRamp = 0.0
      distanceToDestination = 5000.0
      roadClass = 0
      roadForm = 15
      mainSideRoad = 1
      speedLimitKph = 100.0
      speedLimitValid = True
      numberOfLanes = 0
      laneActions = []
      highlightLane = []
      trafficLightStatus = 0
      trafficLightDist = 0.0
      hasLocation = False
      latitude = 0.0
      longitude = 0.0
      routeCount = 0
      routeSelected = 0
      routeReq = 0
      routeSelOk = False

    class _Msg:
      bydNavInfo = _Nav2()
      logMonoTime = time.monotonic_ns()

    out = nav_api.status(_FakeStore({"bydNavInfo": _Msg()}), params=Params())
    assert out["nav"]["naviStatus"] == 1
    assert out["nav"]["naviStatusText"] == "导航中"
