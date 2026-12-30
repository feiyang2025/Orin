"""Safe, self-contained BYD HD road + Amap route -> BigVIEW/N16 nav_map & navigation input.

Default OFF (controlled by /applog/sunnypilot/params/d/BydNoaModelNavInput == "1").
When OFF, update() returns {} in <1us so modeld feeds all zeros (100% identical to stock SP).
Any exception is caught and returns {} so modeld can never crash.
"""
from __future__ import annotations

import json
import math
import os
import time
from typing import Any

import numpy as np

try:
  import cv2
except Exception:  # pragma: no cover
  cv2 = None

PARAM_PATH = "/applog/sunnypilot/params/d/BydNoaModelNavInput"
WEB_NAV_PATH = "/run/carrot-byd-nav-live/web_nav.json"
LANE_ROUTE_PATH = "/run/carrot-byd-nav-live/lane_route.json"
LANE_MAP_CANDIDATES = (
  "/run/carrot-byd-nav-live/lane_map.json",
  "/userdata/carrot-byd-road-refresh/state/lane_map.json",
)
HD_ROAD_TSV_CANDIDATES = (
  "/userdata/carrot-byd-road-refresh/state/road_accumulator.tsv",
  "/userdata/carrot-byd-road-refresh/state/final_verify/roads-from-mfr.tsv",
  "/userdata/carrot-byd-road-refresh/state/v3_wide/roads-mfr.tsv",
)

# Exact training raster geometry from 977-OP renderer.py
SIZE = 256
METERS_PER_PIXEL = 1.0
EGO_X = 128.0
EGO_Y = 192.0  # three quarters down the 256x256 frame
ROAD_INTENSITY = 255
ROUTE_INTENSITY = 128
ROAD_WIDTH = 9
ROUTE_WIDTH = 5
MAX_ROAD_DIST_M = 100.0
VALHALLA_COMMAND_COUNT = 46

# BYD guideAction enum -> Valhalla command index (helpers.py)
BYD_GUIDE_TO_VALHALLA = {
  1: 15,  # left
  2: 10,  # right
  3: 16,  # slight left
  4: 9,   # slight right
  5: 14,  # sharp left
  6: 11,  # sharp right
  7: 13,  # uturn
  8: 8,   # straight
  9: 16,  # keep left -> slight left
  10: 9,  # keep right -> slight right
  # X2 11..18 select a branch or a straight lane. They are not ramp or roundabout commands.
  19: 26, # enter roundabout
}

CN_ACTION_TO_VALHALLA = (
  ("掉头", 13),
  ("左后", 14),
  ("右后", 11),
  ("左前", 16),
  ("右前", 9),
  ("靠左", 16),
  ("靠右", 9),
  ("左转", 15),
  ("右转", 10),
  ("上匝道", 18),
  ("下匝道", 20),
  ("驶出", 20),
  ("环岛", 26),
  ("直行", 8),
)

ARROW_LOCAL = np.array([(0, -9), (7, 7), (0, 3), (-7, 7)], dtype=np.int32)
ARROW_PTS = (ARROW_LOCAL + np.array([int(EGO_X), int(EGO_Y)], dtype=np.int32)).reshape((-1, 1, 2))


def _out_of_china(lat: float, lon: float) -> bool:
  return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
  ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
  ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
  ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
  ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
  return ret


def _transform_lon(x: float, y: float) -> float:
  ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
  ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
  ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
  ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
  return ret


def gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
  if _out_of_china(lat, lon):
    return lat, lon
  a = 6378245.0
  ee = 0.00669342162296594323
  dlat = _transform_lat(lon - 105.0, lat - 35.0)
  dlon = _transform_lon(lon - 105.0, lat - 35.0)
  radlat = lat / 180.0 * math.pi
  magic = math.sin(radlat)
  magic = 1.0 - ee * magic * magic
  sqrtmagic = math.sqrt(magic)
  dlat = (dlat * 180.0) / ((a * (1.0 - ee)) / (magic * sqrtmagic) * math.pi)
  dlon = (dlon * 180.0) / (a / sqrtmagic * math.cos(radlat) * math.pi)
  return lat - dlat, lon - dlon


def _is_enabled() -> bool:
  try:
    with open(PARAM_PATH, "r", encoding="utf-8") as f:
      return f.read().strip() == "1"
  except Exception:
    return False


