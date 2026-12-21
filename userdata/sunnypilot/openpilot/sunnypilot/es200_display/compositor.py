"""ES200 OpenCV display compositor with selectable canvas size and live Amap tiles.

The usable video area depends on the screen and the player.
- Pure C++ OpenCV (cv2) + NumPy rendering (~4-6 ms/frame on Orin ARM NEON vs 65ms PIL).
- Zero OpenCL, zero per-frame PIL alpha_composite / LANCZOS overhead.
- Clean Sunnypilot-inspired HUD overlay (translucent driving path, lane lines,
  lead chevron, compact MAX / Ego speed pills, subtle engaged accent).
- Non-blocking asynchronous Amap (style=8) live map renderer on the map pane
  with WGS84 -> GCJ02 conversion and in-memory tile LRU cache.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import math
import threading
import time
from typing import Any
import urllib.request

import cv2
import numpy as np

from .config import OUTPUT_HEIGHT, OUTPUT_WIDTH
from .ar_turn import GOLD, draw_turn
from .sources import FramePacket


@dataclass(frozen=True)
class LayoutRects:
  op_rect: tuple[int, int, int, int]
  status_rect: tuple[int, int, int, int] | None
  map_rect: tuple[int, int, int, int] | None


def compute_layout(layout: str, op_ratio: int, width: int = OUTPUT_WIDTH, height: int = OUTPUT_HEIGHT) -> LayoutRects:
  """Use the entire selected canvas and keep the split on an even pixel."""
  if layout == "fullscreen":
    return LayoutRects(op_rect=(0, 0, width, height), status_rect=None, map_rect=None)

  ratio = max(40, min(75, int(op_ratio)))
  op_w = int(round(width * ratio / 100.0)) & ~1
  map_w = width - op_w

  if layout == "op_right":
    return LayoutRects(
      op_rect=(map_w, 0, op_w, height),
      status_rect=None,
      map_rect=(0, 0, map_w, height),
    )

  return LayoutRects(
    op_rect=(0, 0, op_w, height),
    status_rect=None,
    map_rect=(op_w, 0, map_w, height),
  )


def _wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
  if lon < 72.004 or lon > 137.8347 or lat < 0.8293 or lat > 55.8271:
    return lat, lon
  a = 6378245.0
  ee = 0.00669342162296594323
  x = lon - 105.0
  y = lat - 35.0
  dlat = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
  dlat += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
  dlat += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
  dlat += (160.0 * math.sin(y / 12.0 * math.pi) + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
  dlon = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
  dlon += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
  dlon += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
  dlon += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
  rad_lat = lat / 180.0 * math.pi
  magic = math.sin(rad_lat)
  magic = 1.0 - ee * magic * magic
  sqrt_magic = math.sqrt(magic)
  dlat = (dlat * 180.0) / ((a * (1.0 - ee)) / (magic * sqrt_magic) * math.pi)
  dlon = (dlon * 180.0) / (a / sqrt_magic * math.cos(rad_lat) * math.pi)
  return lat + dlat, lon + dlon


class _AmapTileRenderer:
  """Non-blocking Amap (style=8) raster tile renderer with background fetch & LRU cache."""

  def __init__(self, zoom: int = 16, max_tiles: int = 96) -> None:
    self.zoom = zoom
    self._max_tiles = max_tiles
    self._lock = threading.Lock()
    self._decode_cond = threading.Condition(self._lock)
    self._closing = False
    self._decoding = 0
    self._cache: OrderedDict[tuple[int, int, int], np.ndarray] = OrderedDict()
    self._inflight: set[tuple[int, int, int]] = set()
    self._failed_until: dict[tuple[int, int, int], float] = {}
    self._last_lat = 39.5551
    self._last_lon = 116.7584

  def close(self) -> None:
    # The isolated GPU process can exit while HTTP requests are in flight.
    # Drain native decodes, but never wait for a network timeout on shutdown.
    with self._decode_cond:
      self._closing = True
      self._decode_cond.wait_for(lambda: self._decoding == 0)

  def _fetch_tile(self, key: tuple[int, int, int]) -> None:
    z, tx, ty = key
    sub = ((tx + ty) & 3) + 1
    url = f"https://webrd0{sub}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={tx}&y={ty}&z={z}"
    decoding = False
    try:
      req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
      with urllib.request.urlopen(req, timeout=4.0) as resp:
        raw = resp.read()
      with self._decode_cond:
        if self._closing:
          return
        self._decoding += 1
        decoding = True
      arr = np.frombuffer(raw, dtype=np.uint8)
      rgb_mode = getattr(cv2, "IMREAD_COLOR_RGB", None)
      rgb = cv2.imdecode(arr, rgb_mode if rgb_mode is not None else cv2.IMREAD_COLOR)
      if rgb is None or not rgb.size:
        raise ValueError("empty map tile")
      if rgb.shape[0] != 256 or rgb.shape[1] != 256:
        rgb = cv2.resize(rgb, (256, 256), interpolation=cv2.INTER_LINEAR)
      if rgb_mode is None:
        rgb = cv2.cvtColor(rgb, cv2.COLOR_BGR2RGB)
      with self._lock:
        self._failed_until.pop(key, None)
        self._cache[key] = rgb
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_tiles:
          self._cache.popitem(last=False)
    except Exception:
      with self._lock:
        # Bad GPS/network runs must not retain every failed tile ever seen.
        now = time.monotonic()
        self._failed_until = {k:v for k,v in self._failed_until.items() if v > now}
        if len(self._failed_until) >= 128:
          self._failed_until.pop(next(iter(self._failed_until)))
        self._failed_until[key] = now + 15.0
    finally:
      with self._decode_cond:
        self._inflight.discard(key)
        if decoding:
          self._decoding -= 1
          if self._closing and not self._decoding:
            self._decode_cond.notify_all()

  def _request_tile(self, key: tuple[int, int, int]) -> np.ndarray | None:
    now = time.monotonic()
    with self._lock:
      tile = self._cache.get(key)
      if tile is not None:
        self._cache.move_to_end(key)
        return tile
      if self._closing or key in self._inflight or len(self._inflight) >= 6:
        return None
      if self._failed_until.get(key, 0.0) > now:
        return None
      self._inflight.add(key)
    threading.Thread(target=self._fetch_tile, args=(key,), daemon=True).start()
    return None

  def share_slot(self, key, previous, tile, slot):
    # Called by the GPU worker between frames only. Background fetches never
    # write into a mapped slot or reuse an invalidated coordinate.
    with self._lock:
      if self._cache.get(previous) is slot:
        del self._cache[previous]
      slot[:] = tile
      if self._cache.get(key) is tile:
        self._cache[key] = slot

  def tile_view(self, telemetry):
    lat = telemetry.get("lat")
    lon = telemetry.get("lon")
    has_gps = bool(telemetry.get("gpsValid")) and lat is not None and lon is not None and (lat != 0 or lon != 0)
    if has_gps:
      self._last_lat = float(lat)
      self._last_lon = float(lon)

    glat, glon = _wgs84_to_gcj02(self._last_lat, self._last_lon)
    z = self.zoom
    n = 1 << z
    lat_rad = math.radians(max(-85.0, min(85.0, glat)))
    cx = ((glon + 180.0) / 360.0) * n * 256.0
    cy = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n * 256.0

    return z,n,cx,cy,has_gps

  def render(self, canvas: np.ndarray, mx: int, my: int, mw: int, mh: int, telemetry: dict[str, Any]) -> None:
    z,n,cx,cy,has_gps=self.tile_view(telemetry)
    # Base dark slate fill in case some tiles are still loading
    roi = canvas[my:my + mh, mx:mx + mw]
    cv2.rectangle(roi, (0, 0), (mw-1, mh-1), (20, 27, 36), -1)

    min_tx = int(math.floor((cx - mw / 2.0) / 256.0))
    max_tx = int(math.floor((cx + mw / 2.0) / 256.0))
    min_ty = int(math.floor((cy - mh / 2.0) / 256.0))
    max_ty = int(math.floor((cy + mh / 2.0) / 256.0))

    tiles_drawn = 0
    for tx in range(min_tx, max_tx + 1):
      if tx < 0 or tx >= n:
        continue
      for ty in range(min_ty, max_ty + 1):
        if ty < 0 or ty >= n:
          continue
        tile = self._request_tile((z, tx, ty))
        if tile is None:
          continue
        dx = int(round(tx * 256.0 - cx + mw / 2.0))
        dy = int(round(ty * 256.0 - cy + mh / 2.0))
        sx0 = max(0, -dx)
        sy0 = max(0, -dy)
        dx0 = max(0, dx)
        dy0 = max(0, dy)
        cw = min(256 - sx0, mw - dx0)
        ch = min(256 - sy0, mh - dy0)
        if cw > 0 and ch > 0:
          roi[dy0:dy0 + ch, dx0:dx0 + cw] = tile[sy0:sy0 + ch, sx0:sx0 + cw]
          tiles_drawn += 1

    if tiles_drawn == 0:
      # Subtle offline grid
      for gx in range(0, mw, 48):
        cv2.line(roi, (gx, 0), (gx, mh), (32, 44, 58), 1)
      for gy in range(0, mh, 48):
        cv2.line(roi, (0, gy), (mw, gy), (32, 44, 58), 1)

    self.markers(roi,mw,mh,has_gps)

  @staticmethod
  def markers(roi,mw,mh,has_gps):
    # Ego marker at map center
    px, py = mw // 2, mh // 2
    dot_col = (34, 197, 94) if has_gps else (245, 158, 11)
    cv2.circle(roi, (px, py), 16, dot_col, 2, cv2.LINE_AA)
    arrow = np.array([[px, py - 12], [px + 9, py + 9], [px, py + 4], [px - 9, py + 9]], dtype=np.int32)
    cv2.fillConvexPoly(roi, arrow, dot_col, cv2.LINE_AA)
    cv2.polylines(roi, [arrow], True, (255, 255, 255), 2, cv2.LINE_AA)

    # Compact top-right GPS pill
    pill_txt = "GPS OK" if has_gps else "GPS WAIT"
    pw, ph = 112, 28
    px0, py0 = mw - pw - 12, 12
    sub = roi[py0:py0 + ph, px0:px0 + pw]
    cv2.addWeighted(sub, 0.35, np.full_like(sub, (12, 18, 28)), 0.65, 0, dst=sub)
    cv2.rectangle(roi, (px0, py0), (px0 + pw, py0 + ph), dot_col, 1, cv2.LINE_AA)
    cv2.circle(roi, (px0 + 14, py0 + ph // 2), 5, dot_col, -1, cv2.LINE_AA)
    cv2.putText(roi, pill_txt, (px0 + 26, py0 + 19), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (240, 246, 252), 1, cv2.LINE_AA)


def _blend_rect(img: np.ndarray, x0: int, y0: int, x1: int, y1: int, color: tuple[int, int, int], alpha: float) -> None:
  h, w = img.shape[:2]
  x0, y0 = max(0, x0), max(0, y0)
  x1, y1 = min(w, x1), min(h, y1)
  if x1 <= x0 or y1 <= y0:
    return
  roi = img[y0:y1, x0:x1]
  bg = np.empty_like(roi)
  bg[:] = color
  cv2.addWeighted(roi, 1.0 - alpha, bg, alpha, 0, dst=roi)


def _blend_poly(img: np.ndarray, pts: np.ndarray, color: tuple[int, int, int], alpha: float) -> None:
  if pts.shape[0] < 3:
    return
  h, w = img.shape[:2]
  x0 = max(0, int(pts[:, 0].min()))
  y0 = max(0, int(pts[:, 1].min()))
  x1 = min(w, int(pts[:, 0].max()) + 1)
  y1 = min(h, int(pts[:, 1].max()) + 1)
  if x1 <= x0 or y1 <= y0:
    return
  roi = img[y0:y1, x0:x1]
  overlay = roi.copy()
  local_pts = pts - np.array([[x0, y0]], dtype=np.int32)
  cv2.fillPoly(overlay, [local_pts], color, cv2.LINE_AA)
  cv2.addWeighted(roi, 1.0 - alpha, overlay, alpha, 0, dst=roi)


@dataclass(frozen=True)
class CameraView:
  """One pixel-center transform for OpenCV's ROI resize and every overlay."""
  x: int
  y: int
  w: int
  h: int
  out_w: int
  out_h: int

  @classmethod
  def cover(cls, sw: int, sh: int, ow: int, oh: int) -> CameraView:
    w = min(sw, max(1, round(sh * ow / oh)))
    h = min(sh, max(1, round(sw * oh / ow)))
    return cls((sw - w) // 2, int((sh - h) * .55), w, h, ow, oh)

  def project(self, points: Any) -> np.ndarray:
    xy = np.asarray(points, dtype=np.float64)
    mapped = (xy - (self.x, self.y) + .5) * (self.out_w/self.w, self.out_h/self.h) - .5
    return np.rint(np.clip(mapped, -100000, 100000)).astype(np.int32)


class DisplayCompositor:
  """OpenCV compositor for the ES200 Car TV stream."""

  def __init__(self, width: int = OUTPUT_WIDTH, height: int = OUTPUT_HEIGHT) -> None:
    self.width = width
    self.height = height
    self._map = _AmapTileRenderer(zoom=16)

  def _draw_op_hud(self, roi: np.ndarray, telemetry: dict[str, Any], view: CameraView) -> None:
    oh, ow = roi.shape[:2]

    engaged = bool(telemetry.get("engaged", False))
    lat_active = bool(telemetry.get("latActive", False))
    active = engaged or lat_active
    speed_kph = float(telemetry.get("speedKph", 0.0) or 0.0)
    set_speed = int(telemetry.get("setSpeedKph", 0) or 0)
    alert_text = str(telemetry.get("alertText", "") or "")

    def scale_pts(raw_pts: Any) -> np.ndarray:
      if not raw_pts or len(raw_pts) < 3:
        return np.empty((0, 2), dtype=np.int32)
      return view.project(raw_pts)

    # 1. Subtle lane lines & road edges (ROI-local blend, ~1ms)
    for prob, poly in telemetry.get("lanePolys") or ():
      pts = scale_pts(poly)
      if pts.shape[0] >= 3:
        _blend_poly(roi, pts, (235, 245, 255), min(0.65, 0.25 + 0.4 * float(prob)))

    for std, poly in telemetry.get("edgePolys") or ():
      pts = scale_pts(poly)
      if pts.shape[0] >= 3:
        _blend_poly(roi, pts, (245, 105, 85), max(0.18, min(0.55, 0.55 - 0.2 * float(std))))

    # 2. Driving path band (Sunnypilot green when active, soft blue when standby)
    turn = telemetry.get("arTurn")
    path_pts = scale_pts(telemetry.get("pathPoly"))
    if path_pts.shape[0] >= 3:
      path_col = (24, 214, 118) if active else (56, 152, 248)
      _blend_poly(roi, path_pts, path_col, 0.42 if active else 0.28)
      cv2.polylines(roi, [path_pts], True, GOLD if turn else path_col, 2 if turn else 1, cv2.LINE_AA)
    route = scale_pts(telemetry.get("arRoute"))
    if len(route) >= 3:
      cv2.polylines(roi, [route], False, (9, 43, 53), 6, cv2.LINE_AA)
      cv2.polylines(roi, [route], False, (97, 235, 255), 3, cv2.LINE_AA)
    if turn:
      draw_turn(roi, view, turn)

    # 3. Lead vehicle chevron
    lead_pt = telemetry.get("leadPoint")
    lead_dist = telemetry.get("leadDistM")
    if lead_pt and lead_dist is not None:
      lx, ly = map(int, view.project(lead_pt))
      if 20 < lx < ow - 20 and 20 < ly < oh - 30:
        tri = np.array([[lx, ly + 6], [lx - 15, ly + 26], [lx + 15, ly + 26]], dtype=np.int32)
        cv2.fillConvexPoly(roi, tri, (255, 196, 36), cv2.LINE_AA)
        cv2.polylines(roi, [tri], True, (18, 22, 28), 1, cv2.LINE_AA)
        tag = f"{lead_dist:.0f}m"
        _blend_rect(roi, lx - 26, ly + 29, lx + 26, ly + 50, (12, 18, 26), 0.72)
        cv2.putText(roi, tag, (lx - 19, ly + 44), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 232, 130), 1, cv2.LINE_AA)

    # 4. Sleek accent bar at top when engaged/latActive (replaces clunky full-frame border)
    accent = (22, 204, 118) if active else (56, 148, 244)
    if active:
      cv2.rectangle(roi, (0, 0), (ow - 1, 4), accent, -1)

    # 5. Top-left compact MAX Set Speed card
    _blend_rect(roi, 18, 16, 114, 104, (14, 20, 28), 0.72)
    cv2.rectangle(roi, (18, 16), (114, 104), accent, 2, cv2.LINE_AA)
    cv2.putText(roi, "MAX", (44, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (134, 239, 172) if active else (165, 184, 208), 2, cv2.LINE_AA)
    set_txt = f"{set_speed}" if set_speed > 0 else "--"
    tw, _ = cv2.getTextSize(set_txt, cv2.FONT_HERSHEY_SIMPLEX, 1.25, 3)[0]
    cv2.putText(roi, set_txt, (66 - tw // 2, 88), cv2.FONT_HERSHEY_SIMPLEX, 1.25, (255, 255, 255), 3, cv2.LINE_AA)

    # 6. Top-center Ego Speed readout (crisp, Sunnypilot style)
    cx = ow // 2
    _blend_rect(roi, cx - 72, 14, cx + 72, 106, (10, 14, 20), 0.62)
    spd_txt = f"{int(round(speed_kph))}"
    stw, _ = cv2.getTextSize(spd_txt, cv2.FONT_HERSHEY_SIMPLEX, 1.85, 4)[0]
    cv2.putText(roi, spd_txt, (cx - stw // 2, 74), cv2.FONT_HERSHEY_SIMPLEX, 1.85, (255, 255, 255), 4, cv2.LINE_AA)
    cv2.putText(roi, "km/h", (cx - 24, 97), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (190, 206, 224), 1, cv2.LINE_AA)

    # 7. Top-right compact status pill
    st_txt = "MADS ON" if active else "STANDBY"
    _blend_rect(roi, ow - 134, 16, ow - 16, 54, (14, 20, 28), 0.72)
    cv2.rectangle(roi, (ow - 134, 16), (ow - 16, 54), accent, 1, cv2.LINE_AA)
    cv2.circle(roi, (ow - 118, 35), 6, accent, -1, cv2.LINE_AA)
    cv2.putText(roi, st_txt, (ow - 104, 41), cv2.FONT_HERSHEY_SIMPLEX, 0.54, (242, 248, 255), 2, cv2.LINE_AA)

    # 8. Real driving alert banner (only shown for genuine warnings, never idle standby)
    if alert_text:
      _blend_rect(roi, cx - 220, oh - 84, cx + 220, oh - 32, (200, 56, 48), 0.85)
      cv2.rectangle(roi, (cx - 220, oh - 84), (cx + 220, oh - 32), (255, 190, 180), 2, cv2.LINE_AA)
      short_alert = alert_text[:28]
      atw, _ = cv2.getTextSize(short_alert, cv2.FONT_HERSHEY_SIMPLEX, 0.68, 2)[0]
      cv2.putText(roi, short_alert, (cx - atw // 2, oh - 51), cv2.FONT_HERSHEY_SIMPLEX, 0.68, (255, 255, 255), 2, cv2.LINE_AA)

  def compose(self, packet: FramePacket, settings: dict[str, Any]) -> np.ndarray:
    """Render one RGB frame at the current encoder dimensions."""
    layout = str(settings.get("layout", "op_left"))
    op_ratio = int(settings.get("opRatio", 60))
    rects = compute_layout(layout, op_ratio, self.width, self.height)

    canvas = np.empty((self.height, self.width, 3), dtype=np.uint8)
    ox, oy, ow, oh = rects.op_rect

    # Fast C++ aspect-preserving center-crop + linear resize of road camera into op_rect
    src = packet.rgb
    sh, sw = src.shape[:2]
    view = CameraView.cover(sw, sh, ow, oh)
    src_view = src[view.y:view.y+view.h, view.x:view.x+view.w]

    op_roi = canvas[oy:oy + oh, ox:ox + ow]
    if src_view.shape[1] == ow and src_view.shape[0] == oh:
      op_roi[:] = src_view
    else:
      cv2.resize(src_view, (ow, oh), dst=op_roi, interpolation=cv2.INTER_LINEAR)

    if not packet.already_composited:
      self._draw_op_hud(op_roi, packet.telemetry, view)

    if settings.get("_showClock"):
      ms = int((time.time() - (time.monotonic() - packet.timestamp)) * 1000)
      label = time.strftime("%H:%M:%S", time.gmtime(ms // 1000 + 8 * 3600)) + f".{ms%1000:03d}"
      cv2.rectangle(op_roi, (12, oh-45), (235, oh-9), (8, 15, 24), -1)
      cv2.putText(op_roi, label, (22, oh-18), cv2.FONT_HERSHEY_SIMPLEX, .85, (255,255,255), 2, cv2.LINE_AA)

    if rects.map_rect is not None:
      mx, my, mw, mh = rects.map_rect
      self._map.render(canvas, mx, my, mw, mh, packet.telemetry)
      div_x = ox + ow if layout == "op_left" else ox
      cv2.line(canvas, (div_x, 0), (div_x, self.height), (48, 62, 82), 2)

    return canvas
