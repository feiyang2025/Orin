"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
"""HTTP MJPEG fallback for the sunnypilot Vision page.

WebRTC is the primary transport, but some embedded/desktop browsers (the
OpenCode Review pane is one) refuse to gather any ICE candidates, so a peer
connection can never come up. In that case the page falls back to this
multipart JPEG stream, which is fed straight from the same C++ camera
VisionIPC buffer that feeds the H.264 encoder.

No encoder or webrtcd process is required here: only ``camerad`` has to be
publishing the narrow-road stream.
"""

import logging
import os
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("carrot_web")

BOUNDARY = b"frame"
# Fallback width for clients that do not report one. The Vision page asks for
# the width its window actually draws the picture at (see vision.js), so a large
# desktop or a high-DPI phone is not stuck on this smaller preview. Override with
# CARROT_MJPEG_WIDTH=0 to keep the native size.
OUT_WIDTH = int(os.getenv("CARROT_MJPEG_WIDTH", "1280"))
JPEG_QUALITY = int(os.getenv("CARROT_MJPEG_QUALITY", "88"))
MAX_FPS = float(os.getenv("CARROT_MJPEG_FPS", "30"))
# How long to wait for the camera before giving up on an individual client.
CONNECT_RETRIES = int(os.getenv("CARROT_MJPEG_CONNECT_RETRIES", "20"))
CONNECT_RETRY_INTERVAL = 0.1
# A VisionIPC buffer set survives its producer, so connecting is not proof that
# frames are flowing: attaching to a dead camerad would freeze the page on one
# frame and still report the stream as live.  Hold the client until a real frame
# arrives, and drop the stream again if frames stop.
FIRST_FRAME_TIMEOUT_MS = int(float(os.getenv("CARROT_MJPEG_FIRST_FRAME_TIMEOUT", "2.0")) * 1000)
STALL_TIMEOUT_MS = int(float(os.getenv("CARROT_MJPEG_STALL_TIMEOUT", "5.0")) * 1000)
RECV_TIMEOUT_MS = 100
WIDE_FALLBACK_MISSES = int(os.getenv("CARROT_WIDE_FALLBACK_MISSES", "5"))
# When the newest frame was handed to a client.  A browser cannot notice that a
# multipart stream went quiet: no event fires when the body stops arriving, so a
# dead camera would just freeze the picture.  The page reads this back through
# /api/health to keep its own "live" badge honest.
_last_frame_ts = 0.0


def camera_age() -> float | None:
  """Seconds since the last camera frame was sent, or None if none ever was."""
  return None if _last_frame_ts == 0.0 else time.monotonic() - _last_frame_ts


def _align(value: int, alignment: int) -> int:
  return (value + alignment - 1) // alignment * alignment


def _open_stream(stream_name: str) -> Any:
  """Connect a VisionIPC client to a named camerad stream."""
  from openpilot.cereal.visionipc import VisionStreamType
  from msgq.visionipc import VisionIpcClient

  stype = getattr(VisionStreamType, stream_name)
  client = VisionIpcClient("camerad", stype, True)
  try:
    if client.connect(False):
      return client
  except Exception:
    log.exception("failed to connect to camerad VisionIPC (%s)", stream_name)
  return None


def _open_client() -> Any:
  """Connect a VisionIPC client to camerad's narrow-road stream (legacy helper)."""
  return _open_stream("VISION_STREAM_NARROW_ROAD")


