"""Read-only, display-only matching of active WGS route geometry to modelV2."""
import json
import math
import os
from functools import lru_cache

import numpy as np


@lru_cache(maxsize=2)
def _load(path, inode, modified, size):
  with open(path, encoding="utf8") as f:
    obj = json.load(f)
  return obj if isinstance(obj, dict) and obj.get("active") else {}


def current_plan():
  from .gaode_api import WEB_NAV_STATE_PATH
  try:
    s = os.stat(WEB_NAV_STATE_PATH)
    return _load(WEB_NAV_STATE_PATH, s.st_ino, s.st_mtime_ns, s.st_size)
  except (ValueError, OSError):
    return {}


def match(nav, gps, model, fid, mode, age):
  # Project only confirmed overlap. No extrapolation through a junction.
  if not (nav.get("routeTs") and nav.get("valid") and nav.get("naviStatus") == 1
          and nav.get("guideAction") != 20 and 0 <= age < 2 and model.get("ok")
          and model.get("cameraMode") == mode and abs(model["frameId"] - fid) <= 2
          and gps.get("hasFix") and 0 < (gps.get("hAcc") or 0) <= 3
          and 2 <= (gps.get("speed") or 0) <= 70 and 0 <= gps["bearingDeg"] <= 360):
    return []
  plan = current_plan()
  idx = nav.get("stepIndex")
  if plan.get("ts") != nav["routeTs"] or not isinstance(idx, int) or not 0 <= idx < len(plan["steps"]):
    return []
  step = plan["steps"][idx]
  shape = step.get("shapeWgs") or []
  if len(shape) < 2 or step.get("endWgs") != nav.get("targetWgs"):
    return []
  coords = np.asarray(shape, dtype=float)
  if coords.ndim != 2 or coords.shape[1] != 2 or not np.isfinite(coords).all():
    return []
  north = (coords[:,0] - gps["lat"]) * 111195
  east = (coords[:,1] - gps["lon"]) * (111195 * math.cos(math.radians(gps["lat"])))
  r = math.radians(gps["bearingDeg"])
  x = north*math.cos(r) + east*math.sin(r)
  y = east*math.cos(r) - north*math.sin(r)
  dx, dy = np.diff(x), np.diff(y)
  lengths = np.hypot(dx, dy)
  arc = np.r_[0., np.cumsum(lengths)]
  if not np.isfinite(arc[-1]) or arc[-1] < 4:
    return []
  remaining = nav["distanceToNextGuidance"]
  road = step.get("distance") or arc[-1]
  if remaining < 6 or road <= 0:
    return []
  # The bridge's distance and step identity disambiguate nearby parallel legs.
  pos = np.clip(-(x[:-1]*dx+y[:-1]*dy)/np.maximum(lengths**2,1e-6),0,1)
  err = np.hypot(x[:-1]+pos*dx,y[:-1]+pos*dy)
  s = arc[:-1]+pos*lengths
  candidates = np.where((err <= 2.5) & (dx > lengths*.90) &
                        (np.abs((arc[-1]-s)*road/arc[-1]-remaining) <= 6+gps["speed"]*age))[0]
  if not len(candidates) or np.ptp(s[candidates]) > 6:
    return []
  start = s[candidates[np.argmin(err[candidates])]]
  path = model["path"]
  metric = path.get("xyM") or []
  frame = model["frame"]
  pts = []
  prev = 0.
  for (mx,my),d,left,right in zip(metric,path["distanceM"],path["left"],path["right"],strict=True):
    if d < 4:
      continue
    if d > 65 or d <= prev or start+d > arc[-1] or not left or not right:
      break
    rx,ry = np.interp(start+d,arc,x),np.interp(start+d,arc,y)
    if math.hypot(rx-mx,ry-my) > 1.6 or (prev and rx <= last_x):
      break
    u,v = [(a+b)/2 for a,b in zip(left,right,strict=True)]
    if not (0 <= u < frame["w"] and 0 <= v < frame["h"]):
      if pts:
        break
      continue
    pts.append([round(u,1),round(v,1)])
    prev,last_x = d,rx
  return pts if len(pts) >= 3 else []
