"""Bounded, synchronous control channel for the optional CUDA compositor."""
from pathlib import Path
import os
import signal
import socket
import struct
import subprocess
import sys

from .sources import FramePacket


class ModelPressure(RuntimeError):
  """The display yielded its GPU time to inference."""


class GpuClient:
  def __init__(self, kbps):
    self.sock, child = socket.socketpair()
    self.started = False
    self.headers = {}
    self.pressure = 0
    self.file = self.sock.makefile("rb")
    # Use the same package root as this service, including in isolated bench tests.
    boot = ("import sys,runpy;import openpilot.sunnypilot.es200_display as pkg;"
            "pkg.__path__.insert(0,sys.argv.pop(1));"
            "runpy.run_module('openpilot.sunnypilot.es200_display.gpu_worker',run_name='__main__')")
    with child:
      self.proc = subprocess.Popen([sys.executable, "-B", "-c", boot, str(Path(__file__).parent),
                                    str(child.fileno()), str(kbps)], pass_fds=(child.fileno(),), start_new_session=True)

  def read(self, cfg, key, clock):
    self.sock.settimeout(.55 if self.started else 2.2)
    mode = ("op_left","op_right","fullscreen").index(cfg["layout"])
    self.sock.sendall(bytes([int(key),mode,int(cfg["opRatio"]),int(clock)]))
    header = struct.Struct("<IdqqBfBd")
    raw = self.file.read(header.size)
    if len(raw)!=header.size:
      raise EOFError("GPU compositor unavailable")
    size, stamp, fid, mid, wide, draw_ms, self.pressure, begin = header.unpack(raw)
    if size==0 and self.pressure>=6:
      raise ModelPressure("sustained model pressure")
    if not 0<size<=4000000:
      raise ValueError("invalid packet size")
    data = self.file.read(size)
    if len(data)!=size:
      raise EOFError("short GPU frame")
    if key:
      data = normalize_idr(self.headers,data)
    self.started = True
    pkt = FramePacket(None,stamp,fid,"visionipc",True,
                      {"cameraMode":"wide" if wide else "narrow","modelFrameId":None if mid<0 else mid})
    return pkt,data,draw_ms,begin

  def close(self):
    self.file.close()
    self.sock.close()
    try:
      self.proc.wait(timeout=.35)
    except subprocess.TimeoutExpired:
      # The renderer shares only this worker's private process group.
      try:
        os.killpg(self.proc.pid, signal.SIGKILL)
      except ProcessLookupError:
        pass
      self.proc.wait(timeout=.3)


def normalize_idr(headers,data):
  import re
  kinds=set()
  for unit in re.split(b"\x00\x00\x00?\x01",data):
    if unit:
      kind=unit[0]&31
      kinds.add(kind)
      if kind in (7,8):
        headers[kind]=b"\x00\x00\x00\x01"+unit
  if 5 not in kinds or len(headers)!=2:
    raise ValueError("missing parameter sets or IDR")
  return data if {7,8}<=kinds else headers[7]+headers[8]+data
