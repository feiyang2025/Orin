#!/usr/bin/env python3
"""Precision regression for ONNX variants (fp16 rewrite vs fp32 reference) on the target GPU.

Same acceptance style as the TF32/conv2mm validations: a 6-frame stateful stream through
tinygrad's OnnxRunner (the exact runtime the compiled artifact uses), state ping-pong like
legacy_worker/modeld, cosine per output per frame. The fp32 graph is the numerical baseline
because it is what production runs today; fp16 must match IT, not some external export.

Run (device): PYTHONPATH=tinygrad_tn DEV=CUDA python3 openpilot/selfdrive/modeld/prec_fp16.py \
    <ref.onnx> <variant.onnx> [frames=6]
PASS: every float output of every frame cos >= 0.99999 (u8 states compared as float).
"""
import sys
import numpy as np
from tinygrad import Tensor, Device, dtypes
from tinygrad.nn.onnx import OnnxRunner, OnnxPBParser


def graph_inputs(runner):
  return {name: (spec.shape, spec.dtype) for name, spec in runner.graph_inputs.items()}


def make_feed(shapes, seed=1337, nav_mode='zeros'):
  # Production modeld feeds nav_map/navigation as ZEROS (modeld.py: "feed zeros so the
  # stateful graph still runs"); the real distribution is bounded raster + sparse features.
  # nav_mode='zeros' mirrors production (regression gate), 'randn' is a robustness probe.
  rng = np.random.default_rng(seed)
  feed = {}
  for name, (shape, dts) in shapes.items():
    npd = {dtypes.float32: np.float32, dtypes.float16: np.float16, dtypes.uint8: np.uint8,
           dtypes.int8: np.int8, dtypes.int64: np.int64, dtypes.int32: np.int32}[dts]
    if npd == np.uint8:
      arr = rng.integers(0, 255, size=shape, dtype=np.uint8)
    elif npd == np.float32:
      arr = (rng.standard_normal(shape) * 0.5).astype(np.float32)
    elif npd == np.float16:
      arr = (rng.standard_normal(shape) * 0.5).astype(np.float16)
    else:
      arr = rng.integers(0, 4, size=shape).astype(npd)
    # zero the state queues: streams start from zeros in modeld
    if name.startswith('state_'):
      arr = np.zeros(shape, dtype=npd)
    if name in ('nav_map', 'navigation') and nav_mode == 'zeros':
      arr = np.zeros(shape, dtype=npd)
    feed[name] = arr
  return feed


def run_stream(runner, feed0, frames, dev):
  outs = []
  feed = dict(feed0)
  for f in range(frames):
    # same as compile_tn's OnnxRunner call: everything lands on the compute device first
    tens = {k: Tensor(v, device='NPY').to(dev) for k, v in feed.items() if not k.startswith('_')}
    ret = runner(tens)
    npy = {k: v.numpy() for k, v in ret.items()}
    outs.append(npy)
    for name in feed:
      if name.startswith('state_'):
        nxt = npy['next_' + name]
        feed[name] = nxt.astype(feed[name].dtype, copy=False)  # quantized round-trip like modeld
    if f + 1 < frames and (nav_inject := feed0.get('_nav_inject')) is not None:
      nxt_nav = next(nav_inject, None)
      if nxt_nav is not None:
        for k in ('nav_map', 'navigation'):
          if k in feed:
            feed[k] = nxt_nav[k]
  return outs


def cos(a, b):
  a = a.astype(np.float32).reshape(-1)
  b = b.astype(np.float32).reshape(-1)
  d = np.linalg.norm(a) * np.linalg.norm(b)
  return 1.0 if d == 0 else float(a @ b / d)


def compare(ref_outs, var_outs, tag, gate=True):
  ok = True
  for f, (a, b) in enumerate(zip(ref_outs, var_outs)):
    assert a.keys() == b.keys(), f"output keys differ frame {f}: {set(a) ^ set(b)}"
    for k in sorted(a):
      c, mx = cos(a[k], b[k]), float(np.abs(a[k].astype(np.float32) - b[k].astype(np.float32)).max())
      flag = "" if c >= 0.99999 else f"  <-- {'FAIL' if gate else 'WARN'}"
      ok &= c >= 0.99999
      print(f"{tag} frame {f}  {k:36s} cos {c:.6f}  maxabs {mx:.4g}{flag}", flush=True)
  return ok


def main():
  ref_path, var_path = sys.argv[1], sys.argv[2]
  frames = int(sys.argv[3]) if len(sys.argv) > 3 else 6
  dev = Device.DEFAULT
  ref, var = OnnxRunner(ref_path), OnnxRunner(var_path)
  shapes = graph_inputs(ref)
  rng = np.random.default_rng(7)

  def inject():
    nav = {}
    for name, (shape, dts) in shapes.items():
      if name in ('nav_map', 'navigation'):
        npd = {dtypes.float32: np.float32, dtypes.float16: np.float16}[dts]
        nav[name] = (rng.standard_normal(shape) * 0.5).astype(npd)
    return nav

  # scenario 1 (GATE): production inputs -- nav_map/navigation are zeros in modeld
  print(f"stream: frames={frames} device={dev}", flush=True)
  feed0 = make_feed(shapes)
  ok = compare(run_stream(ref, feed0, frames, dev), run_stream(var, feed0, frames, dev), "zeros")
  # scenario 2 (probe): random nav injected mid-stream; production never feeds this, WARN only
  feed1 = make_feed(shapes)
  feed1['_nav_inject'] = iter([inject() for _ in range(frames)])
  compare(run_stream(ref, feed1, frames, dev), run_stream(var, feed1, frames, dev), "randn", gate=False)
  print("PRECISION: " + ("PASS (all cos >= 0.99999, production-feed scenario)" if ok else "FAIL"))
  sys.exit(0 if ok else 1)


if __name__ == '__main__':
  main()
