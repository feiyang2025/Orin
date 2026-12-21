#!/usr/bin/env python3
"""Standalone inference bench for compiled CUDA folder models (no recompile, no stack).

Loads a compile_tn.py artifact (<model>_tinygrad.pkl + .json sidecar) and runs frames through
the SAME ping-pong loop legacy_worker.py uses in production (GPU-resident state queues,
next_state_* assigned back), timing each frame end-to-end including output sync. Numbers are
directly comparable to the compile-time bench line and to modeld's modelExecutionTime.

Run on the device with the tinygrad_tn interpreter env compile_tn.py needs (DEV=CUDA; kernels
are precompiled in the pkl, so nvrtc/clang are NOT used at load time):

  PYTHONPATH=tinygrad_tn DEV=CUDA ./.venv/bin/python3 \
    openpilot/selfdrive/modeld/bench_tn.py \
    openpilot/selfdrive/modeld/models/BigVIEW/BigVIEW_tinygrad.pkl [frames]
"""
import sys, os, time, pickle, statistics
import numpy as np
from tinygrad import Tensor, Device


def main():
  pkl_path = sys.argv[1]
  frames = int(sys.argv[2]) if len(sys.argv) > 2 else 20
  dev = Device.DEFAULT
  assert dev == 'CUDA', f"folder-model bench expects CUDA, got {dev}"

  bundle = pickle.load(open(pkl_path, 'rb'))
  assert isinstance(bundle, dict) and 'run' in bundle, f"{pkl_path}: not a compile_tn bundle"
  run, meta = bundle['run'], bundle['metadata']
  specs = meta['input_specs']  # name -> (shape, np dtype str, compile-time device)

  # same placement rule as legacy_worker: img + persistent state queues live on the GPU
  def on_gpu(name): return 'img' in name or name.startswith('state_')
  inputs, states = {}, {}
  for name, (shape, dt_str, _sdev) in specs.items():
    dtype = np.dtype(dt_str)
    if name.startswith('state_'):
      arr = np.zeros(shape, dtype=dtype)
    elif dtype.kind in 'fiu':
      arr = np.random.randint(0, 8, shape).astype(dtype)
    else:
      arr = np.random.randn(*shape).astype(dtype)
    t = Tensor(arr, device=(dev if on_gpu(name) else 'NPY'))
    t = t.contiguous().realize()
    (states if name.startswith('state_') else inputs)[name] = t

  def frame():
    out = run(**{**inputs, **states})
    for name, st in states.items():
      st.assign(out['next_' + name].to(st.device)).realize()
    return out

  frame(); frame()  # warm the JIT plan, then start clean (matches legacy_worker startup)
  times = []
  for _ in range(frames):
    st_ = time.perf_counter()
    out = frame()
    _ = [v.numpy() for v in out.values()]  # full sync, like the modeld frame boundary
    times.append((time.perf_counter() - st_) * 1e3)
  times.sort()
  print(f"{os.path.basename(pkl_path)}: device={dev} frames={frames} "
        f"min {times[0]:.2f} ms, median {statistics.median(times):.2f} ms, "
        f"p95 {times[min(len(times) - 1, int(len(times) * 0.95))]:.2f} ms, max {times[-1]:.2f} ms")

  # GPU-busy vs wall split: GlobalCounters accumulates real kernel time across the whole
  # process; snapshot-difference over a measured window tells whether we are GPU-bound
  # (kernels_sum ~= wall) or launch/sync bound (kernels_sum << wall).
  from tinygrad import GlobalCounters
  t0, ops0, k0 = GlobalCounters.time_sum_s, GlobalCounters.global_ops, GlobalCounters.kernel_count
  w0 = time.perf_counter()
  out = frame(); [v.numpy() for v in out.values()]
  wall = (time.perf_counter() - w0) * 1e3
  dt = (GlobalCounters.time_sum_s - t0) * 1e3
  dk = GlobalCounters.kernel_count - k0
  dops = GlobalCounters.global_ops - ops0
  print(f"one frame: wall {wall:.2f} ms, kernels_sum {dt:.2f} ms ({dk} kernels), "
        f"ops {dops/1e9:.2f} GFLOP -> GPU-avg {dops/1e9/(dt/1e3):.1f} GFLOPS, "
        f"gap {wall - dt:.2f} ms ({(wall - dt) / wall * 100:.0f}% of wall)")


if __name__ == '__main__':
  main()
