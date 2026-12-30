#!/usr/bin/env python3
"""Build a BigVIEW FP16 engine with exact FP32 precision constraints via TensorRT 8.6 Python API.

Usage:
  /usr/bin/python3 build_hybrid.py <in.onnx> <fp32_names.json> <out.plan> [timing.cache]
"""
import json
import os
import sys
import time
import tensorrt as trt


def main():
  onnx_path, names_json, out_plan = sys.argv[1], sys.argv[2], sys.argv[3]
  cache_path = sys.argv[4] if len(sys.argv) > 4 else "/applog/sunnypilot/trt_opt/timing.cache"
  fp32_names = set(json.load(open(names_json)))
  obey = "--obey" in sys.argv[5:]

  t0 = time.monotonic()
  logger = trt.Logger(trt.Logger.INFO)
  builder = trt.Builder(logger)
  network = builder.create_network(1 << int(trt.NetworkDefinitionCreationFlag.EXPLICIT_BATCH))
  parser = trt.OnnxParser(network, logger)

  print(f"[build] parsing {onnx_path} ...", flush=True)
  with open(onnx_path, "rb") as f:
    raw = f.read()
  if not parser.parse(raw):
    for i in range(parser.num_errors):
      print("PARSE ERR:", parser.get_error(i), flush=True)
    raise SystemExit(1)
  print(f"[build] parsed in {time.monotonic()-t0:.1f}s, num_layers={network.num_layers}", flush=True)

  # Apply FP32 precision + FP32 output types to exact matching layers (NEVER Cast/Bool/Int!)
  matched = 0
  skipped_int = 0
  for i in range(network.num_layers):
    layer = network.get_layer(i)
    nm = layer.name
    # Handle TRT parser naming (exact match or prefix before '/')
    if nm in fp32_names or any(nm.startswith(fn + "_") or fn == nm for fn in () ):
      pass
    if nm not in fp32_names:
      continue
    if layer.type in (trt.LayerType.CONSTANT, trt.LayerType.CAST, trt.LayerType.SHUFFLE,
                      trt.LayerType.CONCATENATION, trt.LayerType.SLICE, trt.LayerType.GATHER,
                      trt.LayerType.IDENTITY, trt.LayerType.SHAPE):
      continue
    # Only pin float tensors to FP32
    has_float_out = False
    for o_idx in range(layer.num_outputs):
      ot = layer.get_output(o_idx).dtype
      if ot in (trt.float32, trt.float16):
        has_float_out = True
    if not has_float_out:
      skipped_int += 1
      continue
    layer.precision = trt.float32
    for o_idx in range(layer.num_outputs):
      ot = layer.get_output(o_idx).dtype
      if ot in (trt.float32, trt.float16):
        layer.set_output_type(o_idx, trt.float32)
    matched += 1
  print(f"[build] pinned {matched}/{len(fp32_names)} layers to FP32 (skipped_int={skipped_int}, obey={obey})", flush=True)

  # Quick check: also warn if any requested layer name was never seen verbatim
  net_names = {network.get_layer(i).name for i in range(network.num_layers)}
  missing = [n for n in sorted(fp32_names) if n not in net_names]
  print(f"[build] exact-name misses: {len(missing)} sample={missing[:8]}", flush=True)

  config = builder.create_builder_config()
  config.set_flag(trt.BuilderFlag.FP16)
  if obey:
    config.set_flag(trt.BuilderFlag.OBEY_PRECISION_CONSTRAINTS)
  else:
    config.set_flag(trt.BuilderFlag.PREFER_PRECISION_CONSTRAINTS)
  config.builder_optimization_level = 3

  # Load/save global timing cache
  cache_bytes = b""
  if os.path.isfile(cache_path):
    cache_bytes = open(cache_path, "rb").read()
    print(f"[build] loaded timing cache {cache_path} ({len(cache_bytes)} B)", flush=True)
  tcache = config.create_timing_cache(cache_bytes)
  config.set_timing_cache(tcache, ignore_mismatch=False)

  t1 = time.monotonic()
  print(f"[build] building serialized engine -> {out_plan} ...", flush=True)
  plan = builder.build_serialized_network(network, config)
  if plan is None:
    raise RuntimeError("build_serialized_network returned None!")
  with open(out_plan, "wb") as wf:
    wf.write(plan)
  with open(cache_path, "wb") as cf:
    cf.write(tcache.serialize())
  print(f"[build] DONE in {time.monotonic()-t1:.1f}s (total {time.monotonic()-t0:.1f}s), size={os.path.getsize(out_plan)/1e6:.1f} MB", flush=True)


if __name__ == "__main__":
  main()