def _nv12_to_bgr(data: memoryview, width: int, height: int, stride: int):
  import numpy as np
  import cv2

  # camerad publishes the Venus-padded layout: Y rows are `stride` apart and
  # the UV plane starts at stride * align(height, 32). Accept a tightly packed
  # buffer too, so this also works with a producer that does not pad.
  y_height = _align(height, 32)
  uv_height = _align(height // 2, 16)
  padded_size = stride * (y_height + uv_height)
  packed_size = width * height * 3 // 2

  raw = np.frombuffer(data, dtype=np.uint8)
  if raw.size >= padded_size and stride >= width:
    nv12 = np.empty((height * 3 // 2, width), dtype=np.uint8)
    y_plane = raw[: stride * y_height].reshape(y_height, stride)
    uv_plane = raw[stride * y_height: stride * (y_height + uv_height)].reshape(uv_height, stride)
    nv12[:height] = y_plane[:height, :width]
    nv12[height:] = uv_plane[: height // 2, :width]
  elif raw.size >= packed_size:
    nv12 = raw[:packed_size].reshape(height * 3 // 2, width)
  else:
    raise ValueError(f"frame too short: {raw.size} bytes, need {packed_size}+")

  return cv2.cvtColor(nv12, cv2.COLOR_YUV2BGR_NV12)


def _encode_jpeg(data: memoryview, width: int, height: int, stride: int, out_width: int) -> bytes | None:
  import cv2

  bgr = _nv12_to_bgr(data, width, height, stride)
  if out_width and out_width < bgr.shape[1]:
    out_height = max(2, round(bgr.shape[0] * out_width / bgr.shape[1]))
    out_height += out_height & 1
    bgr = cv2.resize(bgr, (out_width, out_height), interpolation=cv2.INTER_AREA)
  ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
  return buf.tobytes() if ok else None


def _wait_first_frame(client: Any, timeout_ms: int) -> Any:
  """Return the first fresh frame, or None if the producer publishes nothing."""
  deadline = time.monotonic() + timeout_ms / 1000.0
  while time.monotonic() < deadline:
    buf = client.recv(RECV_TIMEOUT_MS)
    if buf is not None:
      return buf
  return None


def _requested_width(handler: Any, source_width: int) -> int:
  """Encode width for this client, or 0 to keep the camera's native size."""
  requested = OUT_WIDTH
  try:
    query = parse_qs(urlsplit(getattr(handler, "path", "")).query)
    value = query.get("width", [None])[0]
    if value is not None:
      requested = int(value)
  except (TypeError, ValueError):
    requested = OUT_WIDTH
  if requested <= 0 or requested >= source_width:
    return 0
  return max(960, requested)


def _write_part(wfile: Any, jpeg: bytes) -> None:
  wfile.write(b"--" + BOUNDARY + b"\r\n")
  wfile.write(b"Content-Type: image/jpeg\r\n")
  wfile.write(b"Content-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n")
  wfile.write(jpeg)
  wfile.write(b"\r\n")
  wfile.flush()


def serve(handler: Any) -> None:
  """Stream multipart JPEG frames to an HTTP handler's client with speed-based wide/narrow auto-switching."""
  global _last_frame_ts
  from openpilot.sunnypilot.carrot_web import state as cw_state

  handler.close_connection = True
  head_only = handler.command == "HEAD"

  narrow_client = None
  wide_client = None
  for _ in range(CONNECT_RETRIES):
    if narrow_client is None:
      narrow_client = _open_stream("VISION_STREAM_NARROW_ROAD")
    if wide_client is None:
      wide_client = _open_stream("VISION_STREAM_WIDE_ROAD")
    if narrow_client is not None or wide_client is not None:
      break
    time.sleep(CONNECT_RETRY_INTERVAL)

  if narrow_client is None and wide_client is None and not head_only:
    handler._send_json(503, {"error": "camerad_unavailable",
                             "message": "the device camera is not publishing frames"})
    return

  want_wide = cw_state.want_wide_camera()
  active_wide = False
  first = None
  if want_wide and wide_client is not None:
    first = _wait_first_frame(wide_client, min(FIRST_FRAME_TIMEOUT_MS, 500))
    if first is not None:
      active_wide = True
  if first is None and narrow_client is not None:
    first = _wait_first_frame(narrow_client, FIRST_FRAME_TIMEOUT_MS)
    if first is not None:
      active_wide = False
  if first is None and wide_client is not None:
    first = _wait_first_frame(wide_client, FIRST_FRAME_TIMEOUT_MS)
    if first is not None:
      active_wide = True

  if first is None and not head_only:
    handler._send_json(503, {"error": "camera_not_streaming",
                             "message": "the device camera is not publishing frames"})
    return

  cw_state.set_actual_camera_wide(active_wide)

  handler.send_response_only(200)
  handler.send_header("Content-Type", "multipart/x-mixed-replace; boundary=" + BOUNDARY.decode())
  handler.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
  handler.send_header("Pragma", "no-cache")
  handler.send_header("Connection", "close")
  handler.end_headers()

  if head_only:
    return

  wfile = handler.wfile
  active_client = wide_client if active_wide else narrow_client
  out_width = _requested_width(handler, int(active_client.width))
  log.info("MJPEG client attached (initial=%s, %dx%d, out width %s)",
           "wide" if active_wide else "narrow", int(active_client.width), int(active_client.height), out_width or "native")

  min_interval = 1.0 / MAX_FPS if MAX_FPS > 0 else 0.0
  last_written = 0.0
  last_frame = time.monotonic()
  pending = [first]
  wide_retry_at = 0.0
  wide_misses = 0
  try:
    while True:
      want_wide = cw_state.want_wide_camera()
      if not want_wide:
        wide_misses = 0
      if pending:
        buf = pending.pop()
      else:
        buf = None
        if want_wide and wide_client is not None and time.monotonic() >= wide_retry_at:
          buf = wide_client.recv(RECV_TIMEOUT_MS)
          if buf is not None:
            wide_misses = 0
            active_wide = True
            active_client = wide_client
          else:
            wide_misses += 1
            if wide_misses >= WIDE_FALLBACK_MISSES:
              wide_misses = 0
              wide_retry_at = time.monotonic() + 2.0
              if narrow_client is not None:
                buf = narrow_client.recv(RECV_TIMEOUT_MS)
                if buf is not None:
                  active_wide = False
                  active_client = narrow_client
        elif narrow_client is not None:
          buf = narrow_client.recv(RECV_TIMEOUT_MS)
          if buf is not None:
            active_wide = False
            active_client = narrow_client
        elif wide_client is not None:
          buf = wide_client.recv(RECV_TIMEOUT_MS)
          if buf is not None:
            active_wide = True
            active_client = wide_client

      if buf is None:
        if STALL_TIMEOUT_MS and (time.monotonic() - last_frame) * 1000 > STALL_TIMEOUT_MS:
          log.warning("MJPEG stream stalled: no camera frame for %d ms", STALL_TIMEOUT_MS)
          break
        continue

      cw_state.set_actual_camera_wide(active_wide)
      now = time.monotonic()
      last_frame = now
      _last_frame_ts = now
      if min_interval and now - last_written < min_interval:
        continue

      try:
        jpeg = _encode_jpeg(buf.data, int(active_client.width), int(active_client.height), int(active_client.stride), out_width)
      except Exception:
        log.exception("failed to encode camera frame")
        continue
      if jpeg is None:
        continue

      _write_part(wfile, jpeg)
      last_written = now
  except (BrokenPipeError, ConnectionResetError):
    pass
  except Exception:
    log.exception("MJPEG stream ended")
  finally:
    log.info("MJPEG client detached")
