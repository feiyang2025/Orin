"""Read-only frame and telemetry sources for ES200 OP display.

Supports three sources behind a single interface:
1. MockRoadSource: 1920x1080 animated highway scene + live telemetry for PC dev/testing.
2. VisionIpcSource: Reads native NV12 frames from Orin camerad VisionIPC + carrot_web state.
3. X11CaptureSource: Optional capture of DISPLAY=:99 native raylib UI on Orin.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import logging
import math
import os
import time
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from .config import OUTPUT_HEIGHT, OUTPUT_WIDTH

log = logging.getLogger("es200_display")


@dataclass
class FramePacket:
  """One 1920x1080 RGB frame paired with read-only OP telemetry."""

  rgb: np.ndarray              # shape (H, W, 3), uint8
  timestamp: float             # monotonic seconds
  frame_id: int
  source_name: str
  already_composited: bool = False  # True for native raylib X11 capture
  telemetry: dict[str, Any] = field(default_factory=dict)


class BaseFrameSource:
  name = "base"

  def open(self) -> None:
    pass

  def close(self) -> None:
    pass

  def read(self, timeout_s: float = 0.2) -> FramePacket | None:
    raise NotImplementedError


class MockRoadSource(BaseFrameSource):
  """Deterministic, crisp 1920x1080 synthetic highway source for local PC testing."""

  name = "mock"

  def __init__(self, width: int = OUTPUT_WIDTH, height: int = OUTPUT_HEIGHT) -> None:
    self.width = width
    self.height = height
    self._frame_id = 0
    self._start_ts = time.monotonic()
    self._sky_road_base = self._build_static_background()

  def _build_static_background(self) -> np.ndarray:
    """Pre-render crisp sky-to-asphalt gradient so per-frame generation stays fast (<12 ms)."""
    h, w = self.height, self.width
    horizon = int(h * 0.44)
    arr = np.zeros((h, w, 3), dtype=np.uint8)

    # Twilight-blue sky gradient
    y_sky = np.linspace(0.0, 1.0, horizon, dtype=np.float32)[:, None]
    arr[:horizon, :, 0] = (14 + 34 * y_sky).astype(np.uint8)
    arr[:horizon, :, 1] = (24 + 54 * y_sky).astype(np.uint8)
    arr[:horizon, :, 2] = (46 + 82 * y_sky).astype(np.uint8)

    # Horizon glow band
    arr[horizon - 4:horizon + 4, :, 0] = 74
    arr[horizon - 4:horizon + 4, :, 1] = 104
    arr[horizon - 4:horizon + 4, :, 2] = 136

    # Asphalt road surface gradient
    road_h = h - horizon
    y_road = np.linspace(0.0, 1.0, road_h, dtype=np.float32)[:, None]
    arr[horizon:, :, 0] = (28 + 20 * y_road).astype(np.uint8)
    arr[horizon:, :, 1] = (32 + 22 * y_road).astype(np.uint8)
    arr[horizon:, :, 2] = (38 + 24 * y_road).astype(np.uint8)

    return arr

  def read(self, timeout_s: float = 0.2) -> FramePacket:
    now = time.monotonic()
    t = now - self._start_ts
    self._frame_id += 1

    # Gentle simulated highway cruise with subtle steering curve
    curve = math.sin(t * 0.45) * 95.0
    speed_kph = 72.0 + 6.0 * math.sin(t * 0.25)
    set_speed_kph = 80
    lead_dist = 34.0 + 8.0 * math.sin(t * 0.35)
    engaged = True

    img = Image.fromarray(self._sky_road_base.copy(), mode="RGB")
    draw = ImageDraw.Draw(img)

    w, h = self.width, self.height
    horizon = int(h * 0.44)
    vp_x = int(w * 0.5 + curve * 0.45)

    # Distant hills / skyline silhouette
    hill_pts = [
      (0, horizon),
      (int(w * 0.14), horizon - 38),
      (int(w * 0.30), horizon - 18),
      (int(w * 0.48), horizon - 46),
      (int(w * 0.67), horizon - 22),
      (int(w * 0.84), horizon - 52),
      (w, horizon - 14),
      (w, horizon),
    ]
    draw.polygon(hill_pts, fill=(22, 34, 48))

    # Highway shoulder & multi-lane trapezoid
    road_poly = [
      (vp_x - 75, horizon),
      (vp_x + 75, horizon),
      (w + 260, h),
      (-260, h),
    ]
    draw.polygon(road_poly, fill=(38, 42, 49))

    # Animated dashed road lane dividers
    phase = (t * 2.8) % 1.0
    for i in range(9):
      z0 = (i + phase) / 9.0
      z1 = min(1.0, z0 + 0.055)
      p0 = z0 * z0
      p1 = z1 * z1
      y0 = int(horizon + p0 * (h - horizon))
      y1 = int(horizon + p1 * (h - horizon))
      if y1 <= y0 + 2:
        continue
      for lane_offset in (-1.0, 1.0):
        x0 = int(vp_x + curve * (1.0 - p0) * 0.2 + lane_offset * (34 + p0 * 500))
        x1 = int(vp_x + curve * (1.0 - p1) * 0.2 + lane_offset * (34 + p1 * 500))
        width_px = max(2, int(2 + p1 * 10))
        draw.line([(x0, y0), (x1, y1)], fill=(215, 222, 232), width=width_px)

    # Subtle lead vehicle silhouette ahead
    lead_scale = max(0.35, min(1.1, 28.0 / max(lead_dist, 12.0)))
    lead_y = int(horizon + 75 + lead_scale * 115)
    lead_x = int(vp_x + curve * 0.22)
    car_w = int(115 * lead_scale)
    car_h = int(68 * lead_scale)
    draw.rounded_rectangle(
      [lead_x - car_w // 2, lead_y - car_h, lead_x + car_w // 2, lead_y],
      radius=max(6, int(10 * lead_scale)),
      fill=(62, 72, 86),
      outline=(115, 130, 150),
      width=2,
    )
    # Tail lights
    tl_w = max(8, int(22 * lead_scale))
    tl_h = max(4, int(9 * lead_scale))
    draw.rectangle(
      [lead_x - car_w // 2 + 8, lead_y - car_h // 2, lead_x - car_w // 2 + 8 + tl_w, lead_y - car_h // 2 + tl_h],
      fill=(235, 62, 62),
    )
    draw.rectangle(
      [lead_x + car_w // 2 - 8 - tl_w, lead_y - car_h // 2, lead_x + car_w // 2 - 8, lead_y - car_h // 2 + tl_h],
      fill=(235, 62, 62),
    )

    # Build projected 2D lane / path points in 1920x1080 coordinates
    left_lane = []
    right_lane = []
    path_left = []
    path_right = []
    for step in range(14):
      u = step / 13.0
      p = u * u
      yy = int(horizon + 24 + p * (h - horizon - 24))
      cx = vp_x + curve * (1.0 - p) * 0.25
      half_lane = 38 + p * 490
      half_path = 24 + p * 310
      left_lane.append((int(cx - half_lane), yy))
      right_lane.append((int(cx + half_lane), yy))
      path_left.append((int(cx - half_path), yy))
      path_right.append((int(cx + half_path), yy))

    alert_text = ""
    alert_level = "none"
    if int(t) % 18 >= 15:
      alert_text = "保持注意 · 仅限停车预览"
      alert_level = "info"

    telemetry = {
      "speedKph": round(speed_kph, 1),
      "setSpeedKph": set_speed_kph,
      "engaged": engaged,
      "latActive": True,
      "longActive": True,
      "leadDistM": round(lead_dist, 1),
      "leadPoint": (lead_x, lead_y),
      "leftLane": left_lane,
      "rightLane": right_lane,
      "pathPoly": path_left + list(reversed(path_right)),
      "alertText": alert_text,
      "alertLevel": alert_level,
      "roadName": "京沪高速 G2 (模拟源)",
      "cameraMode": "narrow",
      "gpsValid": True,
      "lat": round(31.2304 + t * 0.00012, 5),
      "lon": round(121.4737 + t * 0.00008, 5),
      "navSummary": "前方 1.8 km 靠右驶入出口",
    }

    return FramePacket(
      rgb=np.asarray(img, dtype=np.uint8),
      timestamp=now,
      frame_id=self._frame_id,
      source_name=self.name,
      already_composited=False,
      telemetry=telemetry,
    )


def map_telemetry(snap: dict[str, Any]) -> dict[str, Any]:
  gps = snap.get("gps") or {}
  lat, lon = gps.get("lat"), gps.get("lon")
  return {"gpsValid": lat is not None and lon is not None, "lat": lat, "lon": lon}


def adapt_carrot_state(
  snap: dict[str, Any],
  model_snap: dict[str, Any],
  out_w: int = OUTPUT_WIDTH,
  out_h: int = OUTPUT_HEIGHT,
) -> dict[str, Any]:
  """Convert carrot_web VisionStateStore snapshot() + model_snapshot() to compositor telemetry.

  Keeps exact calibration & camera-pixel projection from openpilot's state.py.
  """
  frame_info = model_snap.get("frame") or {}
  src_w = float(frame_info.get("w") or out_w)
  src_h = float(frame_info.get("h") or out_h)
  sx = out_w / src_w if src_w > 0 else 1.0
  sy = out_h / src_h if src_h > 0 else 1.0

  def _scale_pts(pts: Any) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    if not pts:
      return out
    for p in pts:
      if isinstance(p, (list, tuple)) and len(p) >= 2:
        out.append((int(round(float(p[0]) * sx)), int(round(float(p[1]) * sy))))
    return out

  def _band_poly(band: dict[str, Any]) -> list[tuple[int, int]]:
    left = _scale_pts(band.get("left"))
    right = _scale_pts(band.get("right"))
    if len(left) >= 2 and len(right) >= 2:
      return left + list(reversed(right))
    return []

  path_poly = _band_poly(model_snap.get("path") or {})

  lane_polys: list[tuple[float, list[tuple[int, int]]]] = []
  for lane in model_snap.get("laneLines") or ():
    prob = float(lane.get("prob", 0.0) or 0.0)
    poly = _band_poly(lane)
    if poly and prob >= 0.15:
      lane_polys.append((prob, poly))

  edge_polys: list[tuple[float, list[tuple[int, int]]]] = []
  for edge in model_snap.get("roadEdges") or ():
    std = float(edge.get("std", 1.0) or 1.0)
    poly = _band_poly(edge)
    if poly:
      edge_polys.append((std, poly))

  leads = model_snap.get("leads") or []
  lead_dist = None
  lead_pt = None
  if leads:
    first_lead = leads[0]
    lead_dist = float(first_lead.get("dRel", 0.0) or 0.0)
    pt = first_lead.get("point")
    if isinstance(pt, (list, tuple)) and len(pt) >= 2:
      lead_pt = (int(round(float(pt[0]) * sx)), int(round(float(pt[1]) * sy)))

  hud = snap.get("hud") or {}
  alert_obj = hud.get("alert") if isinstance(hud.get("alert"), dict) else {}
  raw_alert = str(snap.get("alert") or alert_obj.get("text1") or "").strip()
  alert_size = str(alert_obj.get("size") or "").lower()
  # Suppress benign standby/idle banners (e.g. "openpilot Unavailable") so a huge blue box
  # doesn't sit in the middle of the Car TV screen; keep real driving warnings.
  raw_low = raw_alert.lower()
  if not raw_alert or alert_size in ("none", "") or "openpilot unavailable" in raw_low or "dashcam" in raw_low:
    alert_text = ""
  else:
    alert_text = raw_alert

  raw_cruise = float(snap.get("vCruiseKph", 0.0) or 0.0)
  # Filter Openpilot's V_CRUISE_UNSET sentinel (255 or 255 * 3.6 = 918 km/h)
  set_speed_kph = 0 if (raw_cruise <= 0.5 or raw_cruise >= 250.0) else int(round(raw_cruise))

  return {
    "speedKph": float(snap.get("vEgoKph", 0.0) or 0.0),
    "setSpeedKph": set_speed_kph,
    "engaged": bool(snap.get("enabled", False)),
    "latActive": bool(model_snap.get("lateralActive", snap.get("active", False))),
    "longActive": bool(model_snap.get("longControl", snap.get("enabled", False))),
    "leadDistM": lead_dist,
    "leadPoint": lead_pt,
    "pathPoly": path_poly,
    "lanePolys": lane_polys,
    "edgePolys": edge_polys,
    "alertText": alert_text,
    "alertLevel": "warn" if alert_text else "none",
    "roadName": str(hud.get("roadName") or "BYD Orin X"),
    "cameraMode": str(snap.get("cameraMode") or "narrow"),
    **map_telemetry(snap),
    "navSummary": "已连接域控实时状态",
  }


def camera_rgb(data, width, height, stride):
  """Read both native NV12 planes synchronously before VisionIPC reuses them."""
  import cv2
  from openpilot.sunnypilot.carrot_web import mjpeg
  raw = np.frombuffer(data, dtype=np.uint8)
  rows = mjpeg._align(height, 32)
  if raw.size < stride * (rows + mjpeg._align(height // 2, 16)) or stride < width:
    stride, rows = width, height
  if hasattr(cv2, "cvtColorTwoPlane") and not (width % 2 or height % 2):
    try:
      y = np.ndarray((height, width), np.uint8, raw, strides=(stride, 1))
      uv = np.ndarray((height//2, width//2, 2), np.uint8, raw, offset=stride*rows, strides=(stride, 2, 1))
      return cv2.cvtColorTwoPlane(y, uv, cv2.COLOR_YUV2RGB_NV12)
    except (cv2.error, ValueError, TypeError):
      pass
  return cv2.cvtColor(mjpeg._nv12_to_bgr(data, width, height, stride), cv2.COLOR_BGR2RGB)


class VisionIpcSource(BaseFrameSource):
  """Orin X production source: reads native NV12 from camerad VisionIPC + carrot_web state."""

  name = "visionipc"

  def __init__(self) -> None:
    self._narrow_client = None
    self._wide_client = None
    from .ar_turn import Guidance
    self._store = None
    self._guidance = Guidance()
    self._nav_error_at = 0.0

  def open(self) -> None:
    from openpilot.cereal.visionipc import VisionStreamType
    from msgq.visionipc import VisionIpcClient

    narrow = VisionIpcClient("camerad", VisionStreamType.VISION_STREAM_NARROW_ROAD, True)
    if narrow.connect(False):
      self._narrow_client = narrow
    wide = VisionIpcClient("camerad", VisionStreamType.VISION_STREAM_WIDE_ROAD, True)
    if wide.connect(False):
      self._wide_client = wide

    if self._narrow_client is None and self._wide_client is None:
      raise RuntimeError("camerad VisionIPC unavailable")

  def close(self) -> None:
    if self._store is not None:
      try:
        self._store.stop()
      except Exception:
        pass
      self._store = None
    self._narrow_client = None
    self._wide_client = None

  def read(self, timeout_s: float = 0.2) -> FramePacket | None:
    from openpilot.sunnypilot.carrot_web import state as cw_state

    if self._store is None:
      self._store = cw_state.VisionStateStore()
      self._store.start()
    timeout_ms = max(20, int(timeout_s * 1000))
    want_wide = cw_state.want_wide_camera()
    client = self._wide_client if (want_wide and self._wide_client is not None) else (self._narrow_client or self._wide_client)
    if client is None:
      return None

    buf = client.recv(timeout_ms)
    if buf is None:
      fallback = self._narrow_client if client is self._wide_client else self._wide_client
      if fallback is not None:
        buf = fallback.recv(timeout_ms)
        if buf is not None:
          client = fallback
    if buf is None:
      return None

    cw_state.set_actual_camera_wide(client is self._wide_client)
    width, height, stride = int(client.width), int(client.height), int(client.stride)
    if getattr(self, "gpu_input", False):
      # The GPU worker consumes the buffer synchronously before the next recv.
      self._buffer = buf
      rgb = np.frombuffer(buf.data, dtype=np.uint8)
      if (width, height, stride, rgb.size) != (1920, 1080, 1920, 3110400):
        raise ValueError("Unsupported camera layout for direct GPU input")
    else:
      rgb = camera_rgb(buf.data, width, height, stride)
    # Preserve native camera pixels. The compositor applies one shared crop to
    # the image and all projections, instead of stretching to 8:3 first.
    frame_id = int(client.frame_id)
    timestamp = client.timestamp_sof / 1e9
    if not 0 <= time.monotonic() - timestamp < 60:
      timestamp = time.monotonic()
    snap = self._store.snapshot() if self._store is not None else {}
    model_snap = self._store.model_snapshot() if self._store is not None else {}
    mode = "wide" if client is self._wide_client else "narrow"
    geometry = model_snap.get("frame") if model_snap.get("cameraMode")==mode else None
    if (not model_snap.get("ok") or model_snap.get("cameraMode") != mode or
        abs(frame_id - model_snap.get("frameId", -100)) > 2):
      model_snap = {}
    # The shared HUD consumes original camera geometry. Only the CPU
    # fallback needs scaled integer polygons and legacy text fields.
    telemetry = (map_telemetry(snap) if getattr(self, "gpu_input", False)
                 else adapt_carrot_state(snap, model_snap, width, height))
    try:
      gps = snap.get("gps") or {}
      telemetry["arTurn"] = self._guidance.read(self._store, gps, model_snap, frame_id, mode)
      telemetry["arRoute"] = self._guidance.route(gps, model_snap, frame_id, mode)
    except Exception:
      if time.monotonic() - self._nav_error_at > 30:
        self._nav_error_at = time.monotonic()
        log.exception("Car TV turn overlay unavailable")
    if getattr(self, "gpu_input", False):
      telemetry["_hudState"] = snap
      telemetry["_hudModel"] = dict(model_snap or {"ok":False,"frame":geometry}, arTurn=telemetry.get("arTurn"), arRoute=telemetry.get("arRoute"))
    telemetry["modelFrameId"] = model_snap.get("frameId")
    telemetry["cameraMode"] = mode

    return FramePacket(
      rgb=rgb,
      timestamp=timestamp,
      frame_id=frame_id,
      source_name=self.name,
      already_composited=False,
      telemetry=telemetry,
    )


class X11CaptureSource(BaseFrameSource):
  """Optional Orin source: captures already-rendered raylib OP UI from DISPLAY=:99."""

  name = "x11"

  def __init__(self, display: str | None = None) -> None:
    self._display = display or os.environ.get("DISPLAY", ":99")
    self._container = None
    self._frame_id = 0

  def open(self) -> None:
    import av
    self._container = av.open(
      self._display,
      format="x11grab",
      options={"framerate": "20", "video_size": f"{OUTPUT_WIDTH}x{OUTPUT_HEIGHT}"},
    )

  def close(self) -> None:
    if self._container is not None:
      try:
        self._container.close()
      except Exception:
        pass
      self._container = None

  def read(self, timeout_s: float = 0.2) -> FramePacket | None:
    if self._container is None:
      return None
    for frame in self._container.decode(video=0):
      self._frame_id += 1
      return FramePacket(
        rgb=frame.to_ndarray(format="rgb24"),
        timestamp=time.monotonic(),
        frame_id=self._frame_id,
        source_name=self.name,
        already_composited=True,
        telemetry={"roadName": f"DISPLAY={self._display}", "engaged": True},
      )
    return None


def create_source(preferred: str = "auto") -> BaseFrameSource:
  """Select the requested frame source, falling back cleanly to MockRoadSource on PC."""
  pref = (preferred or "auto").lower()
  if pref == "mock":
    src = MockRoadSource()
    src.open()
    return src

  if pref in ("auto", "visionipc"):
    src = VisionIpcSource()
    try:
      src.open()
      log.info("using Orin VisionIPC frame source")
      return src
    except Exception:
      src.close()
      if pref == "visionipc":
        # A production channel must never silently show synthetic traffic.
        raise

  if pref == "x11":
    try:
      src = X11CaptureSource()
      src.open()
      log.info("using X11 capture frame source")
      return src
    except Exception as exc:
      log.warning("X11 capture unavailable (%s), falling back to mock source", exc)

  src = MockRoadSource()
  src.open()
  log.info("using MockRoadSource (1920x1080) for local development/testing")
  return src
