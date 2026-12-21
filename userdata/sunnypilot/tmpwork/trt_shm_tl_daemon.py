#!/usr/bin/env python3
"""/dev/shm TensorRT inference daemon for pc_traffic_light (TRT 8.6.15, py3.8, stdlib-only)."""
import ctypes
import json
import mmap
import os
import signal
import socket
import sys
import time

import tensorrt as trt

PLAN = sys.argv[1] if len(sys.argv) > 1 else "/userdata/sunnypilot/tmpwork/traffic_light_cn_fp16.plan"
TAG = sys.argv[2] if len(sys.argv) > 2 else "op_trt_tl"
META = f"/dev/shm/{TAG}_meta.json"
SOCKP = f"/dev/shm/{TAG}.sock"
SHM = f"/dev/shm/{TAG}_shm"

_cudart = None
for _cand in ("libcudart.so", "libcudart.so.11.0",
              "/usr/local/cuda-11.4/targets/aarch64-linux/lib/libcudart.so.11.4.532"):
  try:
    _cudart = ctypes.CDLL(_cand)
    break
  except OSError:
    continue
cudart = _cudart
assert cudart is not None, "no libcudart found"
cudart.cudaMalloc.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_size_t]
cudart.cudaMemcpy.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
cudart.cudaStreamCreate.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint]
cudart.cudaStreamSynchronize.argtypes = [ctypes.c_void_p]
H2D, D2H = 1, 2

DT_NAME = {trt.float32: "FLOAT", trt.float16: "HALF", trt.uint8: "UINT8",
           trt.int8: "INT8", trt.int32: "INT32", trt.bool: "BOOL"}
DT_SIZE = {trt.float32: 4, trt.float16: 2, trt.uint8: 1, trt.int8: 1, trt.int32: 4, trt.bool: 1}


def ck(rc, what):
  if rc != 0:
    raise RuntimeError(f"{what} failed: cuda rc={rc}")


def main():
  logger = trt.Logger(trt.Logger.WARNING)
  with open(PLAN, "rb") as f:
    engine = trt.Runtime(logger).deserialize_cuda_engine(f.read())
  assert engine is not None, f"deserialize failed: {PLAN}"
  ctx = engine.create_execution_context()

  n = engine.num_bindings
  binfo, off = [], 0
  for i in range(n):
    tdt = engine.get_binding_dtype(i)
    shape = tuple(int(d) for d in engine.get_binding_shape(i))
    nbytes = 1
    for d in shape:
      nbytes *= d
    nbytes *= DT_SIZE[tdt]
    off = (off + 63) & ~63
    binfo.append({
      "name": engine.get_binding_name(i),
      "dtype": DT_NAME[tdt],
      "shape": list(shape),
      "offset": off,
      "nbytes": nbytes,
      "input": bool(engine.binding_is_input(i)),
    })
    off += nbytes
  total = (off + 4095) & ~4095

  # Create /dev/shm region
  fd = os.open(SHM, os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o666)
  os.chmod(SHM, 0o666)
  os.ftruncate(fd, total)
  mm = mmap.mmap(fd, total, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
  os.close(fd)
  buf_addr = ctypes.addressof(ctypes.c_char.from_buffer(mm))

  # Allocate CUDA device buffers
  dptrs = []
  for b in binfo:
    p = ctypes.c_void_p()
    ck(cudart.cudaMalloc(ctypes.byref(p), b["nbytes"]), f"cudaMalloc {b['name']}")
    dptrs.append(p.value)

  stream = ctypes.c_void_p()
  ck(cudart.cudaStreamCreate(ctypes.byref(stream), 0), "cudaStreamCreate")

  # Warmup once
  ctx.execute_async_v2(dptrs, stream.value)
  ck(cudart.cudaStreamSynchronize(stream), "warmup sync")

  if os.path.exists(SOCKP):
    os.unlink(SOCKP)
  srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  srv.bind(SOCKP)
  os.chmod(SOCKP, 0o666)
  srv.listen(4)

  meta = {"shm": SHM, "total": total, "sock": SOCKP, "bindings": binfo}
  with open(META + ".tmp", "w", encoding="utf-8") as f:
    json.dump(meta, f)
  os.chmod(META + ".tmp", 0o666)
  os.replace(META + ".tmp", META)
  print(f"[trt_tl] ready plan={PLAN} sock={SOCKP} bindings={[(b['name'], b['shape'], b['dtype']) for b in binfo]}", flush=True)

  stop = False
  def _sig(*_):
    nonlocal stop
    stop = True
  signal.signal(signal.SIGTERM, _sig)
  signal.signal(signal.SIGINT, _sig)

  srv.settimeout(1.0)
  while not stop:
    try:
      conn, _ = srv.accept()
    except socket.timeout:
      continue
    except OSError:
      break
    with conn:
      while not stop:
        cmd = conn.recv(1)
        if not cmd:
          break
        if cmd == b"R":
          t0 = time.monotonic()
          for i, b in enumerate(binfo):
            if b["input"]:
              ck(cudart.cudaMemcpy(dptrs[i], buf_addr + b["offset"], b["nbytes"], H2D), "H2D")
          ctx.execute_async_v2(dptrs, stream.value)
          ck(cudart.cudaStreamSynchronize(stream), "sync")
          for i, b in enumerate(binfo):
            if not b["input"]:
              ck(cudart.cudaMemcpy(buf_addr + b["offset"], dptrs[i], b["nbytes"], D2H), "D2H")
          ms = (time.monotonic() - t0) * 1000.0
          conn.sendall(f"K{ms:8.2f}".encode("ascii")[:9])
        elif cmd == b"Q":
          conn.sendall(b"K")
          stop = True
          break
        else:
          conn.sendall(b"E")

  srv.close()
  for p in (SOCKP, META):
    try:
      os.unlink(p)
    except OSError:
      pass


if __name__ == "__main__":
  main()
