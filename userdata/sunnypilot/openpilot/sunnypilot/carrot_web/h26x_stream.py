"""1920x1080 low-latency H.264 / H.265 fragmented-MP4 streamer for carrot_web.

Reads native NV12 frames from camerad VisionIPC (with the same speed-based
wide/narrow auto-switching as mjpeg.py) and encodes them via PyAV/FFmpeg:
- Prefers NVIDIA hardware NVENC / V4L2 encoder when available on Orin.
- Automatically falls back to ultrafast/zerolatency libx264 / libx265.
- Streams fragmented MP4 (fMP4) over HTTP/1.1 chunked transfer so browsers
  play natively via MSE (<video> + MediaSource) at ~150-250ms latency and
  2-3 Mbps (10x less bandwidth than 1080p MJPEG).
"""
from __future__ import annotations

from fractions import Fraction
import io
import json
import logging
import os
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .config import CARROT_STATE_DIR
from . import mjpeg as _mjpeg
from . import state as _state

log = logging.getLogger("carrot_web")

STREAM_CONFIG_PATH = os.path.join(CARROT_STATE_DIR, "stream_config.json")
VALID_MODES = ("h264", "hevc", "webrtc", "mjpeg")
DEFAULT_MODE = "h264"
DEFAULT_BITRATE_KBPS = 3000
MIN_BITRATE_KBPS = 500
MAX_BITRATE_KBPS = 12000
STREAM_FPS = 20

_encoder_cache: dict[str, dict[str, Any]] | None = None


def load_stream_config() -> dict[str, Any]:
  cfg = {"mode": DEFAULT_MODE, "bitrateKbps": DEFAULT_BITRATE_KBPS}
  try:
    if os.path.isfile(STREAM_CONFIG_PATH):
      with open(STREAM_CONFIG_PATH, encoding="utf-8") as f:
        raw = json.load(f)
      if isinstance(raw, dict):
        m = str(raw.get("mode", DEFAULT_MODE)).lower()
        if m in VALID_MODES:
          cfg["mode"] = m
        br = int(raw.get("bitrateKbps", DEFAULT_BITRATE_KBPS))
        cfg["bitrateKbps"] = max(MIN_BITRATE_KBPS, min(MAX_BITRATE_KBPS, br))
  except Exception:
    pass
  return cfg


def save_stream_config(updates: dict[str, Any]) -> dict[str, Any]:
  cfg = load_stream_config()
  if "mode" in updates:
    m = str(updates["mode"]).lower().strip()
    if m in VALID_MODES:
      cfg["mode"] = m
  if "bitrateKbps" in updates:
    try:
      br = int(float(updates["bitrateKbps"]))
      cfg["bitrateKbps"] = max(MIN_BITRATE_KBPS, min(MAX_BITRATE_KBPS, br))
    except (TypeError, ValueError):
      pass
  try:
    os.makedirs(os.path.dirname(STREAM_CONFIG_PATH), exist_ok=True)
    tmp = STREAM_CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
      json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STREAM_CONFIG_PATH)
  except Exception:
    log.exception("failed to save stream_config.json")
  return cfg


def _pick_encoder(codec_family: str) -> tuple[str | None, bool]:
  """Return (encoder_name, is_hardware) for 'h264' or 'hevc'."""
  try:
    import av
  except Exception:
    return None, False

  avail = av.codecs_available
  if codec_family == "hevc":
    candidates = (("hevc_nvenc", True), ("hevc_v4l2m2m", True), ("libx265", False))
  else:
    candidates = (("h264_nvenc", True), ("h264_v4l2m2m", True), ("libx264", False))

  for name, is_hw in candidates:
    if name not in avail:
      continue
    # Verify encoder can actually open (e.g. nvenc may be listed in FFmpeg build without driver)
    try:
      ctx = av.CodecContext.create(name, "w")
      ctx.width = 640
      ctx.height = 360
      ctx.pix_fmt = "nv12" if is_hw else "yuv420p"
      ctx.time_base = Fraction(1, STREAM_FPS)
      ctx.open()
      return name, is_hw
    except Exception:
      continue
  return None, False


def probe_encoders() -> dict[str, dict[str, Any]]:
  global _encoder_cache
  if _encoder_cache is not None:
    return _encoder_cache
  res: dict[str, dict[str, Any]] = {}
  for fam in ("h264", "hevc"):
    enc, is_hw = _pick_encoder(fam)
    res[fam] = {
      "available": enc is not None,
      "encoder": enc or "",
      "hardware": is_hw,
    }
  _encoder_cache = res
  return res


