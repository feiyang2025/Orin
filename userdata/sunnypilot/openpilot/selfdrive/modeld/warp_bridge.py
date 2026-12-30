"""Synchronous CUDA uint8 to HALF conversion into the BigVIEW daemon input.
Only a completed write may be consumed by the TRT process. Fail closed on
driver or synchronization errors after submission.
"""

import ctypes as c
import os
import numpy as np
from tinygrad.dtype import dtypes
from openpilot.selfdrive.modeld import trt_runner
from tinygrad.device import Device

V, S = c.c_void_p, c.c_size_t
gpu = c.CDLL("libcuda.so.1")


def _load_nvrtc():
  cands = []
  env_path = os.getenv("NVRTC_PATH")
  if env_path:
    cands.append(env_path)
  cands.extend([
    "/usr/local/cuda/lib64/libnvrtc.so.11.2",
    "/usr/local/cuda/lib64/libnvrtc.so.11.4",
    "libnvrtc.so",
  ])
  last_err = None
  for cand in cands:
    try:
      return c.CDLL(cand)
    except OSError as exc:
      last_err = exc
  raise OSError(f"unable to load libnvrtc from {cands}: {last_err}")


rtc = _load_nvrtc()


def ok(x):
  if x:
    raise RuntimeError("CUDA status " + str(x))


class Bridge:
  @staticmethod
  def eligible(client, name):
    dst = client.views.get("new_img")
    expected_plan = trt_runner.expected_plan_for(name)
    return (
      expected_plan is not None
      and client.meta.get("plan") == expected_plan
      and client.meta.get("sock") == trt_runner.DEFAULT_SOCKET
      and client.meta.get("pinned")
      and isinstance(dst, np.ndarray)
      and dst.shape == (2, 6, 128, 256)
      and dst.dtype == np.float16
      and dst.flags.c_contiguous
      and dst.flags.writeable
    )

  def context(self):
    ctx = V()
    ok(gpu.cuCtxGetCurrent(c.byref(ctx)))
    if not ctx.value:
      raise RuntimeError("no CUDA context")
    return ctx.value

  def check(self):
    if self.context() != self.owner:
      raise RuntimeError("different CUDA context")

  def __init__(self, client, name):
    if not self.eligible(client, name):
      raise ValueError("unsupported model or buffer")
    self.dst = client.views["new_img"]
    self.dev = Device["CUDA"]
    self.dev.synchronize()
    self.owner = self.context()
    self.undo = []
    self.ready = False
    try:
      self.setup()
      self.ready = True
    except BaseException:
      self.close()
      raise

  def setup(self):
    self.prog = V()
    src = b"""extern "C" __global__ void convert(const unsigned char* src,unsigned short* dst) {
      int i=blockIdx.x*blockDim.x+threadIdx.x;
      float x=src[i];
      unsigned short h;
      asm("cvt.rn.f16.f32 %0, %1;" : "=h"(h) : "f"(x));
      dst[i]=h;
    }"""
    ok(rtc.nvrtcCreateProgram(c.byref(self.prog), src, b"convert.cu", 0, None, None))
    self.undo.append(lambda: rtc.nvrtcDestroyProgram(c.byref(self.prog)))
    opt = (c.c_char_p * 1)(b"--gpu-architecture=compute_87")
    ok(rtc.nvrtcCompileProgram(self.prog, 1, opt))
    n = S()
    ok(rtc.nvrtcGetPTXSize(self.prog, c.byref(n)))
    ptx = c.create_string_buffer(n.value)
    ok(rtc.nvrtcGetPTX(self.prog, ptx))
    self.module = V()
    self.func = V()
    self.ptr = V()
    ok(gpu.cuModuleLoadData(c.byref(self.module), ptx))
    self.undo.append(lambda: gpu.cuModuleUnload(self.module))
    ok(gpu.cuModuleGetFunction(c.byref(self.func), self.module, b"convert"))
    ok(gpu.cuMemHostRegister_v2(V(self.dst.ctypes.data), S(self.dst.nbytes), 2))
    self.undo.append(lambda: gpu.cuMemHostUnregister(V(self.dst.ctypes.data)))
    ok(gpu.cuMemHostGetDevicePointer_v2(c.byref(self.ptr), V(self.dst.ctypes.data), 0))

  def convert(self, t):
    if not self.ready:
      raise RuntimeError("closed")
    self.check()
    if t.device != "CUDA" or tuple(t.shape) != self.dst.shape or t.dtype != dtypes.uint8:
      raise ValueError("unsupported tensor")
    buf = t._buffer()
    if buf.nbytes != 393216 or self.dst.size != 393216:
      raise ValueError("size")
    self.check()
    src = V(buf._buf)
    if not src.value:
      raise ValueError("empty source")
    params = (V * 2)(c.addressof(src), c.addressof(self.ptr))
    self.dev.synchronize()
    self.check()
    # 1536 blocks * 256 threads = exactly 2 * 6 * 128 * 256 bytes of input.
    ok(gpu.cuLaunchKernel(self.func, 1536, 1, 1, 256, 1, 1, 0, None, params, None))
    ok(gpu.cuStreamSynchronize(None))
    return self.dst

  def close(self):
    self.ready = False
    if not self.undo:
      return
    self.check()
    errors = []
    for release in reversed(self.undo.copy()):
      try:
        ok(release())
      except Exception as exc:
        errors.append(exc)
      else:
        self.undo.remove(release)
    if errors:
      raise RuntimeError("release failed", errors)
