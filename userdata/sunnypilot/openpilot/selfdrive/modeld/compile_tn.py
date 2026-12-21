#!/usr/bin/env python3
"""CUDA folder-model compiler on top of tinygrad_tn (branch tn-pc-rebased-new).

Why this exists: the 12/10 tinygrad_repo snapshot moved the CUDA device onto the HCQ submit
backend (same architecture as the NV ioctl path), and that backend deadlocks executing the
685-kernel BigVIEW graph (host sleeps in the compiled submit program, GPU queue stuck, never
returns). The reference project (github cbwgij1988/tinygrad_repo, branch tn-pc-rebased-new,
vendored as tinygrad_tn/) still ships the classic CUDA backend (plain per-kernel
cuLaunchKernel) and compiles the very same model in minutes with no hang -- that is the chain
the Orin community runs. So CUDA compiles and runs there, while NV/AMD/CL/QCOM stay on
tinygrad_repo untouched.

Run with PYTHONPATH=tinygrad_tn (SConscript does this). This is a thin driver in the spirit of
tinygrad_tn/examples/openpilot/compile3.py plus the openpilot-side artifact format our legacy
worker speaks (see legacy_worker.py / legacy_runner.py):

  <output>.pkl    {"run": TinyJit(dict of outputs), "metadata": artifact_metadata}
  <output>.pkl.json   sidecar: output_slices/output_shapes/input_shapes/input_specs so modeld
                      can wire shm and state ping-pong without unpickling any tinygrad object.

Tunable knobs are the fork's own env vars (e.g. TC_LOCAL_N=2, TC_THIN_UPCAST=131072 for the
tensor-core heuristics); pass them on the command line before python3.

--conv2mm runs the portable protobuf rewrite (emit_onnx_opt.conv2mm_onnx) on the input first:
patchify/1x1 Convs become f32 MatMuls, which the fork's TC heuristics can then use (with
ALLOW_TF32=1 they run on TF32 tensor cores). Requires the `onnx` package; without it a warning
is printed and the original graph compiles unchanged.
"""
import os, sys, pickle, json, time
import numpy as np
from tinygrad import Tensor, TinyJit, Context, GlobalCounters, Device, dtypes
from tinygrad.dtype import _to_np_dtype
from tinygrad.helpers import DEBUG, getenv
from tinygrad.engine.realize import CompiledRunner
from tinygrad.nn.onnx import OnnxRunner, OnnxPBParser

ONNX = sys.argv[1]
OUTPUT = sys.argv[2]
CONV2MM = "--conv2mm" in sys.argv[3:]
if CONV2MM:
  # importable next to this file (SCons does not put the openpilot tree on sys.path here)
  sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
  from emit_onnx_opt import conv2mm_onnx
  rewritten = OUTPUT + ".c2m.onnx"
  if conv2mm_onnx(ONNX, rewritten):
    ONNX = rewritten

def onnx_artifact_metadata(path):
  # top-level scan only (no graph/weights parse)
  parser = OnnxPBParser(path, load_external_data=False)
  metadata, output_shapes = {}, {}
  for field, wire_type in parser._parse_message(parser.reader.len):
    if field == 14:
      entry = parser._parse_StringStringEntryProto()
      metadata[entry['key']] = entry['value']
    elif field == 7:
      for field2, wt2 in parser._parse_message(parser._decode_end_pos()):
        if field2 == 12:
          value = parser._parse_ValueInfoProto()
          output_shapes[value['name']] = value['parsed_type'].shape if value['parsed_type'] is not None else ()
        else: parser.reader.skip_field(wt2)
    else: parser.reader.skip_field(wire_type)
  return metadata, output_shapes

def to_f32(t):
  # float16 model I/O is float32 at the modeld boundary; keep uint8 img/state as-is
  return t.cast('float32') if t.dtype in (dtypes.half, dtypes.float64) else t

