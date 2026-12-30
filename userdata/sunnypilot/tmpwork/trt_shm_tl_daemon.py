#!/usr/bin/env python3
"""/dev/shm TensorRT inference daemon for pc_traffic_light / oiv7 obstacle (TRT 8.6.15, py3.8).

Optimizations:
- Pinned /dev/shm via cudaHostRegister + asynchronous H2D/D2H on a non-blocking,
  lowest-priority CUDA stream so advisory detectors never stall the driving BigVIEW GPU path.
- Resilient socket loop: client disconnects/resets never crash the daemon; clean SIGTERM shutdown.
"""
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
cudart.cudaFree.argtypes = [ctypes.c_void_p]
cudart.cudaMemset.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
cudart.cudaMemcpyAsync.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_void_p]
cudart.cudaHostRegister.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint]
cudart.cudaHostUnregister.argtypes = [ctypes.c_void_p]
cudart.cudaDeviceGetStreamPriorityRange.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
cudart.cudaStreamCreateWithFlags.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint]
cudart.cudaStreamCreateWithPriority.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint, ctypes.c_int]
cudart.cudaStreamSynchronize.argtypes = [ctypes.c_void_p]
cudart.cudaStreamDestroy.argtypes = [ctypes.c_void_p]
H2D, D2H = 1, 2
CUDA_STREAM_NON_BLOCKING = 1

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
    off = (off + 255) & ~255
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
  os.fchmod(fd, 0o666)
  os.ftruncate(fd, total)
  mm = mmap.mmap(fd, total, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
  os.close(fd)
  mm.seek(0)
  mm.write(b"\x00" * total)
  buf_addr = ctypes.addressof(ctypes.c_char.from_buffer(mm))

  pinned = False
  if os.environ.get("TRT_PIN_SHM", "1") != "0":
    rc = cudart.cudaHostRegister(ctypes.c_void_p(buf_addr), total, 0)
    if rc == 0:
      pinned = True
    else:
      print(f"[trt_tl] cudaHostRegister skipped (rc={rc}), using pageable DMA", flush=True)

  # Allocate CUDA device buffers
  dptrs = []
  dptr_objs = []
  for b in binfo:
    p = ctypes.c_void_p()
    ck(cudart.cudaMalloc(ctypes.byref(p), b["nbytes"]), f"cudaMalloc {b['name']}")
    ck(cudart.cudaMemset(p, 0, b["nbytes"]), f"cudaMemset {b['name']}")
    dptr_objs.append(p)
    dptrs.append(int(p.value))

  in_items = [(dptr_objs[i], ctypes.c_void_p(buf_addr + b["offset"]), b["nbytes"])
              for i, b in enumerate(binfo) if b["input"]]
  out_items = [(ctypes.c_void_p(buf_addr + b["offset"]), dptr_objs[i], b["nbytes"])
               for i, b in enumerate(binfo) if not b["input"]]

  # Non-blocking lowest-priority stream so driving policy (BigVIEW) keeps GPU priority
  stream = ctypes.c_void_p()
  stream_prio = 0
  least_p, greatest_p = ctypes.c_int(0), ctypes.c_int(0)
  if cudart.cudaDeviceGetStreamPriorityRange(ctypes.byref(least_p), ctypes.byref(greatest_p)) == 0:
    rc_s = cudart.cudaStreamCreateWithPriority(ctypes.byref(stream), CUDA_STREAM_NON_BLOCKING, least_p.value)
    if rc_s == 0:
      stream_prio = least_p.value
    else:
      ck(cudart.cudaStreamCreateWithFlags(ctypes.byref(stream), CUDA_STREAM_NON_BLOCKING), "cudaStreamCreateWithFlags")
  else:
    ck(cudart.cudaStreamCreateWithFlags(ctypes.byref(stream), CUDA_STREAM_NON_BLOCKING), "cudaStreamCreateWithFlags")

  def run_once() -> float:
    t0 = time.perf_counter()
    for dst_dev, src_host, nb in in_items:
      ck(cudart.cudaMemcpyAsync(dst_dev, src_host, nb, H2D, stream), "H2D")
    assert ctx.execute_async_v2(dptrs, stream.value), "execute_async_v2 failed"
    for dst_host, src_dev, nb in out_items:
      ck(cudart.cudaMemcpyAsync(dst_host, src_dev, nb, D2H, stream), "D2H")
    ck(cudart.cudaStreamSynchronize(stream), "sync")
    return (time.perf_counter() - t0) * 1000.0

  # Warmup twice before publishing metadata/socket
  for _ in range(2):
    run_once()

  if os.path.exists(SOCKP):
    os.unlink(SOCKP)
  srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  srv.bind(SOCKP)
  os.chmod(SOCKP, 0o666)
  srv.listen(4)

  meta = {"shm": SHM, "total": total, "sock": SOCKP, "plan": PLAN,
          "pinned": pinned, "stream_priority": stream_prio, "bindings": binfo}
  with open(META + ".tmp", "w", encoding="utf-8") as f:
    json.dump(meta, f)
  os.chmod(META + ".tmp", 0o666)
  os.replace(META + ".tmp", META)
  print(f"[trt_tl] ready plan={PLAN} sock={SOCKP} pinned={pinned} prio={stream_prio} bindings={[(b['name'], b['shape'], b['dtype']) for b in binfo]}", flush=True)

  stop = False
  def _sig(*_):
    nonlocal stop
    stop = True
  signal.signal(signal.SIGTERM, _sig)
  signal.signal(signal.SIGINT, _sig)

  srv.settimeout(1.0)
  try:
    while not stop:
      try:
        conn, _ = srv.accept()
      except socket.timeout:
        continue
      except OSError:
        break
      conn.settimeout(1.0)
      with conn:
        try:
          while not stop:
            try:
              cmd = conn.recv(1)
            except socket.timeout:
              continue
            if not cmd:
              break
            if cmd == b"R":
              ms = run_once()
              conn.sendall(f"K{ms:8.2f}".encode("ascii")[:9])
            elif cmd == b"Q":
              conn.sendall(b"K")
              stop = True
              break
            else:
              conn.sendall(b"E        ")
        except (ConnectionError, BrokenPipeError, OSError) as e:
          print(f"[trt_tl] client disconnected ({type(e).__name__}: {e})", flush=True)
  finally:
    try:
      srv.close()
    except Exception:
      pass
    if pinned:
      try:
        cudart.cudaHostUnregister(ctypes.c_void_p(buf_addr))
      except Exception:
        pass
    try:
      mm.close()
    except Exception:
      pass
    for p in dptr_objs:
      try:
        cudart.cudaFree(p)
      except Exception:
        pass
    try:
      cudart.cudaStreamDestroy(stream)
    except Exception:
      pass
    for p in (SOCKP, META, SHM):
      try:
        os.unlink(p)
      except OSError:
        pass


if __name__ == "__main__":
  main()