def _wgs_to_screen(pts_wgs: np.ndarray, ego_lat: float, ego_lon: float,
                   cos_b: float, sin_b: float, m_per_lon: float) -> np.ndarray:
  """Project (N,2) [lat, lon] WGS-84 points into heading-up 256x256 pixel coordinates."""
  north = (pts_wgs[:, 0] - ego_lat) * 111320.0
  east = (pts_wgs[:, 1] - ego_lon) * m_per_lon
  # Heading-up: forward = east*sin(b) + north*cos(b), right = east*cos(b) - north*sin(b)
  fwd = east * sin_b + north * cos_b
  right = east * cos_b - north * sin_b
  px = EGO_X + right / METERS_PER_PIXEL
  py = EGO_Y - fwd / METERS_PER_PIXEL
  return np.stack([px, py], axis=-1)


def build_navigation_vec(guide_action: int | None, dist_m: float | None,
                         action_text: str = "") -> tuple[np.ndarray, int | None]:
  vec = np.zeros((1, VALHALLA_COMMAND_COUNT + 1), dtype=np.float32)
  cmd = BYD_GUIDE_TO_VALHALLA.get(int(guide_action)) if guide_action else None
  if cmd is None and action_text:
    for kw, cid in CN_ACTION_TO_VALHALLA:
      if kw in action_text:
        cmd = cid
        break
  if cmd is not None and cmd > 6 and dist_m is not None and math.isfinite(dist_m) and dist_m >= 0:
    vec[0, cmd] = 1.0
    vec[0, -1] = float(dist_m) / 100.0
  return vec, cmd


