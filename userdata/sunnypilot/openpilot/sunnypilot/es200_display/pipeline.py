"""Single-encoder streaming pipeline for ES200 OP display.

Implements PRD rules:
- Single active encoder on demand (opening /settings never starts encoding).
- Latest-frame-only raw buffer (queue depth 1) so encoding never blocks OP.
- H.264: 1600x600, 20 fps, 3 Mbps default, no B frames, 1s GOP.
- Switching layout/ratio keeps resolution & encoder running seamlessly.
- Switching format/bitrate/source stops old encoder cleanly before starting a new one.
- Supports HLS (/live/index.m3u8 + /live/seg_N.ts), continuous MPEG-TS (/live/op.ts),
  fMP4 (/live/preview.mp4), and MJPEG (/live/preview.mjpg).
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from fractions import Fraction
import io
import logging
import queue
import threading
import time
from typing import Any

from PIL import Image

from .compositor import DisplayCompositor
from .config import (
  CANVASES,
  ENCODER_IDLE_TIMEOUT_S,
  HLS_SEGMENT_SECONDS,
  HLS_WINDOW_SEGMENTS,
  OUTPUT_FPS,
)
from .settings import DisplaySettingsStore
from .stream_log import StreamLog
from .sources import BaseFrameSource, FramePacket, create_source

log = logging.getLogger("es200_display")

_encoder_probe_cache: dict[str, Any] | None = None


def probe_h264_encoder() -> dict[str, Any]:
  """Probe available H.264 encoder: prefer NVENC/V4L2 hardware, fallback to libx264."""
  global _encoder_probe_cache
  if _encoder_probe_cache is not None:
    return dict(_encoder_probe_cache)

  import av
  avail = av.codecs_available
  candidates = (("h264_nvenc", True), ("h264_v4l2m2m", True), ("libx264", False))
  for name, is_hw in candidates:
    if name not in avail:
      continue
    try:
      ctx = av.CodecContext.create(name, "w")
      ctx.width = 640
      ctx.height = 360
      ctx.pix_fmt = "nv12" if is_hw else "yuv420p"
      ctx.time_base = Fraction(1, OUTPUT_FPS)
      ctx.open()
      close_fn = getattr(ctx, "close", None)
      if callable(close_fn):
        close_fn()
      _encoder_probe_cache = {"available": True, "encoder": name, "hardware": is_hw}
      return dict(_encoder_probe_cache)
    except Exception:
      continue

  _encoder_probe_cache = {"available": False, "encoder": "", "hardware": False}
  return dict(_encoder_probe_cache)


def _h264_options(enc_name: str, is_hw: bool, gop_frames: int) -> dict[str, str]:
  if enc_name == "libx264":
    return {
      "preset": "ultrafast",
      "tune": "zerolatency",
      "profile": "high",
      "bf": "0",
      "rc-lookahead": "0",
      "x264-params": f"keyint={gop_frames}:min-keyint={gop_frames}:scenecut=0:bframes=0:rc-lookahead=0:repeat-headers=1",
    }
  if is_hw and "nvenc" in enc_name:
    return {
      "preset": "p1",
      "tune": "ull",
      "zerolatency": "1",
      "bf": "0",
      "rc-lookahead": "0",
    }
  return {}


@dataclass
class HlsSegment:
  seq: int
  duration: float
  data: bytes
  created_at: float


class _MemorySink(io.RawIOBase):
  """Collects bytes written by a PyAV muxer into an in-memory buffer."""

  def __init__(self) -> None:
    super().__init__()
    self._buf = bytearray()

  def writable(self) -> bool:
    return True

  def readable(self) -> bool:
    return False

  def seekable(self) -> bool:
    return False

  def write(self, data: bytes | bytearray | memoryview) -> int:
    if not data:
      return 0
    self._buf.extend(data)
    return len(data)

  def take_bytes(self) -> bytes:
    out = bytes(self._buf)
    self._buf.clear()
    return out


class TimedTS(bytes):
  """An unmodified wire payload with a local acquisition timestamp."""
  captured: float


class _BroadcastHub:
  """Fan-out hub so multiple HTTP clients share one single encoder output."""

  def __init__(self, max_queue: int = 16, ts_log: StreamLog | None = None) -> None:
    self._lock = threading.Lock()
    self._ts_log = ts_log
    self._waiting = set()
    self._subs: set[queue.Queue[bytes | None]] = set()
    self._max_queue = max_queue
    self._init_chunk: bytes = b""

  def set_init_chunk(self, data: bytes) -> None:
    with self._lock:
      self._init_chunk = data

  def subscribe(self) -> tuple[queue.Queue[bytes | None], bytes]:
    q: queue.Queue[bytes | None] = queue.Queue(maxsize=self._max_queue)
    with self._lock:
      self._subs.add(q)
      if self._ts_log is not None:
        self._waiting.add(q)
      init_chunk = self._init_chunk
    return q, init_chunk

  def unsubscribe(self, q: queue.Queue[bytes | None]) -> bool:
    with self._lock:
      if q not in self._subs:
        return False
      self._subs.remove(q)
      self._waiting.discard(q)
      return not self._subs

  def publish(self, chunk: bytes, keyframe: bool = False) -> None:
    if not chunk:
      return
    with self._lock:
      if self._ts_log is not None:
        for q in self._subs:
          if q.full():
            # An arbitrary P frame is not a safe point to resume decoding.
            discarded = 0
            while True:
              try:
                q.get_nowait()
                discarded += 1
              except queue.Empty:
                break
            self._ts_log.count(queueResync=1, skippedChunks=discarded)
            self._waiting.add(q)
          if q in self._waiting:
            if not keyframe:
              self._ts_log.count(skippedChunks=1)
              continue
            self._waiting.discard(q)
          q.put_nowait(chunk)
        return
      subs = list(self._subs)
    for q in subs:
      try:
        q.put_nowait(chunk)
      except queue.Full:
        # Drop oldest unread chunk for a slow client rather than blocking encoder
        try:
          q.get_nowait()
          q.put_nowait(chunk)
        except Exception:
          pass

  def close_all(self) -> None:
    with self._lock:
      subs = list(self._subs)
      self._subs.clear()
      self._waiting.clear()
      self._init_chunk = b""
    for q in subs:
      try:
        q.put_nowait(None)
      except queue.Full:
        try:
          q.get_nowait()
          q.put_nowait(None)
        except Exception:
          pass

  def count(self) -> int:
    with self._lock:
      return len(self._subs)


def encoder_frame(rgb, pixel_format):
  """Borrow RGB only until conversion creates an independent encoder frame."""
  import av
  if hasattr(av.VideoFrame, "from_numpy_buffer") and rgb.flags.c_contiguous:
    try:
      return av.VideoFrame.from_numpy_buffer(rgb, format="rgb24").reformat(format=pixel_format)
    except (ValueError, TypeError, BufferError):
      pass
  return av.VideoFrame.from_ndarray(rgb, format="rgb24").reformat(format=pixel_format)


class DisplayPipeline:
  """Manages single-frame capture, 1080p compositing, and one active encoder."""

  def __init__(
    self,
    settings_store: DisplaySettingsStore,
    source_override: str | None = None,
    idle_timeout_s: float = ENCODER_IDLE_TIMEOUT_S,
  ) -> None:
    self._settings_store = settings_store
    self._source_override = source_override
    self._idle_timeout_s = idle_timeout_s
    self._compositor = DisplayCompositor(*CANVASES[settings_store.get()["aspectPreset"]])

    self._ctrl_lock = threading.Lock()
    self._running = False
    self._stop_ev = threading.Event()
    self._capture_thread: threading.Thread | None = None
    self._encode_thread: threading.Thread | None = None
    self._source: BaseFrameSource | None = None

    # Latest-frame-only slot (queue depth 1) between capture and encoder
    self._frame_cond = threading.Condition()
    self._cpu_requested = False
    self._latest_frame: FramePacket | None = None
    self._latest_frame_seq = 0
    self._last_frame_ts = 0.0

    # Active stream format ("hls", "ts", "h264_fmp4", "mjpeg", or None)
    self._active_output: str | None = None
    self._active_encoder_name = ""
    self._active_encoder_hw = False
    self._last_activity_ts = 0.0
    self._restart_count = 0
    self._gpu = None
    self._gpu_reason = ""

    # HLS ring buffer
    self._hls_lock = threading.Lock()
    self._hls_cond = threading.Condition(self._hls_lock)
    self._hls_segments: deque[HlsSegment] = deque(maxlen=HLS_WINDOW_SEGMENTS)
    self._hls_next_seq = 1

    # Broadcast hubs for continuous streams
    self.stats = StreamLog(settings_store.state_dir)
    self._ts_hub = _BroadcastHub(max_queue=4, ts_log=self.stats)
    self._request_idr = threading.Event()
    self._fmp4_hub = _BroadcastHub(max_queue=24)
    self._mjpeg_hub = _BroadcastHub(max_queue=4)

  # -- lifecycle & state -----------------------------------------------------

  def touch_activity(self) -> None:
    self._last_activity_ts = time.monotonic()

  def ensure_started(self, output_format: str) -> None:
    """Start or switch the single encoder on demand for the requested output format."""
    with self._ctrl_lock:
      self._ensure_started_locked(output_format)

  def _ensure_started_locked(self, output_format: str) -> None:
    self.touch_activity()
    if self._running and self._active_output == output_format:
      return
    if self._running:
      self._stop_locked()
    self._start_locked(output_format)

  def _leave(self, hub, q) -> None:
    # Streaming clients have explicit lifetimes. HLS alone needs the grace
    # period between requests. An old HTTP handler must not stop a new hub.
    with self._ctrl_lock:
      if hub.unsubscribe(q):
        self._stop_locked()

  def on_settings_changed(self, changed: dict[str, Any]) -> None:
    """React to settings changes: layout is hot-swapped; codec/bitrate/source restarts encoder."""
    restart_keys = {"bitrateKbps", "channelFormat", "previewFormat", "viewMode", "source", "aspectPreset"}
    if not (restart_keys & set(changed.keys())):
      return
    with self._ctrl_lock:
      if not self._running:
        return
      cfg = self._settings_store.get()
      desired = self._active_output
      if {"channelFormat", "previewFormat", "viewMode"} & changed.keys():
        desired = cfg["channelFormat"] if cfg["viewMode"] == "channel" else cfg["previewFormat"]
      log.info("restarting encoder due to settings change %s -> output=%s", sorted(changed.keys()), desired)
      self._stop_locked()
      self._restart_count += 1
      # close_all disconnected the old HTTP clients. Start on reconnect.
      if desired == "hls":
        self._start_locked(desired)

  def stop(self) -> None:
    with self._ctrl_lock:
      self._stop_locked()

  def _start_locked(self, output_format: str) -> None:
    self._stop_ev = threading.Event()
    self._request_idr.clear()
    self._active_output = output_format
    self._gpu_reason = ""
    self._last_activity_ts = time.monotonic()

    with self._hls_lock:
      self._hls_segments.clear()

    cfg = self._settings_store.get()
    preferred_src = self._source_override or str(cfg.get("source", "auto"))
    # Freeze dimensions for the lifetime of this encoder. Keep the tile cache.
    self._compositor.width, self._compositor.height = CANVASES[cfg["aspectPreset"]]
    with self._frame_cond:
      self._latest_frame = None
      self._latest_frame_seq = 0
      self._cpu_requested = False
      self._last_frame_ts = 0.0

    ready: Future[BaseFrameSource] = Future()
    self._capture_thread = threading.Thread(
      target=self._capture_loop, args=(preferred_src, ready), name="es200-capture", daemon=True
    )
    self._capture_thread.start()
    try:
      self._source = ready.result()
    except Exception:
      self._capture_thread = None
      self._active_output = None
      raise
    self._running = True
    self.stats.event(start=output_format)
    self._encode_thread = threading.Thread(
      target=self._encode_loop, args=(output_format,), name=f"es200-encode-{output_format}", daemon=True
    )
    self._encode_thread.start()
    log.info("pipeline started: output=%s source=%s", output_format, self._source.name)

  def _stop_locked(self) -> None:
    if not self._running:
      return
    self._stop_ev.set()
    with self._frame_cond:
      self._frame_cond.notify_all()
    with self._hls_cond:
      self._hls_cond.notify_all()

    cap = self._capture_thread
    enc = self._encode_thread
    self._capture_thread = None
    self._encode_thread = None

    if cap is not None and cap.is_alive():
      cap.join(timeout=3.0)
    if enc is not None and enc.is_alive():
      enc.join(timeout=3.0)

    if self._source is not None:
      try:
        self._source.close()
      except Exception:
        pass
      self._source = None

    with self._frame_cond:
      self._latest_frame = None
    self._ts_hub.close_all()
    self._fmp4_hub.close_all()
    self._mjpeg_hub.close_all()

    self._running = False
    self._active_output = None
    self.stats.event(stopped=True)
    self._active_encoder_name = ""
    self._active_encoder_hw = False
    log.info("pipeline stopped")

  def status(self) -> dict[str, Any]:
    now = time.monotonic()
    frame_age = None if self._last_frame_ts == 0.0 else round(now - self._last_frame_ts, 3)
    with self._hls_lock:
      hls_count = len(self._hls_segments)
      hls_seq = self._hls_segments[-1].seq if self._hls_segments else 0
    return {
      "running": self._running,
      "activeOutput": self._active_output,
      "source": self._source.name if self._source is not None else "idle",
      "encoder": self._active_encoder_name,
      "renderer": "CUDA" if self._gpu and self._gpu.started else ("CPU" if self._running else "idle"),
      "gpuFallback": self._gpu_reason,
      "modelPressure": self._gpu.pressure if self._gpu else 0,
      "hardwareEncoder": self._active_encoder_hw,
      "frameAgeSeconds": frame_age,
      "hlsSegmentsReady": hls_count,
      "hlsLatestSeq": hls_seq,
      "clients": {
        "ts": self._ts_hub.count(),
        "fmp4": self._fmp4_hub.count(),
        "mjpeg": self._mjpeg_hub.count(),
      },
      "restartCount": self._restart_count,
      "probe": ({"available": True, "encoder": "NvMedia2D+IEP", "hardware": True}
                if self._active_encoder_name == "NvMedia2D+IEP" else probe_h264_encoder()),
    }

  # -- capture loop (latest-frame-only queue) --------------------------------

  def _capture_loop(self, preferred_src: str, ready: Future[BaseFrameSource]) -> None:
    # msgq registers the subscriber's thread ID and wakes that thread on arrival.
    # Construct VisionIpcClient here so recv() is woken on this very thread.
    stop_ev = self._stop_ev
    try:
      src = create_source(preferred_src)
    except Exception as exc:
      ready.set_exception(exc)
      return
    ready.set_result(src)
    # Validate the camera on this thread, but defer the first CPU conversion
    # and state subscriptions until an encoder really consumes a CPU frame.
    with self._frame_cond:
      self._frame_cond.wait_for(lambda: stop_ev.is_set() or self._cpu_requested)
    interval = 1.0 / OUTPUT_FPS
    next_tick = time.monotonic()
    while not stop_ev.is_set():
      if self._gpu is not None:
        stop_ev.wait(.025)
        next_tick = time.monotonic()
        continue
      try:
        pkt = src.read(timeout_s=0.2)
      except Exception:
        log.exception("frame source read error")
        self.stats.count(readErrors=1)
        time.sleep(0.1)
        continue

      if stop_ev.is_set():
        break
      if pkt is not None:
        self.stats.count(captured=1)
        now = time.monotonic()
        with self._frame_cond:
          self._latest_frame = pkt
          self._latest_frame_seq += 1
          self._last_frame_ts = now
          self._frame_cond.notify_all()

      # Pace synthetic sources cleanly at 20 fps; real cameras pace themselves
      next_tick += interval
      delay = next_tick - time.monotonic()
      if delay > 0:
        stop_ev.wait(delay)
      elif delay < -0.5:
        next_tick = time.monotonic()

  def _wait_next_frame(self, last_seq: int, timeout_s: float = 0.5) -> tuple[FramePacket | None, int]:
    with self._frame_cond:
      if not self._cpu_requested:
        self._cpu_requested = True
        self._frame_cond.notify_all()
      if self._latest_frame_seq == last_seq and not self._stop_ev.is_set():
        self._frame_cond.wait(timeout=timeout_s)
      if self._stop_ev.is_set() or self._latest_frame is None or self._latest_frame_seq == last_seq:
        return None, last_seq
      return self._latest_frame, self._latest_frame_seq

  def _is_idle_expired(self) -> bool:
    if self._idle_timeout_s <= 0:
      return False
    active_stream_clients = self._ts_hub.count() + self._fmp4_hub.count() + self._mjpeg_hub.count()
    if active_stream_clients > 0:
      self._last_activity_ts = time.monotonic()
      return False
    return (time.monotonic() - self._last_activity_ts) > self._idle_timeout_s

  # -- encoder dispatch ------------------------------------------------------

  def _encode_loop(self, output_format: str) -> None:
    session = self._stop_ev
    try:
      if output_format == "mjpeg":
        self._run_mjpeg_loop()
      elif output_format == "hls":
        self._run_hls_loop()
      elif output_format == "ts":
        self._software_only = False
        try:
          self._run_ts_loop()
        except Exception:
          if not self._active_encoder_hw or self._stop_ev.is_set():
            raise
          log.warning("Hardware TS stream failed, retrying with libx264", exc_info=True)
          self._software_only = True
          self._run_ts_loop()
      elif output_format == "h264_fmp4":
        self._run_fmp4_loop()
    except Exception:
      log.exception("encoder loop crashed (%s)", output_format)
    finally:
      # Auto-cleanup if exited via idle timeout
      if not session.is_set():
        def finish():
          with self._ctrl_lock:
            if session is self._stop_ev:
              self._stop_locked()
        threading.Thread(target=finish, daemon=True).start()

  def _run_mjpeg_loop(self) -> None:
    self._active_encoder_name = "pillow-jpeg"
    self._active_encoder_hw = False
    last_seq = 0
    while not self._stop_ev.is_set():
      if self._is_idle_expired():
        log.info("MJPEG pipeline idle timeout reached, stopping encoder")
        return
      pkt, last_seq = self._wait_next_frame(last_seq)
      if pkt is None:
        continue
      rgb = self._compose(pkt)
      buf = io.BytesIO()
      Image.fromarray(rgb, mode="RGB").save(buf, format="JPEG", quality=88)
      self._mjpeg_hub.publish(buf.getvalue())

  def _open_h264_stream(self, container: Any, bitrate_kbps: int, gop_frames: int) -> tuple[Any, str, bool]:
    info = probe_h264_encoder()
    if getattr(self, "_software_only", False):
      info = {"available": True, "hardware": False, "encoder": "libx264"}
    if not info["available"]:
      raise RuntimeError("No H.264 encoder available in PyAV/FFmpeg")
    enc_name = info["encoder"]
    is_hw = bool(info["hardware"])
    self._active_encoder_name = enc_name
    self._active_encoder_hw = is_hw

    stream = container.add_stream(enc_name, rate=OUTPUT_FPS)
    stream.width = self._compositor.width
    stream.height = self._compositor.height
    stream.pix_fmt = "nv12" if is_hw else "yuv420p"
    stream.bit_rate = bitrate_kbps * 1000
    stream.gop_size = gop_frames
    stream.max_b_frames = 0
    stream.time_base = Fraction(1, OUTPUT_FPS)
    opts = _h264_options(enc_name, is_hw, gop_frames)
    if enc_name == "libx264" and self._active_output == "ts":
      # 3 Mbps -> 3300 kbps / 1400 kbit, scaled with the user's selected rate.
      opts["x264-params"] += f":vbv-maxrate={bitrate_kbps*11//10}:vbv-bufsize={bitrate_kbps*7//15}"
    if opts:
      stream.options = opts
    return stream, enc_name, is_hw

  def _compose(self, pkt):
    cfg = self._settings_store.get()
    if self.stats.enabled:
      cfg["_showClock"] = True
      self.stats.event(output=self._active_output, kbps=cfg["bitrateKbps"], layout=cfg["layout"], ratio=cfg["opRatio"],
                       width=self._compositor.width, height=self._compositor.height, encoder=self._active_encoder_name)
    return self._compositor.compose(pkt, cfg)

  def _run_hls_loop(self) -> None:
    """Encode 1s GOPs into self-contained MPEG-TS HLS segments stored in RAM."""
    import av

    gop_frames = max(1, int(round(OUTPUT_FPS * HLS_SEGMENT_SECONDS)))
    bitrate_kbps = int(self._settings_store.get().get("bitrateKbps", 5000))
    last_seq = 0
    pts_base = 0

    while not self._stop_ev.is_set():
      if self._is_idle_expired():
        log.info("HLS pipeline idle timeout reached, stopping encoder")
        return

      sink = _MemorySink()
      container = av.open(sink, mode="w", format="mpegts")
      stream, _, _ = self._open_h264_stream(container, bitrate_kbps, gop_frames)

      frames_in_seg = 0
      seg_start = time.monotonic()
      while frames_in_seg < gop_frames and not self._stop_ev.is_set():
        pkt, last_seq = self._wait_next_frame(last_seq)
        if pkt is None:
          continue
        rgb = self._compose(pkt)
        vf = encoder_frame(rgb, stream.pix_fmt)
        vf.pts = pts_base + frames_in_seg
        vf.time_base = Fraction(1, OUTPUT_FPS)
        if frames_in_seg == 0:
          vf.pict_type = 1  # AV_PICTURE_TYPE_I
        for packet in stream.encode(vf):
          container.mux(packet)
        frames_in_seg += 1

      for packet in stream.encode(None):
        container.mux(packet)
      container.close()
      pts_base += frames_in_seg

      if frames_in_seg > 0 and not self._stop_ev.is_set():
        ts_bytes = sink.take_bytes()
        dur = round(frames_in_seg / OUTPUT_FPS, 3)
        with self._hls_cond:
          seq = self._hls_next_seq
          self._hls_next_seq += 1
          self._hls_segments.append(HlsSegment(seq=seq, duration=dur, data=ts_bytes, created_at=seg_start))
          self._hls_cond.notify_all()

  def _run_ts_loop(self) -> None:
    """Single H.264 encoder muxing continuous MPEG-TS broadcast to all /live/op.ts clients."""
    import av

    gop_frames = OUTPUT_FPS  # 1s keyframe interval
    bitrate_kbps = int(self._settings_store.get().get("bitrateKbps", 5000))
    sink = _MemorySink()
    container = av.open(sink, mode="w", format="mpegts", options={"flush_packets": "1"})
    stream, _, _ = self._open_h264_stream(container, bitrate_kbps, gop_frames)

    pts = 0
    last_seq = 0
    first_ts = None
    last_key = -OUTPUT_FPS
    native = None
    from pathlib import Path
    import os
    binary = Path(__file__).with_name("display_iep")
    if (binary.is_file() and (stream.width, stream.height) == (1600, 600)
        and self._active_encoder_name == "libx264" and not self._software_only
        and os.environ.get("DISPLAY_NATIVE_IEP", "1") == "1"):
      try:
        if (self._source.name == "visionipc" and binary.with_name("direct_display.so").is_file()
            and os.environ.get("DISPLAY_GPU", "1") == "1"):
          try:
            from .gpu_client import GpuClient
            self._gpu = GpuClient(bitrate_kbps)
          except Exception as err:
            self._gpu_reason = type(err).__name__
            log.exception("GPU launch failed; using CPU compositor")
        if self._gpu is None:
          from .iep_worker import NativeEncoder
          native = NativeEncoder(binary, bitrate_kbps)
      except Exception:
        log.exception("Native encoder unavailable, staying on libx264")
    try:
      while not self._stop_ev.is_set():
        if self._is_idle_expired():
          log.info("TS pipeline idle timeout reached, stopping encoder")
          return
        if self._gpu is not None:
          try:
            force = pts-last_key >= gop_frames or (self._request_idr.is_set() and pts-last_key >= gop_frames//2)
            if force:
              self._request_idr.clear()
            cfg = self._settings_store.get()
            pkt,payload,draw_ms,begin = self._gpu.read(cfg,force,self.stats.enabled)
            self._last_frame_ts = time.monotonic()
            self.stats.count(captured=1)
            if first_ts is None:
              first_ts = pkt.timestamp
            pts = max(pts, round((pkt.timestamp-first_ts)*OUTPUT_FPS))
            packet = av.Packet(payload)
            packet.stream = stream
            packet.pts = packet.dts = pts
            packet.duration = 1
            packet.time_base = Fraction(1, OUTPUT_FPS)
            packet.is_keyframe = force
            if force:
              last_key = pts
            pts += 1
            self._active_encoder_name = "NvMedia2D+IEP"
            self._active_encoder_hw = True
            packets = (packet,)
            rendered = begin + draw_ms/1000
          except Exception as err:
            self._gpu_reason = type(err).__name__
            log.exception("GPU renderer unavailable; resuming CPU compositor")
            self._gpu.close()
            with self._frame_cond:
              last_seq = self._latest_frame_seq
            self._gpu = None
            if self._stop_ev.is_set():
              break
            last_key = pts-gop_frames
            self._active_encoder_name = "libx264"
            self._active_encoder_hw = False
            try:
              from .iep_worker import NativeEncoder
              native = NativeEncoder(binary, bitrate_kbps)
            except Exception:
              log.exception("Native fallback unavailable")
            continue
        else:
          previous = last_seq
          pkt, last_seq = self._wait_next_frame(last_seq)
          if pkt is None:
            self.stats.count(frameTimeouts=1)
            continue
          if last_seq > previous + 1:
            self.stats.count(rawSkipped=last_seq-previous-1)
          begin = time.monotonic()
          rgb = self._compose(pkt)
          rendered = time.monotonic()
          if first_ts is None:
            first_ts = pkt.timestamp
          # Account for missed camera frames without moving backwards on jitter.
          pts = max(pts, round((pkt.timestamp - first_ts) * OUTPUT_FPS))
          force = pts-last_key >= gop_frames or (self._request_idr.is_set() and pts-last_key >= gop_frames//2)
          if force:
            self._request_idr.clear()
          if native is not None:
            try:
              payload = native.encode(rgb, force)
              packet = av.Packet(payload)
              packet.stream = stream
              packet.pts = packet.dts = pts
              packet.duration = 1
              packet.time_base = Fraction(1, OUTPUT_FPS)
              packet.is_keyframe = force
              packets = (packet,)
              self._active_encoder_name = "NvMedia2D+IEP"
              self._active_encoder_hw = True
            except Exception:
              log.exception("Native H264 failed, continuing with a software IDR")
              native.close()
              native = None
              force = True
              self._active_encoder_name = "libx264"
              self._active_encoder_hw = False
          if native is None:
            vf = encoder_frame(rgb, stream.pix_fmt)
            vf.pts = pts
            vf.time_base = Fraction(1, OUTPUT_FPS)
            if force:
              vf.pict_type = 1
            packets = stream.encode(vf)
          pts += 1

        for packet in packets:
          is_key = bool(packet.is_keyframe)
          if is_key:
            last_key = pts-1
          container.mux(packet)
          chunk = sink.take_bytes()
          if chunk:
            self.stats.frame(pkt, "ts", len(chunk), (rendered-begin)*1000,
                             (time.monotonic()-rendered)*1000, is_key)
            if self.stats.enabled:
              chunk = TimedTS(chunk)
              chunk.captured = pkt.timestamp
            self._ts_hub.publish(chunk, keyframe=is_key)
    finally:
      if self._gpu is not None:
        self._gpu.close()
        self._gpu = None
      if native is not None:
        native.close()
      try:
        for packet in stream.encode(None):
          container.mux(packet)
        container.close()
      except Exception:
        pass

  def _run_fmp4_loop(self) -> None:
    """Single H.264 encoder muxing fragmented MP4 broadcast to /live/preview.mp4 clients."""
    import av

    gop_frames = OUTPUT_FPS
    bitrate_kbps = int(self._settings_store.get().get("bitrateKbps", 5000))
    sink = _MemorySink()
    container = av.open(
      sink,
      mode="w",
      format="mp4",
      options={
        "movflags": "frag_keyframe+empty_moov+default_base_moof",
        "flush_packets": "1",
      },
    )
    stream, _, _ = self._open_h264_stream(container, bitrate_kbps, gop_frames)

    pts = 0
    last_seq = 0
    init_captured = False
    try:
      while not self._stop_ev.is_set():
        if self._is_idle_expired():
          log.info("fMP4 pipeline idle timeout reached, stopping encoder")
          return
        pkt, last_seq = self._wait_next_frame(last_seq)
        if pkt is None:
          continue
        rgb = self._compose(pkt)
        vf = encoder_frame(rgb, stream.pix_fmt)
        vf.pts = pts
        vf.time_base = Fraction(1, OUTPUT_FPS)
        if pts % gop_frames == 0:
          vf.pict_type = 1  # AV_PICTURE_TYPE_I
        pts += 1

        for packet in stream.encode(vf):
          container.mux(packet)
        chunk = sink.take_bytes()
        if not chunk:
          continue
        if not init_captured:
          moof_idx = chunk.find(b"moof")
          if moof_idx >= 4:
            init_part = chunk[:moof_idx - 4]
            media_part = chunk[moof_idx - 4:]
            self._fmp4_hub.set_init_chunk(init_part)
            init_captured = True
            self._fmp4_hub.publish(media_part)
          else:
            self._fmp4_hub.set_init_chunk(chunk)
            init_captured = True
        else:
          self._fmp4_hub.publish(chunk)
    finally:
      try:
        for packet in stream.encode(None):
          container.mux(packet)
        container.close()
      except Exception:
        pass

  # -- consumer APIs ---------------------------------------------------------

  def get_hls_playlist(self, wait_timeout_s: float = 5.0) -> str | None:
    self.ensure_started("hls")
    deadline = time.monotonic() + wait_timeout_s
    with self._hls_cond:
      while not self._hls_segments and time.monotonic() < deadline and not self._stop_ev.is_set():
        remaining = max(0.05, deadline - time.monotonic())
        self._hls_cond.wait(timeout=remaining)
      segs = list(self._hls_segments)
    if not segs:
      return None

    target_dur = max(1, int(round(max(s.duration for s in segs))))
    lines = [
      "#EXTM3U",
      "#EXT-X-VERSION:3",
      f"#EXT-X-TARGETDURATION:{target_dur}",
      f"#EXT-X-MEDIA-SEQUENCE:{segs[0].seq}",
    ]
    for seg in segs:
      lines.append(f"#EXTINF:{seg.duration:.3f},")
      lines.append(f"/live/seg_{seg.seq}.ts")
    return "\n".join(lines) + "\n"

  def get_hls_segment(self, seq: int) -> bytes | None:
    self.touch_activity()
    with self._hls_lock:
      for seg in self._hls_segments:
        if seg.seq == seq:
          return seg.data
    return None

  def subscribe_mirror(self):
    # A browser joining must never switch an active Car TV stream.
    with self._ctrl_lock:
      if self._running and self._active_output != "ts":
        return None
      if not self._running:
        cfg = self._settings_store.get()
        if cfg["channelFormat"] != "ts" or cfg["viewMode"] != "channel":
          return None
        self._start_locked("ts")
      self.touch_activity()
      sub = self._ts_hub.subscribe()
      self._request_idr.set()
      self.stats.count(tsJoins=1)
      return sub

  def subscribe_ts(self) -> tuple[queue.Queue[bytes | None], bytes]:
    with self._ctrl_lock:
      self._ensure_started_locked("ts")
      sub = self._ts_hub.subscribe()
      self._request_idr.set()
      self.stats.count(tsJoins=1)
      return sub

  def unsubscribe_ts(self, q: queue.Queue[bytes | None]) -> None:
    self._leave(self._ts_hub, q)
    self.stats.count(tsLeaves=1)

  def subscribe_fmp4(self) -> tuple[queue.Queue[bytes | None], bytes]:
    with self._ctrl_lock:
      self._ensure_started_locked("h264_fmp4")
      return self._fmp4_hub.subscribe()

  def unsubscribe_fmp4(self, q: queue.Queue[bytes | None]) -> None:
    self._leave(self._fmp4_hub, q)

  def subscribe_mjpeg(self) -> tuple[queue.Queue[bytes | None], bytes]:
    with self._ctrl_lock:
      self._ensure_started_locked("mjpeg")
      return self._mjpeg_hub.subscribe()

  def unsubscribe_mjpeg(self, q: queue.Queue[bytes | None]) -> None:
    self._leave(self._mjpeg_hub, q)
