#!/usr/bin/env python3
"""Client for the /dev/shm TRT daemon (see sp_trt_daemon.py); pure numpy+stdlib.

GenericTensorRTRunner mirrors the reference GenericTensorRTPolicyRunner
(openpilot/selfdrive/modeld/md_v3_trt_runner.py): mmap the shm region, bind a
numpy view per engine tensor, drive inference over the unix socket. Values written
by the caller are cast to the ENGINE binding dtype (e.g. uint8 pixels -> FLOAT16,
exact for 0..255), which is exactly what the reference prep pass expects from a
client feeding the fp16-input engine.

__main__ runs a latency bench: --frames N zero-fed runs, min/median of the
daemon-reported GPU time.
"""
import json
import mmap
import os
import socket
import sys
import time

import numpy as np

DTYPES = {"FLOAT": np.float32, "HALF": np.float16, "UINT8": np.uint8,
          "INT8": np.int8, "INT32": np.int32, "BOOL": np.uint8}


class GenericTensorRTRunner:
  def __init__(self, meta_path="/dev/shm/op_trt_big_meta.json"):
    self.meta = json.loads(open(meta_path).read())
    fd = os.open(self.meta["shm"], os.O_RDWR)
    self.mm = mmap.mmap(fd, self.meta["total"], mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
    os.close(fd)
    self.views, self.in_names, self.out_names = {}, [], []
    for b in self.meta["bindings"]:
      v = np.ndarray(tuple(b["shape"]), dtype=DTYPES[b["dtype"]], buffer=self.mm, offset=int(b["offset"]))
      self.views[b["name"]] = v
      (self.in_names if b["input"] else self.out_names).append(b["name"])
    self.sock_path = self.meta["sock"]
    self._sock = None
    self.ms = float("nan")

  def _exchange(self, cmd, n):
    for attempt in range(2):
      try:
        if self._sock is None:
          s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
          s.settimeout(30.0)
          s.connect(self.sock_path)
          self._sock = s
        self._sock.sendall(cmd)
        buf = b""
        while len(buf) < n:
          chunk = self._sock.recv(n - len(buf))
          if not chunk:
            raise ConnectionError("daemon closed")
          buf += chunk
        return buf
      except Exception:
        if self._sock is not None:
          try:
            self._sock.close()
          except Exception:
            pass
          self._sock = None
        if attempt == 1:
          raise

  def write(self, name, value):
    v = self.views[name]
    v[...] = np.asarray(value, dtype=v.dtype)

  def run(self):
    resp = self._exchange(b"R", 9)
    assert resp[:1] == b"K", f"daemon returned {resp!r}"
    self.ms = float(resp[1:])
    return self.ms

  def probe_gpu_state(self):
    try:
      return self._exchange(b"S", 1) == b"K"
    except Exception:
      return False

  def zero_states(self):
    self._exchange(b"Z", 9)

  def quit(self):
    try:
      self._exchange(b"Q", 9)
    except Exception:
      pass


def main():
  args = sys.argv[1:]
  frames = int(args[args.index("--frames") + 1]) if "--frames" in args else 30
  r = GenericTensorRTRunner(args[args.index("--meta") + 1] if "--meta" in args else "/dev/shm/op_trt_big_meta.json")
  for n in r.in_names:
    r.views[n].fill(0)
  for _ in range(3):
    r.run()
  ts = [r.run() for _ in range(frames)]
  ts.sort()
  print(f"TRT bench: n={len(ts)} min {ts[0]:.2f} ms median {ts[len(ts)//2]:.2f} ms max {ts[-1]:.2f} ms", flush=True)


if __name__ == "__main__":
  main()
