"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

BYD HD-map navigation API for the WebUI / APK.

Two halves:
* ``status()``  - read-only projection of the bridge's ``bydNavInfo`` feed plus the
  last destination request outcome (``BydNavDestStatus``).
* ``set_destination()`` - writes the one-shot ``BydNavDestRequest`` param; the
  ``byd_map_bridge`` daemon turns it into an OEM MFR RoutingRequest and answers via
  ``BydNavDestStatus``. This module never touches the MFR bus itself, so the carrot_web
  process stays free of the OEM stack (import-order constraints, see bridge.py header).
"""
from __future__ import annotations

import json
import time
from typing import Any

from openpilot.common.params import Params

DEST_REQUEST_KEY = "BydNavDestRequest"
DEST_STATUS_KEY = "BydNavDestStatus"

# The bridge polls the request param at 0.5 s; the ack window is generous.
DEST_ACK_TIMEOUT_S = 5.0

# tbt navi_status enum (recon doc §3.2).
NAVI_STATUS_TEXT = {0: "无效", 1: "导航中", 2: "选路中", 3: "巡航", 4: "偏航"}


def _dest_json(params: Params, key: str) -> dict[str, Any] | None:
  raw = params.get(key)
  if not raw:
    return None
  try:
    value = json.loads(raw)
  except (ValueError, TypeError):
    return None
  return value if isinstance(value, dict) else None


def set_destination(lat: float, lon: float, params: Params | None = None,
                    timeout: float = DEST_ACK_TIMEOUT_S) -> dict[str, Any]:
  """Ask the OEM navigation to route to (lat, lon); returns the bridge's ack.

  Sequence numbers deduplicate: each call writes ``seq = previous + 1`` and waits for a
  ``BydNavDestStatus`` carrying that same seq, so a stale answer never satisfies a new
  request and a lost write surfaces as ``state == "timeout"``.
  """
  params = params or Params()
  try:
    lat = float(lat)
    lon = float(lon)
  except (TypeError, ValueError):
    return {"ok": False, "state": "error", "detail": "lat/lon must be numbers"}
  if (lat == 0.0 and lon == 0.0) or not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
    return {"ok": False, "state": "error", "detail": "coordinates out of range"}

  previous = _dest_json(params, DEST_REQUEST_KEY) or {}
  try:
    seq = int(previous.get("seq", 0)) + 1
  except (TypeError, ValueError):
    seq = 1
  request = {"lat": lat, "lon": lon, "seq": seq}
  params.put(DEST_REQUEST_KEY, json.dumps(request), block=True)

  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    ack = _dest_json(params, DEST_STATUS_KEY)
    if ack is not None and ack.get("seq") == seq:
      return {"ok": ack.get("state") == "sent", "state": str(ack.get("state", "")),
              "detail": str(ack.get("detail", "")), "seq": seq}
    time.sleep(0.1)
  return {"ok": False, "state": "timeout", "seq": seq,
          "detail": "byd_map_bridge 未在时限内响应 (未运行, 或 BydHdMapEnable=0)"}


def status(store: Any, params: Params | None = None) -> dict[str, Any]:
  """JSON-ready nav status: live TBT feed (when the bridge runs) + destination ack."""
  params = params or Params()
  try:
    raw_enable = params.get("BydHdMapEnable", return_default=True)
    enabled = int(raw_enable) != 0 if raw_enable is not None else True
  except (TypeError, ValueError):
    enabled = True
  vision_tl = {"state": 0, "conf": 0.0, "ageS": None, "fresh": False}
  try:
    v_st = params.get("VisionTrafficLightState")
    v_cf = params.get("VisionTrafficLightConfidence")
    v_ts = params.get("VisionTrafficLightTimestamp")
    if v_st is not None and v_ts is not None:
      st_i = int(float(v_st.decode() if isinstance(v_st, (bytes, bytearray)) else v_st))
      cf_f = float(v_cf.decode() if isinstance(v_cf, (bytes, bytearray)) else (v_cf or 0.0))
      ts_f = float(v_ts.decode() if isinstance(v_ts, (bytes, bytearray)) else v_ts)
      age_s = round(max(0.0, time.monotonic() - ts_f), 2)
      vision_tl = {
        "state": st_i,
        "conf": round(cf_f, 3),
        "ageS": age_s,
        "fresh": st_i in (1, 2) and age_s <= 3.0,
      }
  except Exception:
    pass
  out: dict[str, Any] = {
    "hdMapEnabled": enabled,
    "bridgeAlive": False,
    "nav": None,
    "visionTl": vision_tl,
    "destination": _dest_json(params, DEST_STATUS_KEY),
  }
  nav_msg = store.raw("bydNavInfo") if store is not None else None
  if nav_msg is None:
    return out
  n = nav_msg.bydNavInfo
  try:
    age = max(0.0, (time.monotonic_ns() - nav_msg.logMonoTime) / 1e9)
  except (TypeError, ValueError):
    age = None
  out["bridgeAlive"] = age is not None and age < 5.0
  # naviStatus 是 capnp enum(读出来是 _DynamicEnum, int() 会 TypeError), 取 raw 值;
  # 单测 fake 用普通 int, 走 getattr 兜底。真实消息只在 e2e(假桥接->store)里暴露过这点。
  navi_code = int(getattr(n.naviStatus, "raw", n.naviStatus))
  # Link the road name and route identity to the same bridge sample as the turn.
  extra = {}
  try:
    with open("/run/carrot-byd-nav-live/web_guidance.json", encoding="utf-8") as f:
      meta = json.load(f)
    if meta.get("logMonoTime") == nav_msg.logMonoTime:
      extra = meta.get("guidance") or {}
  except (OSError, ValueError, AttributeError):
    pass
  current = True
  if extra.get("routeTs") is not None:
    from .route_overlay import current_plan
    current = current_plan().get("ts") == extra["routeTs"]
  out["nav"] = {
    **extra,
    "age": round(age, 2) if age is not None else None,
    "valid": bool(current and n.valid and enabled and navi_code == 1 and age is not None and age < 2.0),
    "naviStatus": navi_code,
    "naviStatusText": NAVI_STATUS_TEXT.get(navi_code, str(navi_code)),
    "guideAction": int(n.guideAction),
    "distanceToNextGuidance": round(float(n.distanceToNextGuidance), 1),
    "distanceToRamp": round(float(n.distanceToRamp), 1),
    "distanceToDestination": round(float(n.distanceToDestination), 1),
    "roadClass": int(n.roadClass),
    "roadForm": int(n.roadForm),
    "mainSideRoad": int(n.mainSideRoad),
    "speedLimitKph": round(float(n.speedLimitKph), 1),
    "speedLimitValid": bool(n.speedLimitValid),
    "numberOfLanes": int(n.numberOfLanes),
    "laneActions": list(n.laneActions),
    "highlightLane": list(n.highlightLane),
    "trafficLightStatus": int(n.trafficLightStatus),
    "trafficLightDist": round(float(n.trafficLightDist), 1),
    "hasLocation": bool(n.hasLocation),
    "latitude": float(n.latitude),
    "longitude": float(n.longitude),
    # 多路线: 头机可给多条备选路线; 选路动作在头机完成(桥接只读转发, 见侦察文档 §3.3)
    "routeCount": int(n.routeCount),
    "routeSelected": int(n.routeSelected),
    "routeReq": int(n.routeReq),
    "routeSelOk": bool(n.routeSelOk),
  }
  return out