def compile(onnx_file):
  run_onnx = OnnxRunner(onnx_file)
  print("loaded model")

  input_shapes = {name: spec.shape for name, spec in run_onnx.graph_inputs.items()}
  input_types = {name: spec.dtype for name, spec in run_onnx.graph_inputs.items()}
  input_types = {k: (dtypes.float32 if v is dtypes.float16 else v) for k, v in input_types.items()}
  # synthetic-input scale: the fp32 exports wanted std=8 (TF32 range headroom). A pure-fp16
  # graph overflows it (attention exp -> inf -> NaN, and the JIT-validity array_equal below
  # fails on NaN!=NaN), so fp16 compiles pass COMPILE_INPUT_SCALE=1.
  scale = getenv("COMPILE_INPUT_SCALE", 8)
  Tensor.manual_seed(100)
  # img and the persistent state queues live on the GPU; the small features stay host-side
  def dev_for(k): return Device.DEFAULT if ('img' in k or k.startswith('state_')) else 'NPY'
  # nav_map/navigation are zero in production (modeld "feed zeros") and the map CNN overflows
  # fp16 on unbounded random rasters, so synthetic inputs mirror production here.
  def synth(k, shp, dts):
    if k in ('nav_map', 'navigation'):
      return np.zeros(shp, dtype=np.float32 if dts is dtypes.float32 else np.float16)
    return Tensor.randn(*shp, dtype=dts).mul(scale).realize().numpy()
  inputs = {k: Tensor(synth(k, shp, input_types[k]), device='NPY') for k, shp in sorted(input_shapes.items())}
  if not getenv("NPY_IMG"):
    inputs = {k: Tensor(v.numpy(), device=dev_for(k)).realize() if dev_for(k) != 'NPY' else v for k, v in inputs.items()}
  print("created tensors")

  # capture EVERY graph output (stateful exports emit next_state_* next to 'outputs'; the
  # modeld ping-pong needs them), all f32 at the boundary
  run_onnx_jit = TinyJit(lambda **kwargs:
                         {k: to_f32(v) for k, v in run_onnx({k: v.to(Device.DEFAULT) for k, v in kwargs.items()}).items()},
                         prune=True)
  for i in range(3):
    GlobalCounters.reset()
    print(f"run {i}")
    with Context(DEBUG=max(DEBUG.value, 2 if i == 2 else 1)):
      ret = {k: v.numpy() for k, v in run_onnx_jit(**inputs).items()}
    if i == 1: test_val = {k: np.copy(v) for k, v in ret.items()}
  print(f"captured {len(run_onnx_jit.captured.jit_cache)} kernels")
  assert ret.keys() == test_val.keys() and all(np.array_equal(test_val[k], ret[k]) for k in ret), "JIT run failed"
  print("jit run validated")

  step_times = []
  for _ in range(20):
    st = time.perf_counter()
    out = run_onnx_jit(**inputs)
    _ = [v.numpy() for v in out.values()]
    step_times.append((time.perf_counter() - st) * 1e3)
  print(f"bench: min {min(step_times):.2f} ms, median {sorted(step_times)[len(step_times)//2]:.2f} ms")

  md_props, out_shapes = onnx_artifact_metadata(onnx_file)
  zero = lambda s: tuple(int(d) if isinstance(d, int) else 0 for d in s)
  artifact_metadata = {
    'output_slices': md_props.get('output_slices', ''),
    'output_shapes': {k: zero(s) for k, s in out_shapes.items()},
    'input_shapes': {k: zero(s) for k, s in input_shapes.items()},
    'input_specs': {k: (zero(input_shapes[k]), np.dtype(_to_np_dtype(input_types[k])).str, dev_for(k))
                    for k in input_shapes},
    'model_checkpoint': md_props.get('model_checkpoint', ''),
    'tinygrad_root': 'tinygrad_tn',  # legacy_runner picks the worker PYTHONPATH off this
  }
  with open(OUTPUT + ".json", "w") as f:
    json.dump(artifact_metadata, f)  # sidecar: readable without unpickling any tinygrad object
  with open(OUTPUT, "wb") as f:
    pickle.dump({'run': run_onnx_jit, 'metadata': artifact_metadata}, f)
  print(f"mdl size is {os.path.getsize(onnx_file)/1e6:.2f}M")
  print(f"pkl size is {os.path.getsize(OUTPUT)/1e6:.2f}M")
  print("**** compile done ****")

if __name__ == '__main__':
  compile(ONNX)
