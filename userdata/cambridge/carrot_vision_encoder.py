#!/usr/bin/env python3
"""Software carrot-vision encoder v2 (road + driver, dual process).

Replaces the stock `encoderd --carrot-vision-road` on this platform, where the
msm_vidc V4L hardware encoder does not exist. For each camera stream:

    opbridge VisionIpcServer("camerad")
        -> VisionIpcClient (NV12 1920x1080 @20fps)
        -> downscale (numpy 2:1 decimation, or PyAV swscale for other sizes)
        -> x264 (ultrafast, zerolatency, baseline, sliced threads)
        -> publishes livestreamRoadEncodeData / livestreamDriverEncodeData

One PROCESS per stream: msgq's VisionIpcClient.recv holds the GIL while
blocking, so threads would starve each other (~5fps total).

Encoding is on-demand: frames flow only while Params CarrotVisionActive == True
(written by carrot_webrtcd while a WebRTC session exists). The per-stream
encoder is recreated on each activation so the very first packet is an IDR
with in-band SPS/PPS.

Configuration (environment, set in the systemd unit):
    CAMERA_VIEW_RES        road preview size,   default "960x540"
    CAMERA_VIEW_RES_DRIVER driver preview size, default = CAMERA_VIEW_RES
    CAMERA_VIEW_FPS        encoder rate-control fps, default "20"
"""
import os
import sys
import time
from fractions import Fraction

import av

from msgq.visionipc import VisionIpcClient, VisionStreamType
from openpilot.cereal import messaging
from openpilot.common.params import Params

PARAMS_ROOT = os.getenv("PARAMS_ROOT", "/userdata/data/params")
ENCODER_FPS = int(os.getenv("CAMERA_VIEW_FPS", "20") or "20")

STREAMS = [
  ("road", VisionStreamType.VISION_STREAM_ROAD, "livestreamRoadEncodeData"),
  ("wideRoad", VisionStreamType.VISION_STREAM_WIDE_ROAD, "livestreamWideRoadEncodeData"),
  # ("driver", VisionStreamType.VISION_STREAM_DRIVER, "livestreamDriverEncodeData"),  # DISABLED 20261204: no consumer; narrow is already published as road
]


def parse_res(env_name: str, default: str) -> tuple[int, int]:
  raw = os.getenv(env_name, default) or default
  try:
    w, h = raw.lower().split("x")
    w, h = int(w), int(h)
    assert w > 0 and h > 0 and w % 2 == 0 and h % 2 == 0
    return w, h
  except Exception:
    print(f"[cv-encoder] invalid {env_name}={raw!r}, falling back to {default}", flush=True)
    w, h = default.lower().split("x")
    return int(w), int(h)


class StreamEncoder:
  """One camera stream: VisionIpc -> downscale -> x264 -> cereal publish."""

  def __init__(self, name: str, stream_type, service: str, out_wh: tuple[int, int]):
    self.name = name
    self.stream_type = stream_type
    self.service = service
    self.out_w, self.out_h = out_wh
    self.client = VisionIpcClient("camerad", stream_type, True)
    self.connected = False
    self.encoder: av.CodecContext | None = None
    self.src_frame_id = 0
    self.encode_id = 0

  def open_encoder(self) -> None:
    codec = av.CodecContext.create("libx264", "w")
    codec.width = self.out_w
    codec.height = self.out_h
    codec.pix_fmt = "nv12"
    codec.time_base = Fraction(1, ENCODER_FPS)
    codec.gop_size = max(1, round(ENCODER_FPS * 1.5))  # IDR every ~1.5s
    codec.bit_rate = int(os.getenv("CAMERA_VIEW_BITRATE", "6000000"))
    codec.options = {
      "preset": "ultrafast",
      "tune": "zerolatency",
      "profile": "baseline",
      "threads": "4",  # sliced threads (zerolatency) -> parallel, low latency
    }
    self.encoder = codec
    self.src_frame_id = 0
    self.next_publish_t = 0.0

  def ensure_connected(self) -> bool:
    if self.connected:
      return True
    try:
      self.connected = bool(self.client.connect(False))
    except Exception as exc:
      print(f"[cv-encoder] {self.name} connect failed: {exc}", flush=True)
      self.connected = False
    if self.connected:
      print(f"[cv-encoder] {self.name} VisionIpc connected", flush=True)
    return self.connected


