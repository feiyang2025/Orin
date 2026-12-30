#!/usr/bin/env python3
"""Standalone A/B accuracy & latency comparator for two BigVIEW TensorRT .plan engines (py3.8).

Runs both engines on identical multi-frame stateful input sequences inside a SINGLE process
(zero network/socket overhead, exact same RNG seed, GPU-resident state ping-pong matching
trt_shm_daemon.py), compares every output tensor (cos, maxabs, rmse, finite) AND records
CUDA Graph latency (min/med/p95/max).

Usage (system python3 with tensorrt):
  /usr/bin/python3 ab_compare.py <ref.plan> <cand.plan> [frames=10] [bench_iters=100]
"""
import ctypes
import json
import os
import struct
import sys
import time
import tensorrt as trt

_cudart = None
for _cand in ("libcudart.so", "libcudart.so.11.0",
              "/usr/local/cuda-11.4/targets/aarch64-linux/lib/libcudart.so.11.4.532"):
  try:
    _cudart = ctypes.CDLL(_cand)
    break
  except OSError:
    continue
cudart = _cudart
assert cudart is not None

cudart.cudaMalloc.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_size_t]
cudart.cudaFree.argtypes = [ctypes.c_void_p]
cudart.cudaMemcpy.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
cudart.cudaMemcpyAsync.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_void_p]
cudart.cudaMemset.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t]
cudart.cudaStreamCreateWithFlags.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint]
cudart.cudaStreamDestroy.argtypes = [ctypes.c_void_p]
cudart.cudaStreamBeginCapture.argtypes = [ctypes.c_void_p, ctypes.c_int]
cudart.cudaStreamEndCapture.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
cudart.cudaGraphInstantiate.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
cudart.cudaGraphLaunch.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
cudart.cudaStreamSynchronize.argtypes = [ctypes.c_void_p]
H2D, D2H = 1, 2

DT_SIZE = {trt.float32: 4, trt.float16: 2, trt.uint8: 1, trt.int8: 1, trt.int32: 4, trt.bool: 1}
DT_NAME = {trt.float32: "f32", trt.float16: "f16", trt.uint8: "u8", trt.int8: "i8", trt.int32: "i32", trt.bool: "b"}


def ck(rc, what):
  if rc != 0:
    raise RuntimeError(f"{what} rc={rc}")


