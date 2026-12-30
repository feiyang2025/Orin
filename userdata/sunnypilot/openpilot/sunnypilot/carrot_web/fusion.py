"""Shared navigation overlay. All road points use native camera pixels."""
import math
import time


import numpy as np


class Guidance:
  def __init__(self):
    self.updated = -math.inf
    self.nav = {}

  def route(self, gps, model, frame_id, mode):
    from .route_overlay import match
    try:
      return match(self.nav, gps, model, frame_id, mode, self.nav["age"] + time.monotonic() - self.updated)
    except (TypeError, KeyError, ValueError, IndexError, ArithmeticError, AttributeError):
      return []

  def read(self, store, gps, model, frame_id, mode):
    now = time.monotonic()
    if now - self.updated >= .5:
      self.updated = now
      self.nav = {}
      from openpilot.sunnypilot.carrot_web import nav_api
      status = nav_api.status(store)
      if status.get("bridgeAlive") and status.get("hdMapEnabled", True):
        self.nav = status.get("nav") or {}
    nav = self.nav
    if not (gps.get("hasFix") and nav.get("valid") and nav.get("naviStatus") == 1):
      return None
    age = nav["age"]
    d = nav["distanceToNextGuidance"]
    action = "exit" if nav.get("exitRing") else nav["guideAction"]
    if not (0 <= age < 2 - (time.monotonic() - self.updated) and 0 <= d <= 300):
      return None
    if action != "exit" and (action not in range(1, 21) or action == 8):
      return None
    point = None
    if (model.get("ok") and model.get("cameraMode") == mode and
        abs(model["frameId"] - frame_id) <= 2 and d >= 3):
      point = anchor(model, gps, nav.get("targetWgs"), d)
    return action, d, point


  def lane_match(self, store, gps, model_v2=None):
    """Query real GaodeHQ lane matching + modelV2 4-rule fusion for AR HUD."""
    try:
      import sys as _sys
      if "/userdata/lane_extractor" not in _sys.path:
        _sys.path.insert(0, "/userdata/lane_extractor")
      import lane_matcher as _lm
      import vision_fusion as _vf
      if not gps or not gps.get("hasFix"):
        return None
      vl = _vf.extract_vision_lanes(model_v2) if model_v2 is not None else None
      nv = self.nav or {}
      route_info = None
      if nv.get("valid") and nv.get("naviStatus") == 1:
        route_info = {
          "guideCode": int(nv.get("guideAction") or 0),
          "nextDistM": float(nv.get("distanceToNextGuidance") or 0.0),
        }
      return _lm.match_and_guide(
        lat_wgs=gps.get("lat"), lon_wgs=gps.get("lon"),
        heading_deg=gps.get("bearingDeg") if gps.get("bearingDeg") is not None else gps.get("bearing"),
        rtk_state=str(gps.get("rtkState") or "SINGLE"),
        rtk_used=bool(gps.get("rtkUsed")),
        h_acc_m=gps.get("hAcc"),
        route_info=route_info,
        vision_lanes=vl,
      )
    except Exception:
      return None


def anchor(model, gps, target, d):
  frame = model["frame"]
  ground = frame.get("ground")
  if (ground and target and d <= 100 and (gps.get("speed") or 0) >= 2 and
      0 < (gps.get("hAcc") or 0) <= 5 and math.isfinite(gps.get("bearingDeg", math.nan))):
    rad = math.radians(gps["bearingDeg"])
    east = (target[1] - gps["lon"]) * 111195 * math.cos(math.radians(gps["lat"]))
    north = (target[0] - gps["lat"]) * 111195
    forward = east * math.sin(rad) + north * math.cos(rad)
    right = east * math.cos(rad) - north * math.sin(rad) + ground["offset"]
    if forward < 3 or abs(math.hypot(east, north) - d) > max(10, d * .25):
      return None
    x, y, z = np.asarray(ground["matrix"]) @ [forward, right, ground["height"]]
    if z <= .1:
      return None
    point = (x / z, y / z)
  else:
    path = model.get("path") or {}
    arc = path.get("distanceM") or []
    i = next((j for j, m in enumerate(arc) if m >= d), 0)
    if not i or arc[i] <= arc[i-1]:
      return None
    t = (d - arc[i-1]) / (arc[i] - arc[i-1])
    point = tuple(sum((1-t)*path[k][i-1][axis] + t*path[k][i][axis]
                      for k in ("left", "right")) / 2 for axis in (0, 1))
  if 0 <= point[0] < frame["w"] and 0 <= point[1] < frame["h"]:
    return tuple(map(float, point))
  return None