def stream_loop(enc: StreamEncoder, res_label: str) -> None:
  """Per-stream loop; runs in its own process."""
  params = Params(PARAMS_ROOT)
  pm = messaging.PubMaster([enc.service])
  stats = {"frames": 0, "scale_ms": 0.0, "enc_ms": 0.0, "recv_ms": 0.0, "skipped": 0}
  last_log = time.monotonic()
  print(f"[cv-encoder] {enc.name} process started ({res_label})", flush=True)

  while True:
    if not enc.ensure_connected():
      time.sleep(0.2)
      continue

    try:
      active = params.get_bool("CarrotVisionActive")
    except Exception:
      active = False
    if not active:
      if enc.encoder is not None:
        enc.encoder = None
        print(f"[cv-encoder] {enc.name} session ended, encoder released", flush=True)
      time.sleep(0.05)
      continue

    if enc.encoder is None:
      enc.open_encoder()
      print(f"[cv-encoder] {enc.name} session active, encoder opened "
            f"({enc.out_w}x{enc.out_h}@{ENCODER_FPS})", flush=True)

    # Wait long enough to always land inside the next source frame period
    # (50ms @20fps): a short timeout races the frame arrival and halves fps.
    t_recv0 = time.monotonic()
    buf = enc.client.recv(200)
    if buf is None:
      enc._none_streak = getattr(enc, "_none_streak", 0) + 1
      if enc._none_streak >= 5:
        print(f"[cv-encoder] {enc.name} VisionIpc stalled (opbridge restarted?), reconnecting...", flush=True)
        enc.client = VisionIpcClient("camerad", enc.stream_type, True)
        enc.connected = False
        enc._none_streak = 0
      continue
    enc._none_streak = 0
    recv_ms = (time.monotonic() - t_recv0) * 1000.0

    # Wall-clock pacing to exactly ENCODER_FPS. The source may be 30fps; a
    # ">=50ms since last frame" gate aliases with the arrival grid and locks
    # to half the rate, so pace against the clock instead and skip encoding
    # of frames that fall inside the current window.
    now = time.monotonic()
    if now < enc.next_publish_t:
      stats["skipped"] = stats.get("skipped", 0) + 1
      continue
    enc.next_publish_t = max(enc.next_publish_t + 1.0 / ENCODER_FPS, now)

    t0 = time.monotonic()
    w, h, stride = buf.width, buf.height, buf.stride
    if (enc.out_w, enc.out_h) == (w // 2, h // 2):
      # fast path: integer 2:1 decimation via numpy (no swscale roundtrip)
      import numpy as np
      y = np.frombuffer(buf.data, dtype=np.uint8, count=stride * h).reshape(h, stride)[:, :w]
      uv = np.frombuffer(buf.data, dtype=np.uint8,
                         count=stride * (h // 2), offset=stride * h).reshape(h // 2, stride)[:, :w]
      uv3 = uv.reshape(h // 2, w // 2, 2)
      frame = av.VideoFrame(enc.out_w, enc.out_h, "nv12")
      frame.planes[0].update(np.ascontiguousarray(y[::2, ::2]))
      frame.planes[1].update(np.ascontiguousarray(uv3[::2, ::2, :].reshape(h // 4, w // 2)))
    else:
      frame = av.VideoFrame(w, h, "nv12")
      frame.planes[0].update(memoryview(buf.data)[:stride * h])
      frame.planes[1].update(memoryview(buf.data)[stride * h: stride * h + stride * (h // 2)])
      if (enc.out_w, enc.out_h) != (w, h):
        frame = frame.reformat(width=enc.out_w, height=enc.out_h, format="nv12")
    t_scale = time.monotonic()

    enc.src_frame_id += 1
    frame_id = enc.src_frame_id & 0xFFFFFFFF
    frame.pts = enc.src_frame_id
    frame.time_base = Fraction(1, ENCODER_FPS)

    try:
      packets = enc.encoder.encode(frame)
    except Exception as exc:
      print(f"[cv-encoder] {enc.name} encode failed: {exc}; reopening", flush=True)
      enc.open_encoder()
      continue
    t_enc = time.monotonic()

    payload = b"".join(bytes(pkt) for pkt in packets if pkt and bytes(pkt))
    if payload:
      msg = messaging.new_message(enc.service, valid=True)
      setattr(msg, enc.service, {
        "idx": {
          "frameId": frame_id,
          "type": "qcameraH264",
          "encodeId": enc.encode_id & 0xFFFFFFFF,
          "timestampSof": int(t0 * 1e9),
          "timestampEof": int(t_enc * 1e9),
        },
        "data": payload,
        "header": b"",
        "width": enc.out_w,
        "height": enc.out_h,
      })
      pm.send(enc.service, msg)
      enc.encode_id += 1

    stats["frames"] += 1
    stats["scale_ms"] += (t_scale - t0) * 1000.0
    stats["enc_ms"] += (t_enc - t_scale) * 1000.0
    stats["recv_ms"] += recv_ms

    now = time.monotonic()
    if now - last_log >= 10.0:
      n = max(stats["frames"], 1)
      skipped = stats.get("skipped", 0)
      print(f"[cv-encoder] {enc.name}: {stats['frames']} frames/10s ({stats['frames']/10.0:.1f} fps, "
            f"{skipped} skipped), avg recv {stats['recv_ms']/n:.1f}ms, avg scale {stats['scale_ms']/n:.1f}ms, "
            f"avg encode {stats['enc_ms']/n:.1f}ms", flush=True)
      stats = {"frames": 0, "scale_ms": 0.0, "enc_ms": 0.0, "recv_ms": 0.0, "skipped": 0}
      last_log = now


def main() -> None:
  import multiprocessing as mp

  res_road = parse_res("CAMERA_VIEW_RES", "960x540")
  res_wide = parse_res("CAMERA_VIEW_RES_WIDE", os.getenv("CAMERA_VIEW_RES", "960x540"))
  res_driver = parse_res("CAMERA_VIEW_RES_DRIVER", os.getenv("CAMERA_VIEW_RES", "960x540"))
  configs = [
    ("road", VisionStreamType.VISION_STREAM_ROAD, "livestreamRoadEncodeData", res_road),
    ("wideRoad", VisionStreamType.VISION_STREAM_WIDE_ROAD, "livestreamWideRoadEncodeData", res_wide),
    # ("driver", VisionStreamType.VISION_STREAM_DRIVER, "livestreamDriverEncodeData", res_driver),  # DISABLED 20261204: no consumer
  ]

  print(f"[cv-encoder] v3 started, PARAMS_ROOT={PARAMS_ROOT}, "
        f"road={res_road[0]}x{res_road[1]} wideRoad={res_wide[0]}x{res_wide[1]} "
        f"driver={res_driver[0]}x{res_driver[1]} fps={ENCODER_FPS}", flush=True)

  # Build the StreamEncoder (and its VisionIpcClient) INSIDE the child: the
  # parent must not hold msgq/VisionIPC endpoints across the fork.
  procs = [
    mp.Process(target=_child_main, args=cfg, daemon=True)
    for cfg in configs
  ]
  for p in procs:
    p.start()
  try:
    for p in procs:
      p.join()
  except KeyboardInterrupt:
    for p in procs:
      p.terminate()


def _child_main(name: str, stream_type, service: str, out_wh: tuple[int, int]) -> None:
  enc = StreamEncoder(name, stream_type, service, out_wh)
  stream_loop(enc, f"{enc.out_w}x{enc.out_h}")


if __name__ == "__main__":
  try:
    main()
  except KeyboardInterrupt:
    pass
  except Exception as exc:
    print(f"[cv-encoder] fatal: {exc}", file=sys.stderr, flush=True)
    raise
