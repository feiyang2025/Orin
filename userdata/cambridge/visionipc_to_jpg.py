#!/usr/bin/env python3
"""Lightweight VisionIPC (NV12) -> /dev/shm/dds_live_{narrow,wideleft}.jpg bridge for 5080 WebUI.
Pure CPU via PyAV (zero CUDA/GPU usage), atomic rename, auto-reconnect.
"""
import os
import sys
import time
import threading
import numpy as np
import av

sys.path.insert(0, "/userdata/openpilot")
from msgq.visionipc import VisionIpcClient, VisionStreamType

OUT_W = int(os.environ.get("V2J_WIDTH", "960"))
OUT_H = int(os.environ.get("V2J_HEIGHT", "540"))
TARGET_FPS = float(os.environ.get("V2J_FPS", "15"))
QUALITY = int(os.environ.get("V2J_QUALITY", "7"))  # ffmpeg mjpeg qscale 2(best)..31(worst)


def stream_worker(name: str, stream_type, out_path: str):
    tmp_path = out_path + ".tmp"
    min_dt = 0.8 / max(1.0, TARGET_FPS)
    last_write = 0.0
    frames = 0
    t_log = time.monotonic()

    codec = av.CodecContext.create("mjpeg", "w")
    codec.width = OUT_W
    codec.height = OUT_H
    codec.pix_fmt = "yuvj420p"
    from fractions import Fraction
    codec.time_base = Fraction(1, max(1, int(TARGET_FPS)))
    codec.qmin = QUALITY
    codec.qmax = QUALITY
    codec.options = {"strict": "-2"}
    codec.open()

    while True:
        try:
            client = VisionIpcClient("camerad", stream_type, False)
            if not client.connect(False):
                time.sleep(1.0)
                continue
            print(f"[v2j:{name}] connected {client.width}x{client.height} stride={client.stride} uv_off={client.uv_offset} -> {out_path}", flush=True)
            empty_cnt = 0
            while True:
                buf = client.recv(timeout_ms=200)
                if buf is None:
                    empty_cnt += 1
                    if empty_cnt >= 15:
                        print(f"[v2j:{name}] VisionIPC timeout, reconnecting...", flush=True)
                        break
                    continue
                empty_cnt = 0
                now = time.monotonic()
                if now - last_write < min_dt:
                    continue
                last_write = now

                w, h = int(buf.width), int(buf.height)
                stride, uv_off = int(buf.stride), int(buf.uv_offset)
                raw = np.frombuffer(buf.data, dtype=np.uint8)

                frame = av.VideoFrame(w, h, "nv12")
                # Copy Y plane
                y_dst = np.frombuffer(frame.planes[0], dtype=np.uint8).reshape(h, frame.planes[0].line_size)
                y_src = raw[:h * stride].reshape(h, stride)
                y_dst[:, :w] = y_src[:, :w]
                # Copy UV plane
                uv_h = h // 2
                uv_dst = np.frombuffer(frame.planes[1], dtype=np.uint8).reshape(uv_h, frame.planes[1].line_size)
                uv_src = raw[uv_off:uv_off + uv_h * stride].reshape(uv_h, stride)
                uv_dst[:, :w] = uv_src[:, :w]

                scaled = frame.reformat(width=OUT_W, height=OUT_H, format="yuvj420p")
                pkts = codec.encode(scaled)
                if pkts:
                    jpg_bytes = bytes(pkts[0])
                    with open(tmp_path, "wb") as f:
                        f.write(jpg_bytes)
                    os.replace(tmp_path, out_path)
                    frames += 1
                    if now - t_log >= 30.0:
                        print(f"[v2j:{name}] {frames / (now - t_log):.1f} fps, last={len(jpg_bytes)//1024}KB", flush=True)
                        frames = 0
                        t_log = now
        except Exception as e:
            print(f"[v2j:{name}] error: {e!r}", flush=True)
            time.sleep(1.0)


def main():
    # One PROCESS per stream: VisionIpcClient.recv holds the GIL while blocking,
    # so two threads in one process starve each other (~10 fps each).
    import multiprocessing as mp
    procs = [
        mp.Process(target=stream_worker, args=("narrow", VisionStreamType.VISION_STREAM_ROAD, "/dev/shm/dds_live_narrow.jpg"), daemon=True),
        mp.Process(target=stream_worker, args=("wide", VisionStreamType.VISION_STREAM_WIDE_ROAD, "/dev/shm/dds_live_wideleft.jpg"), daemon=True),
    ]
    for t in procs:
        t.start()
    for t in procs:
        t.join()


if __name__ == "__main__":
    main()
