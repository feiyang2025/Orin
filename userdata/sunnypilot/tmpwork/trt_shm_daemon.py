#!/usr/bin/env python3
"""/dev/shm TensorRT inference daemon for the BigVIEW/N16 engine (TRT 8.6.15, py3.8).

Speaks the same one-byte RPC protocol as the reference md_v3 trt daemon:
  meta json  {"shm", "total", "sock", "bindings": [{name, dtype, shape, offset, input}]}
  unix socket commands (1 byte each, long-lived connection):
    R  run engine: non-state inputs read from shm, outputs written back;
       reply b"K" + 8-byte ASCII inference ms
    S  GPU-side recurrence probe -> b"K" when S1 GPU-resident ping-pong is active,
       else b"E"
    Z  zero every state_* / next_state_* buffer (GPU + shm) & reset phase -> b"K" + 8B ms
    Q  shut down -> b"K"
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


def _resolve_plan(default_plan: str) -> str:
  try:
    with open("/applog/sunnypilot/params/d/PcModelName", "r", encoding="utf-8") as f:
      name = f.read().strip()
    if name == "N16_Nav":
      cand = "/userdata/sunnypilot/tmpwork/n16_fp16_ln32.plan"
      if os.path.isfile(cand):
        return cand
  except Exception:
    pass
  try:
    with open("/applog/sunnypilot/params/d/BigViewPrecision", "r", encoding="utf-8") as f:
      prec = f.read().strip().lower()
    if prec == "fp32":
      cand = "/userdata/sunnypilot/tmpwork/big_f32.plan"
    elif prec == "fp16":
      cand = "/userdata/sunnypilot/tmpwork/big_fp16_opt.plan"
    else:
      cand = ""
    if cand and os.path.isfile(cand):
      return cand
  except Exception:
    pass
  return default_plan


PLAN = _resolve_plan(sys.argv[1] if len(sys.argv) > 1 else "/userdata/sunnypilot/tmpwork/big_f32.plan")
TAG = "op_trt_big"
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
cudart.cudaMemcpy.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
cudart.cudaMemcpyAsync.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_void_p]
cudart.cudaMemset.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
cudart.cudaHostRegister.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint]
cudart.cudaHostUnregister.argtypes = [ctypes.c_void_p]
cudart.cudaDeviceGetStreamPriorityRange.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
cudart.cudaStreamCreateWithFlags.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint]
cudart.cudaStreamCreateWithPriority.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint, ctypes.c_int]
cudart.cudaStreamDestroy.argtypes = [ctypes.c_void_p]
cudart.cudaStreamBeginCapture.argtypes = [ctypes.c_void_p, ctypes.c_int]
cudart.cudaStreamEndCapture.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
cudart.cudaGraphInstantiate.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
cudart.cudaGraphLaunch.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
cudart.cudaStreamSynchronize.argtypes = [ctypes.c_void_p]
cudart.cudaDeviceSynchronize.argtypes = []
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
  assert engine is not None, "deserialize failed"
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
    binfo.append({"name": engine.get_binding_name(i), "shape": list(shape), "dtype": DT_NAME[tdt],
                  "nbytes": nbytes, "offset": off, "input": engine.binding_is_input(i), "dev": None})
    off += nbytes
  total = (off + 255) & ~255

  fd = os.open(SHM, os.O_CREAT | os.O_RDWR, 0o666)
  os.fchmod(fd, 0o666)
  os.ftruncate(fd, total)
  mm = mmap.mmap(fd, total, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
  os.close(fd)
  base = ctypes.addressof(ctypes.c_char.from_buffer(mm))
  mm.seek(0)
  mm.write(b"\x00" * total)

  pinned = False
  if os.environ.get("TRT_PIN_SHM", "1") != "0":
    rc = cudart.cudaHostRegister(ctypes.c_void_p(base), total, 0)
    if rc == 0:
      pinned = True
      print(f"SHM pinned via cudaHostRegister ({total} bytes)", flush=True)
    else:
      print(f"SHM cudaHostRegister skipped (rc={rc}), using pageable DMA", flush=True)

  for b in binfo:
    dptr = ctypes.c_void_p()
    ck(cudart.cudaMalloc(ctypes.byref(dptr), b["nbytes"]), "cudaMalloc")
    ck(cudart.cudaMemset(dptr, 0, b["nbytes"]), "cudaMemset")
    b["dev"] = dptr
    b["addr"] = base + b["offset"]

  # Pair up recurrent state_* inputs with next_state_* outputs for S1 GPU-resident ping-pong
  by_name = {b["name"]: (i, b) for i, b in enumerate(binfo)}
  state_pairs = []
  for i, b in enumerate(binfo):
    if b["input"] and b["name"].startswith("state_"):
      nxt = by_name.get("next_" + b["name"])
      if nxt is not None and not nxt[1]["input"] and nxt[1]["nbytes"] == b["nbytes"]:
        state_pairs.append((i, nxt[0], b["nbytes"]))

  gpu_state_enabled = bool(state_pairs) and os.environ.get("TRT_GPU_STATE", "1") != "0"
  state_in_idxs = {p[0] for p in state_pairs}
  state_out_idxs = {p[1] for p in state_pairs}
  h2d_list = [b for i, b in enumerate(binfo) if b["input"] and (not gpu_state_enabled or i not in state_in_idxs)]
  d2h_list = [b for i, b in enumerate(binfo) if (not b["input"]) and (not gpu_state_enabled or i not in state_out_idxs)]

  bindings_p0 = [int(b["dev"].value) for b in binfo]
  bindings_p1 = list(bindings_p0)
  for in_idx, out_idx, _ in state_pairs:
    bindings_p1[in_idx], bindings_p1[out_idx] = bindings_p0[out_idx], bindings_p0[in_idx]
  bindings_phases = [bindings_p0, bindings_p1]

  # Create highest-priority non-blocking stream so driving policy preempts advisory obs/tl daemons
  graph_stream = ctypes.c_void_p()
  stream_prio = 0
  least_p, greatest_p = ctypes.c_int(0), ctypes.c_int(0)
  if cudart.cudaDeviceGetStreamPriorityRange(ctypes.byref(least_p), ctypes.byref(greatest_p)) == 0:
    rc_s = cudart.cudaStreamCreateWithPriority(ctypes.byref(graph_stream), CUDA_STREAM_NON_BLOCKING, greatest_p.value)
    if rc_s == 0:
      stream_prio = greatest_p.value
    else:
      ck(cudart.cudaStreamCreateWithFlags(ctypes.byref(graph_stream), CUDA_STREAM_NON_BLOCKING), "streamCreateWithFlags")
  else:
    ck(cudart.cudaStreamCreateWithFlags(ctypes.byref(graph_stream), CUDA_STREAM_NON_BLOCKING), "streamCreateWithFlags")

  graph_execs = [None, None]
  phase = 0

  def zero_all_states():
    nonlocal phase
    for in_idx, out_idx, nb in state_pairs:
      ck(cudart.cudaMemset(binfo[in_idx]["dev"], 0, nb), "memset in")
      ck(cudart.cudaMemset(binfo[out_idx]["dev"], 0, nb), "memset out")
      ctypes.memset(binfo[in_idx]["addr"], 0, nb)
    ck(cudart.cudaDeviceSynchronize(), "sync zero")
    phase = 0

  def run_once():
    nonlocal phase
    cur = phase if gpu_state_enabled else 0
    for b in h2d_list:
      ck(cudart.cudaMemcpyAsync(b["dev"], ctypes.c_void_p(b["addr"]), b["nbytes"], H2D, graph_stream), "H2D")
    t0 = time.perf_counter()
    if graph_execs[cur] is not None:
      ck(cudart.cudaGraphLaunch(graph_execs[cur], graph_stream), "graphLaunch")
    else:
      assert ctx.execute_async_v2(bindings_phases[cur], graph_stream.value), "execute_async_v2 failed"
    for b in d2h_list:
      ck(cudart.cudaMemcpyAsync(ctypes.c_void_p(b["addr"]), b["dev"], b["nbytes"], D2H, graph_stream), "D2H")
    ck(cudart.cudaStreamSynchronize(graph_stream), "sync")
    ms = (time.perf_counter() - t0) * 1e3
    if gpu_state_enabled:
      phase ^= 1
    return ms

  # Warm up context before graph capture
  for _ in range(4):
    run_once()

  if os.environ.get("TRT_CUDA_GRAPH", "1") != "0":
    try:
      n_phases = 2 if gpu_state_enabled else 1
      for p_idx in range(n_phases):
        ck(cudart.cudaStreamBeginCapture(graph_stream, 1), f"beginCapture[{p_idx}]")
        assert ctx.execute_async_v2(bindings_phases[p_idx], graph_stream.value), f"capture[{p_idx}] failed"
        graph = ctypes.c_void_p()
        ck(cudart.cudaStreamEndCapture(graph_stream, ctypes.byref(graph)), f"endCapture[{p_idx}]")
        gexec = ctypes.c_void_p()
        ck(cudart.cudaGraphInstantiate(ctypes.byref(gexec), graph, None, None, 0), f"instantiate[{p_idx}]")
        graph_execs[p_idx] = gexec
      print(f"CUDA graph captured (phases={n_phases}, gpu_state={gpu_state_enabled}, pinned={pinned}, prio={stream_prio})", flush=True)
    except Exception as e:  # noqa: BLE001
      graph_execs = [None, None]
      print(f"CUDA graph capture failed ({e!r}), falling back to execute_async_v2", flush=True)

  zero_all_states()

  meta = {"shm": SHM, "total": total, "sock": SOCKP, "plan": PLAN,
          "gpu_state": gpu_state_enabled, "pinned": pinned, "stream_priority": stream_prio,
          "bindings": [{k: b[k] for k in ("name", "dtype", "shape", "offset", "input")} for b in binfo]}
  with open(META + ".tmp", "w") as f:
    json.dump(meta, f, indent=1)
  os.chmod(META + ".tmp", 0o666)
  os.replace(META + ".tmp", META)

  try:
    os.unlink(SOCKP)
  except FileNotFoundError:
    pass
  srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  srv.bind(SOCKP)
  os.chmod(SOCKP, 0o666)
  srv.listen(4)
  srv.settimeout(1.0)
  print(f"listening {SOCKP} bindings={len(binfo)} total={total} gpu_state={gpu_state_enabled} prio={stream_prio} h2d={sum(b['nbytes'] for b in h2d_list)} d2h={sum(b['nbytes'] for b in d2h_list)}", flush=True)

  stop = False
  def _on_sig(*_):
    nonlocal stop
    stop = True
  signal.signal(signal.SIGTERM, _on_sig)
  signal.signal(signal.SIGINT, _on_sig)

  stats = []

  def note_run(ms):
    stats.append(ms)
    if len(stats) >= 200:
      s = sorted(stats)
      print(f"run stats n={len(stats)} min {s[0]:.2f} med {s[len(s)//2]:.2f} max {s[-1]:.2f} ms", flush=True)
      stats.clear()

  try:
    while not stop:
      try:
        conn, _ = srv.accept()
      except socket.timeout:
        continue
      except OSError:
        break
      print("client connected", flush=True)
      conn.settimeout(1.0)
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
            note_run(ms)
            conn.sendall(b"K" + f"{ms:8.3f}".encode())
          elif cmd == b"S":
            conn.sendall(b"K" if gpu_state_enabled else b"E")
          elif cmd == b"Z":
            t0 = time.perf_counter()
            zero_all_states()
            ms = (time.perf_counter() - t0) * 1e3
            conn.sendall(b"K" + f"{ms:8.3f}".encode())
          elif cmd == b"Q":
            conn.sendall(b"K" + b"    exit")
            print("quit on request", flush=True)
            stop = True
            break
          else:
            conn.sendall(b"ERR      ")
      except (ConnectionError, BrokenPipeError, OSError) as e:
        print("conn closed:", repr(e), flush=True)
      except Exception as e:  # noqa: BLE001
        print("conn error:", repr(e), flush=True)
      finally:
        try:
          conn.close()
        except Exception:
          pass
  finally:
    try:
      srv.close()
    except Exception:
      pass
    if pinned:
      try:
        cudart.cudaHostUnregister(ctypes.c_void_p(base))
      except Exception:
        pass
    try:
      mm.close()
    except Exception:
      pass
    for b in binfo:
      if b["dev"] is not None:
        try:
          cudart.cudaFree(b["dev"])
        except Exception:
          pass
    try:
      cudart.cudaStreamDestroy(graph_stream)
    except Exception:
      pass
    for p in (SOCKP, META, SHM):
      try:
        os.unlink(p)
      except OSError:
        pass


if __name__ == "__main__":
  main()
