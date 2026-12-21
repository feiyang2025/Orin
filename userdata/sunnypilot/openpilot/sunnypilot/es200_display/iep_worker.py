"""One synchronous frame per shared buffer, supervised native worker."""
import mmap
import os
import re
import select
import subprocess

import cv2
import numpy as np


class NativeEncoder:
  def __init__(self, binary, kbps):
    fd = os.memfd_create("display-iep")
    try:
      os.ftruncate(fd, 7840000)
      self.shared = mmap.mmap(fd, 7840000)
      self.proc = subprocess.Popen([str(binary), str(fd), str(kbps)], pass_fds=(fd,),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    finally:
      os.close(fd)
    self.headers = {}
    self.started = False

  def encode(self, rgb, key):
    if rgb.shape != (600, 1600, 3) or rgb.dtype != np.uint8:
      raise ValueError("Unexpected RGB layout")
    dst = np.ndarray((600, 1600, 4), np.uint8, self.shared)
    cv2.cvtColor(rgb, cv2.COLOR_RGB2RGBA, dst=dst)
    del dst
    self.proc.stdin.write(bytes([int(key)]))
    if not select.select([self.proc.stdout], [], [], .35 if self.started else 1.5)[0]:
      raise TimeoutError("IEP frame timeout")
    size = int.from_bytes(self.proc.stdout.read(4), "little")
    if not 0 < size <= 4000000:
      raise RuntimeError("IEP worker stopped")
    data = self.shared[3840000:3840000+size]
    if key:
      units = re.split(b"\x00\x00\x00?\x01", data)
      types = set()
      for unit in units:
        if not unit:
          continue
        kind = unit[0] & 31
        types.add(kind)
        if kind in (7, 8):
          self.headers[kind] = b"\x00\x00\x00\x01" + unit
      if 5 not in types or len(self.headers) != 2:
        raise ValueError("Missing IDR or parameter sets")
      if not {7, 8} <= types:
        data = self.headers[7] + self.headers[8] + data
    self.started = True
    return data

  def close(self):
    self.proc.stdin.close()
    try:
      self.proc.wait(timeout=.4)
    except subprocess.TimeoutExpired:
      self.proc.kill()
      self.proc.wait(timeout=.5)
    self.proc.stdout.close()
    self.shared.close()