class BydNavInput:
  """Caches BYD HD roads + Amap route and renders 256x256 nav_map + 47-dim navigation."""

  def __init__(self) -> None:
    self._enabled = False
    self._last_param_check = 0.0
    self._roads_mtime = -1.0
    self._roads_path = ""
    self._roads: list[tuple[float, float, float, float, np.ndarray]] = []  # (minLat,maxLat,minLon,maxLon,pts_wgs)
    self._route_version: tuple[int, int, int] | None = None
    self._route_active = False
    self._route_wgs: np.ndarray | None = None
    self._last_render_ts = -math.inf
    self._last_map: np.ndarray | None = None
    self._last_has_roads = False

  def _refresh_roads(self) -> None:
    # Prefer full reconstructed GaodeHQ laneGroups roadPts (2,025+ groups / 4,668+ lanes)
    for lcand in LANE_MAP_CANDIDATES:
      if os.path.isfile(lcand) and os.path.getsize(lcand) > 0:
        mtime = os.path.getmtime(lcand)
        if lcand == self._roads_path and mtime == self._roads_mtime:
          return
        try:
          with open(lcand, "r", encoding="utf-8") as f:
            raw = json.load(f)
          roads = []
          for lg in (raw.get("laneGroups") or []):
            rpts = lg.get("roadPts") or []
            if len(rpts) < 2:
              continue
            wpts = [gcj02_to_wgs84(float(p[0]), float(p[1])) for p in rpts]
            arr = np.array(wpts, dtype=np.float64)
            roads.append((float(arr[:, 0].min()), float(arr[:, 0].max()),
                          float(arr[:, 1].min()), float(arr[:, 1].max()), arr))
          if roads:
            self._roads = roads
            self._roads_path = lcand
            self._roads_mtime = mtime
            return
        except Exception:
          pass
    path = ""
    for cand in HD_ROAD_TSV_CANDIDATES:
      if os.path.isfile(cand) and os.path.getsize(cand) > 0:
        path = cand
        break
    if not path:
      self._roads = []
      self._roads_path = ""
      self._roads_mtime = -1.0
      return
    mtime = os.path.getmtime(path)
    if path == self._roads_path and mtime == self._roads_mtime:
      return
    roads = []
    with open(path, encoding="utf-8", errors="replace") as f:
      for line in f:
        parts = line.strip().split()
        if len(parts) < 5:
          continue
        try:
          lon_i = int(parts[1])
          lat_i = int(parts[2])
          pts = [(lat_i / 1e6, lon_i / 1e6)]
          for j in range(3, len(parts) - 1, 2):
            lon_i += int(parts[j])
            lat_i += int(parts[j + 1])
            pts.append((lat_i / 1e6, lon_i / 1e6))
          arr = np.array(pts, dtype=np.float64)
          roads.append((float(arr[:, 0].min()), float(arr[:, 0].max()),
                        float(arr[:, 1].min()), float(arr[:, 1].max()), arr))
        except ValueError:
          continue
    self._roads = roads
    self._roads_path = path
    self._roads_mtime = mtime

  def _refresh_route(self) -> None:
    try:
      stat = os.stat(WEB_NAV_PATH)
      w_ver = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except OSError:
      w_ver = None
    try:
      lstat = os.stat(LANE_ROUTE_PATH)
      l_ver = (lstat.st_ino, lstat.st_mtime_ns, lstat.st_size)
    except OSError:
      l_ver = None
    version = (w_ver, l_ver)
    if version == self._route_version:
      return
    # gaode_api replaces this file atomically. Invalidate before parsing:
    # a malformed replacement must never resurrect the last good route.
    self._route_version = version
    self._route_active = False
    self._route_wgs = None
    self._last_map = None
    self._last_has_roads = False
    self._last_render_ts = -math.inf
    if w_ver is None:
      return
    try:
      with open(WEB_NAV_PATH, encoding="utf-8") as f:
        raw = json.load(f)
      if not isinstance(raw, dict) or raw.get("active") is not True:
        return
      # Prefer Dijkstra optimal lane-level polyline when present and routed
      poly = []
      try:
        if l_ver is not None:
          with open(LANE_ROUTE_PATH, "r", encoding="utf-8") as lf:
            lr_raw = json.load(lf)
          if isinstance(lr_raw, dict) and lr_raw.get("routed") and len(lr_raw.get("polyline") or []) >= 2:
            poly = lr_raw["polyline"]
      except Exception:
        poly = []
      if not poly:
        poly = raw.get("polyline") or []
      use_gcj = len(poly) >= 2
      points = poly if use_gcj else [st.get("endWgs") for st in raw.get("steps") or []]
      if len(points) < 2:
        return
      pts_wgs = []
      for pt in points:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
          return
        lat, lon = float(pt[0]), float(pt[1])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
          return
        pts_wgs.append(gcj02_to_wgs84(lat, lon) if use_gcj else (lat, lon))
      self._route_wgs = np.asarray(pts_wgs, dtype=np.float64)
      self._route_active = True
    except OSError:
      self._route_version = None  # retry a transient read error
    except (ValueError, TypeError, AttributeError, OverflowError):
      return

  def render_frame(self, ego_lat: float, ego_lon: float, bearing_deg: float,
                   guide_action: int | None = None, dist_m: float | None = None) -> dict[str, Any]:
    """Render 256x256 uint8 nav_map + 47-dim navigation vector + diagnostics."""
    self._refresh_roads()
    self._refresh_route()
    img = np.zeros((SIZE, SIZE), dtype=np.uint8)
    rad = math.radians(bearing_deg)
    cos_b, sin_b = math.cos(rad), math.sin(rad)
    m_per_lon = 111320.0 * max(0.1, math.cos(math.radians(ego_lat)))
    # Bounding box filter (~350m radius in degrees)
    dlat_box = 350.0 / 111320.0
    dlon_box = 350.0 / m_per_lon

    min_road_dist_sq = float("inf")
    roads_drawn = 0
    if cv2 is not None and self._roads:
      for r_min_la, r_max_la, r_min_lo, r_max_lo, arr in self._roads:
        if (r_max_la < ego_lat - dlat_box or r_min_la > ego_lat + dlat_box
            or r_max_lo < ego_lon - dlon_box or r_min_lo > ego_lon + dlon_box):
          continue
        scr = _wgs_to_screen(arr, ego_lat, ego_lon, cos_b, sin_b, m_per_lon)
        # Check distance to ego (128, 192)
        dx = scr[:, 0] - EGO_X
        dy = scr[:, 1] - EGO_Y
        vx, vy = np.diff(dx), np.diff(dy)
        t = np.clip(-(dx[:-1]*vx + dy[:-1]*vy) / np.maximum(vx*vx + vy*vy, 1e-12), 0, 1)
        d2 = float(np.min((dx[:-1]+t*vx)**2 + (dy[:-1]+t*vy)**2)) if len(t) else float(dx[0]**2 + dy[0]**2)
        if d2 < min_road_dist_sq:
          min_road_dist_sq = d2
        pts_i = np.round(scr).astype(np.int32).reshape((-1, 1, 2))
        cv2.polylines(img, [pts_i], False, ROAD_INTENSITY, thickness=ROAD_WIDTH, lineType=cv2.LINE_AA)
        roads_drawn += 1

    route_drawn = False
    if cv2 is not None and self._route_active and self._route_wgs is not None and len(self._route_wgs) >= 2:
      scr_rt = _wgs_to_screen(self._route_wgs, ego_lat, ego_lon, cos_b, sin_b, m_per_lon)
      pts_rt = np.round(scr_rt).astype(np.int32).reshape((-1, 1, 2))
      cv2.polylines(img, [pts_rt], False, ROUTE_INTENSITY, thickness=ROUTE_WIDTH, lineType=cv2.LINE_AA)
      # Drawing a polyline entirely outside the raster paints no route.
      route_drawn = any(cv2.clipLine((0, 0, SIZE, SIZE), tuple(a), tuple(b))[0]
                        for a, b in zip(pts_rt[:-1, 0], pts_rt[1:, 0]))

    if cv2 is not None:
      cv2.polylines(img, [ARROW_PTS], True, 0, thickness=4, lineType=cv2.LINE_AA)
      cv2.fillPoly(img, [ARROW_PTS], ROAD_INTENSITY, lineType=cv2.LINE_AA)

    has_nearby_roads = (roads_drawn > 0 and min_road_dist_sq <= MAX_ROAD_DIST_M * MAX_ROAD_DIST_M)
    # A cached route alone cannot establish which manoeuvre is current.
    nav_vec, cmd_id = build_navigation_vec(guide_action, dist_m)
    return {
      "img_u8": img,
      "nav_vec": nav_vec,
      "cmd_id": cmd_id,
      "roads_drawn": roads_drawn,
      "route_drawn": route_drawn,
      "has_nearby_roads": has_nearby_roads,
      "min_road_dist_m": math.sqrt(min_road_dist_sq) if math.isfinite(min_road_dist_sq) else None,
      "route_active": self._route_active,
      "roads_source": os.path.basename(self._roads_path) if self._roads_path else "none",
    }

  def update(self, sm) -> dict[str, np.ndarray]:
    """Called once per modeld frame. Returns {} whenever disabled or stale."""
    try:
      now = time.monotonic()
      # Never reuse an enabled switch after it was turned off.
      if self._enabled or now - self._last_param_check >= 1.0:
        self._last_param_check = now
        self._enabled = _is_enabled()
      if not self._enabled:
        return {}

      # Freshness check on GPS
      if not sm.seen.get("gpsLocationExternal", False) or not sm.valid["gpsLocationExternal"]:
        return {}
      if not 0 <= now - sm.recv_time["gpsLocationExternal"] <= 2.0:
        return {}
      gps = sm["gpsLocationExternal"]
      if not getattr(gps, "hasFix", False):
        return {}
      lat, lon, brg = float(gps.latitude), float(gps.longitude), float(gps.bearingDeg)
      if not (-90 <= lat <= 90 and -180 <= lon <= 180 and math.isfinite(brg)):
        return {}

      # Freshness check on bydNavInfo
      guide_action = None
      dist_m = None
      if sm.seen.get("bydNavInfo", False) and sm.valid["bydNavInfo"] and 0 <= now - sm.logMonoTime["bydNavInfo"] / 1e9 <= 2.0:
        bn = sm["bydNavInfo"]
        status = getattr(bn, "naviStatus", None)
        if getattr(bn, "valid", False) and getattr(status, "raw", status) == 1:
          guide_action = int(getattr(bn, "guideAction", 0) or 0)
          dist_m = float(getattr(bn, "distanceToNextGuidance", math.nan))

      if guide_action is None or guide_action not in BYD_GUIDE_TO_VALHALLA or dist_m is None or not math.isfinite(dist_m) or dist_m < 0:
        self._last_map = None
        self._last_render_ts = -math.inf
        return {}

      # Check cancellation even between raster updates. Cache negative
      # coverage results too, and skip road parsing when geometry is absent.
      self._refresh_route()
      if self._route_wgs is None:
        return {"navigation": build_navigation_vec(guide_action, dist_m)[0]}
      if now - self._last_render_ts >= 0.2:
        res = self.render_frame(lat, lon, brg, guide_action=guide_action, dist_m=dist_m)
        self._last_render_ts = now
        self._last_has_roads = bool(res["has_nearby_roads"] and res["route_active"] and res["route_drawn"])
        if self._last_has_roads:
          self._last_map = res["img_u8"].astype(np.float32).reshape(1, 1, SIZE, SIZE)
        else:
          self._last_map = None
        nav_vec = res["nav_vec"]
      else:
        nav_vec, _ = build_navigation_vec(guide_action, dist_m)

      out: dict[str, np.ndarray] = {}
      out["navigation"] = nav_vec
      if self._last_has_roads and self._last_map is not None:
        out["nav_map"] = self._last_map
      return out
    except Exception:
      return {}