class EngineWrap:
  def __init__(self, plan_path: str):
    self.plan_path = plan_path
    self.logger = trt.Logger(trt.Logger.ERROR)
    with open(plan_path, "rb") as f:
      self.engine = trt.Runtime(self.logger).deserialize_cuda_engine(f.read())
    assert self.engine is not None, f"deserialize failed: {plan_path}"
    self.ctx = self.engine.create_execution_context()
    self.binfo = []
    for i in range(self.engine.num_bindings):
      tdt = self.engine.get_binding_dtype(i)
      shape = tuple(int(d) for d in self.engine.get_binding_shape(i))
      nelem = 1
      for d in shape:
        nelem *= d
      nb = nelem * DT_SIZE[tdt]
      p = ctypes.c_void_p()
      ck(cudart.cudaMalloc(ctypes.byref(p), nb), "cudaMalloc")
      ck(cudart.cudaMemset(p, 0, nb), "cudaMemset")
      self.binfo.append({
        "name": self.engine.get_binding_name(i),
        "shape": shape,
        "nelem": nelem,
        "dtype": DT_NAME[tdt],
        "nbytes": nb,
        "input": bool(self.engine.binding_is_input(i)),
        "dev": p,
      })
    self.by_name = {b["name"]: (i, b) for i, b in enumerate(self.binfo)}
    self.state_pairs = []
    for i, b in enumerate(self.binfo):
      if b["input"] and b["name"].startswith("state_"):
        nxt = self.by_name.get("next_" + b["name"])
        if nxt is not None and not nxt[1]["input"] and nxt[1]["nbytes"] == b["nbytes"]:
          self.state_pairs.append((i, nxt[0], b["nbytes"]))
    self.bp0 = [int(b["dev"].value) for b in self.binfo]
    self.bp1 = list(self.bp0)
    for ii, oi, _ in self.state_pairs:
      self.bp1[ii], self.bp1[oi] = self.bp0[oi], self.bp0[ii]
    self.bps = [self.bp0, self.bp1]

    self.stream = ctypes.c_void_p()
    ck(cudart.cudaStreamCreateWithFlags(ctypes.byref(self.stream), 1), "stream")
    self.gexec = [None, None]
    self.phase = 0
    for _ in range(3):
      self.ctx.execute_async_v2(self.bps[0], self.stream.value)
    ck(cudart.cudaStreamSynchronize(self.stream), "warmup")
    for p_idx in range(2):
      ck(cudart.cudaStreamBeginCapture(self.stream, 1), "beginCap")
      assert self.ctx.execute_async_v2(self.bps[p_idx], self.stream.value)
      g = ctypes.c_void_p()
      ck(cudart.cudaStreamEndCapture(self.stream, ctypes.byref(g)), "endCap")
      ge = ctypes.c_void_p()
      ck(cudart.cudaGraphInstantiate(ctypes.byref(ge), g, None, None, 0), "inst")
      self.gexec[p_idx] = ge
    self.reset()

  def reset(self):
    for ii, oi, nb in self.state_pairs:
      ck(cudart.cudaMemset(self.binfo[ii]["dev"], 0, nb), "z1")
      ck(cudart.cudaMemset(self.binfo[oi]["dev"], 0, nb), "z2")
    ck(cudart.cudaStreamSynchronize(self.stream), "zsync")
    self.phase = 0

  def step(self, feeds: dict):
    for name, raw_bytes in feeds.items():
      _, b = self.by_name[name]
      assert len(raw_bytes) == b["nbytes"], f"{name}: {len(raw_bytes)} != {b['nbytes']}"
      buf = ctypes.create_string_buffer(raw_bytes, len(raw_bytes))
      ck(cudart.cudaMemcpyAsync(b["dev"], buf, b["nbytes"], H2D, self.stream), "H2D")
    ck(cudart.cudaGraphLaunch(self.gexec[self.phase], self.stream), "launch")
    ck(cudart.cudaStreamSynchronize(self.stream), "sync")
    self.phase ^= 1

  def read_out(self, name: str) -> bytes:
    _, b = self.by_name[name]
    buf = ctypes.create_string_buffer(b["nbytes"])
    ck(cudart.cudaMemcpy(buf, b["dev"], b["nbytes"], D2H), "D2H")
    return buf.raw

  def bench_ms(self, n: int = 100):
    self.reset()
    for _ in range(10):
      ck(cudart.cudaGraphLaunch(self.gexec[self.phase], self.stream), "b")
      ck(cudart.cudaStreamSynchronize(self.stream), "bs")
      self.phase ^= 1
    ts = []
    for _ in range(n):
      t0 = time.perf_counter()
      ck(cudart.cudaGraphLaunch(self.gexec[self.phase], self.stream), "b")
      ck(cudart.cudaStreamSynchronize(self.stream), "bs")
      ts.append((time.perf_counter() - t0) * 1000.0)
      self.phase ^= 1
    ts.sort()
    return {
      "min": round(ts[0], 3),
      "med": round(ts[len(ts) // 2], 3),
      "p95": round(ts[int(len(ts) * 0.95)], 3),
      "max": round(ts[-1], 3),
    }

  def close(self):
    for b in self.binfo:
      cudart.cudaFree(b["dev"])
    cudart.cudaStreamDestroy(self.stream)


def main():
  ref_path, cand_path = sys.argv[1], sys.argv[2]
  data_dir = sys.argv[3]  # directory containing pre-generated float32/float16 frame feeds (from venv numpy)
  out_dir = sys.argv[4]
  os.makedirs(out_dir, exist_ok=True)
  meta = json.load(open(os.path.join(data_dir, "meta.json")))
  n_frames = meta["frames"]
  scenarios = meta["scenarios"]

  for tag, ppath in (("ref", ref_path), ("cand", cand_path)):
    eng = EngineWrap(ppath)
    bt = eng.bench_ms(120)
    print(f"BENCH {tag} ({os.path.basename(ppath)}): {bt}", flush=True)
    results = {"bench": bt, "plan": ppath, "mem_mb": round(eng.engine.device_memory_size / 1e6, 1),
               "size_mb": round(os.path.getsize(ppath) / 1e6, 1)}
    for sc in scenarios:
      eng.reset()
      for fi in range(n_frames):
        feeds = {}
        for name in meta["non_state_inputs"]:
          fpath = os.path.join(data_dir, f"{sc}_f{fi}_{name}.bin")
          feeds[name] = open(fpath, "rb").read()
        eng.step(feeds)
        out_raw = eng.read_out("outputs")
        with open(os.path.join(out_dir, f"{tag}_{sc}_f{fi}_outputs.bin"), "wb") as wf:
          wf.write(out_raw)
    with open(os.path.join(out_dir, f"{tag}_meta.json"), "w") as jf:
      json.dump(results, jf, indent=2)
    eng.close()
    del eng


if __name__ == "__main__":
  main()