def _extract_nv12(data: memoryview, width: int, height: int, stride: int):
  import numpy as np
  y_height = _mjpeg._align(height, 32)
  uv_height = _mjpeg._align(height // 2, 16)
  padded_size = stride * (y_height + uv_height)
  packed_size = width * height * 3 // 2
  raw = np.frombuffer(data, dtype=np.uint8)
  if raw.size >= padded_size and stride >= width:
    nv12 = np.empty((height * 3 // 2, width), dtype=np.uint8)
    y_plane = raw[: stride * y_height].reshape(y_height, stride)
    uv_plane = raw[stride * y_height: stride * (y_height + uv_height)].reshape(uv_height, stride)
    nv12[:height] = y_plane[:height, :width]
    nv12[height:] = uv_plane[: height // 2, :width]
    return nv12
  if raw.size >= packed_size:
    return raw[:packed_size].reshape(height * 3 // 2, width)
  raise ValueError(f"frame too short: {raw.size} bytes")


class _ChunkedHttpSink(io.RawIOBase):
  """Non-seekable RawIOBase sink that writes each fMP4 muxer buffer as an HTTP/1.1 chunk."""

  def __init__(self, wfile: Any):
    super().__init__()
    self._wfile = wfile
    self.broken = False

  def writable(self) -> bool:
    return True

  def readable(self) -> bool:
    return False

  def seekable(self) -> bool:
    return False

  def write(self, data: bytes | bytearray | memoryview) -> int:
    if self.closed or self.broken or not data:
      return 0
    chunk = bytes(data)
    try:
      self._wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
      self._wfile.write(chunk)
      self._wfile.write(b"\r\n")
      self._wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
      self.broken = True
      raise
    return len(chunk)

  def flush(self) -> None:
    if not self.closed and not self.broken:
      try:
        self._wfile.flush()
      except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        self.broken = True


def _encoder_options(enc_name: str, is_hw: bool) -> dict[str, str]:
  if enc_name == "libx264":
    return {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline", "threads": "4"}
  if enc_name == "libx265":
    return {
      "preset": "ultrafast",
      "tune": "zerolatency",
      "x265-params": f"keyint={STREAM_FPS}:min-keyint={STREAM_FPS}:bframes=0:scenecut=0:repeat-headers=1",
    }
  if is_hw and "nvenc" in enc_name:
    return {"preset": "p1", "tune": "ull", "zerolatency": "1"}
  return {}


def stream_fmp4(handler: Any, stop_event: Any) -> None:
  """Serve a live 1920x1080 fragmented MP4 stream (H.264 or H.265) over chunked HTTP/1.1."""
  try:
    import av
  except Exception as e:
    handler._send_json(503, {"error": "pyav_unavailable", "message": f"PyAV unavailable: {e}"})
    return

  query = parse_qs(urlsplit(getattr(handler, "path", "")).query)
  cfg = load_stream_config()
  codec_family = (query.get("codec", [cfg["mode"]])[0] or "h264").lower()
  if codec_family not in ("h264", "hevc"):
    codec_family = "h264"
  try:
    bitrate_kbps = int(query.get("bitrate", [cfg["bitrateKbps"]])[0])
  except (TypeError, ValueError):
    bitrate_kbps = cfg["bitrateKbps"]
  bitrate_kbps = max(MIN_BITRATE_KBPS, min(MAX_BITRATE_KBPS, bitrate_kbps))

  info = probe_encoders().get(codec_family, {})
  enc_name = info.get("encoder")
  is_hw = bool(info.get("hardware"))
  if not enc_name:
    handler._send_json(503, {"error": "encoder_unavailable", "message": f"No {codec_family} encoder available"})
    return

  narrow_client = None
  wide_client = None
  for _ in range(_mjpeg.CONNECT_RETRIES):
    if narrow_client is None:
      narrow_client = _mjpeg._open_stream("VISION_STREAM_NARROW_ROAD")
    if wide_client is None:
      wide_client = _mjpeg._open_stream("VISION_STREAM_WIDE_ROAD")
    if narrow_client is not None or wide_client is not None:
      break
    time.sleep(_mjpeg.CONNECT_RETRY_INTERVAL)

  if wide_client is None and narrow_client is None:
    handler._send_json(503, {"error": "camerad_unavailable", "message": "Camera stream unavailable"})
    return

  want_wide = _state.want_wide_camera()
  active_wide = False
  first = None
  if want_wide and wide_client is not None:
    first = _mjpeg._wait_first_frame(wide_client, min(_mjpeg.FIRST_FRAME_TIMEOUT_MS, 500))
    if first is not None:
      active_wide = True
  if first is None and narrow_client is not None:
    first = _mjpeg._wait_first_frame(narrow_client, _mjpeg.FIRST_FRAME_TIMEOUT_MS)
    if first is not None:
      active_wide = False
  if first is None and wide_client is not None:
    first = _mjpeg._wait_first_frame(wide_client, _mjpeg.FIRST_FRAME_TIMEOUT_MS)
    if first is not None:
      active_wide = True
  if first is None:
    handler._send_json(503, {"error": "camera_not_streaming", "message": "Camera frame timeout"})
    return

  _state.set_actual_camera_wide(active_wide)
  active_client = wide_client if active_wide else narrow_client
  width = int(active_client.width) & ~1
  height = int(active_client.height) & ~1

  first_id = int(active_client.frame_id)
  handler.close_connection = True
  handler.send_response_only(200)
  handler.send_header("X-Vision-First-Id", str(first_id))
  handler.send_header("X-Vision-Fps", str(STREAM_FPS))
  handler.send_header("Content-Type", "video/mp4")
  handler.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
  handler.send_header("Pragma", "no-cache")
  handler.send_header("Transfer-Encoding", "chunked")
  handler.send_header("Connection", "close")
  handler.send_header("X-Stream-Encoder", f"{enc_name}({'hw' if is_hw else 'sw'})")
  handler.end_headers()

  sink = _ChunkedHttpSink(handler.wfile)
  container = None
  try:
    container = av.open(
      sink,
      mode="w",
      format="mp4",
      options={
        "movflags": "frag_every_frame+empty_moov+default_base_moof",
        "flush_packets": "1",
      },
    )
    stream = container.add_stream(enc_name, rate=STREAM_FPS)
    stream.width = width
    stream.height = height
    stream.pix_fmt = "nv12" if is_hw else "yuv420p"
    stream.bit_rate = bitrate_kbps * 1000
    stream.codec_context.max_b_frames = 0
    stream.gop_size = STREAM_FPS  # 1s keyframe interval for fast join & low latency
    stream.time_base = Fraction(1, STREAM_FPS)
    if codec_family == "hevc":
      try:
        stream.codec_context.codec_tag = "hvc1"
      except Exception:
        pass

    opts = _encoder_options(enc_name, is_hw)
    if opts:
      stream.options = opts

    log.info("fMP4 stream started: %dx%d %s (%s) %d kbps", width, height, enc_name, "hw" if is_hw else "sw", bitrate_kbps)

    last_id = first_id - 1
    last_frame = time.monotonic()
    wide_retry_at = 0.0
    wide_misses = 0
    pending = [first]

    while not stop_event.is_set() and not sink.broken:
      if pending:
        buf = pending.pop()
      else:
        want_wide = _state.want_wide_camera()
        if not want_wide:
          wide_misses = 0
        buf = None
        if want_wide and wide_client is not None and time.monotonic() >= wide_retry_at:
          buf = wide_client.recv(_mjpeg.RECV_TIMEOUT_MS)
          if buf is not None:
            wide_misses = 0
            active_wide = True
            active_client = wide_client
          else:
            wide_misses += 1
            if wide_misses >= _mjpeg.WIDE_FALLBACK_MISSES:
              wide_misses = 0
              wide_retry_at = time.monotonic() + 2.0
              if narrow_client is not None:
                buf = narrow_client.recv(_mjpeg.RECV_TIMEOUT_MS)
                if buf is not None:
                  active_wide = False
                  active_client = narrow_client
        elif narrow_client is not None:
          buf = narrow_client.recv(_mjpeg.RECV_TIMEOUT_MS)
          if buf is not None:
            active_wide = False
            active_client = narrow_client
        elif wide_client is not None:
          buf = wide_client.recv(_mjpeg.RECV_TIMEOUT_MS)
          if buf is not None:
            active_wide = True
            active_client = wide_client

      if buf is None:
        if _mjpeg.STALL_TIMEOUT_MS and (time.monotonic() - last_frame) * 1000 > _mjpeg.STALL_TIMEOUT_MS:
          log.warning("fMP4 stream stalled: no camera frame for %d ms", _mjpeg.STALL_TIMEOUT_MS)
          break
        continue

      _state.set_actual_camera_wide(active_wide)
      now = time.monotonic()
      last_frame = now
      _mjpeg._last_frame_ts = now
      # opbridge already assigns a shared 20 Hz sequence to the two cameras.
      # Camera intervals alternate between 33 and 67 ms. Never throttle by arrival time.
      fid = int(active_client.frame_id)
      if fid < last_id - STREAM_FPS or fid > last_id + 2 * STREAM_FPS:
        log.warning("Camera clock discontinuity, closing video stream")
        break
      if fid <= last_id:
        continue
      last_id = fid

      src_w = int(active_client.width)
      src_h = int(active_client.height)
      src_stride = int(active_client.stride)
      nv12 = _extract_nv12(buf.data, src_w, src_h, src_stride)
      frame = av.VideoFrame.from_ndarray(nv12, format="nv12")
      if stream.pix_fmt != "nv12" or src_w != width or src_h != height:
        frame = frame.reformat(width=width, height=height, format=stream.pix_fmt)
      frame.pts = fid - first_id
      frame.time_base = Fraction(1, STREAM_FPS)

      for packet in stream.encode(frame):
        container.mux(packet)
  except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
    pass
  except Exception:
    log.exception("fMP4 stream stopped with error")
  finally:
    if container is not None and not sink.broken:
      try:
        container.close()
      except Exception:
        pass
    if not sink.closed and not sink.broken:
      try:
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
      except Exception:
        pass
    sink.close()
    log.info("fMP4 client detached")
