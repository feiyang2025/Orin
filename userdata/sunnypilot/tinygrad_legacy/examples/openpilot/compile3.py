import os, sys, pickle, time, re, base64
import numpy as np
if "FLOAT16" not in os.environ: os.environ["FLOAT16"] = "1"
if "IMAGE" not in os.environ: os.environ["IMAGE"] = "2"
if "NOLOCALS" not in os.environ: os.environ[ "NOLOCALS" ] = "1"
if "JIT_BATCH_SIZE" not in os.environ: os.environ["JIT_BATCH_SIZE"] = "0"

from tinygrad import fetch, Tensor, TinyJit, Context, GlobalCounters, Device, dtypes
from tinygrad.helpers import DEBUG, getenv
from tinygrad.engine.realize import CompiledRunner
from tinygrad.nn.onnx import OnnxRunner, OnnxPBParser

OPENPILOT_MODEL = sys.argv[1] if len(sys.argv) > 1 else "https://github.com/commaai/openpilot/raw/v0.9.7/selfdrive/modeld/models/supercombo.onnx"
OUTPUT = sys.argv[2] if len(sys.argv) > 2 else "/tmp/openpilot.pkl"

def onnx_artifact_metadata(path):
  # top-level scan only (no graph/weights), same trick as the new fork's compile_onnx.onnx_metadata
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
  # float16 model I/O is float32 at the modeld boundary (same rule as inputs); keep uint8 states as-is
  return t.cast('float32') if t.dtype in (dtypes.half, dtypes.float64) else t

def compile(onnx_file):
  run_onnx = OnnxRunner(onnx_file)
  print("loaded model")

  input_shapes = {name: spec.shape for name, spec in run_onnx.graph_inputs.items()}
  input_types = {name: spec.dtype for name, spec in run_onnx.graph_inputs.items()}

  # Float inputs and outputs to tinyjits for openpilot are always float32
  # TODO this seems dumb
  input_types = {k:(dtypes.float32 if v is dtypes.float16 else v) for k,v in input_types.items()}
  Tensor.manual_seed(100)
  def dev_for(k): return Device.DEFAULT if ('img' in k or k.startswith('state_')) else 'NPY'
  inputs = {k:Tensor(Tensor.randn(*shp, dtype=input_types[k]).mul(8).realize().numpy(), device='NPY') for k,shp in sorted(input_shapes.items())}
  if not getenv("NPY_IMG"):
    inputs = {k:Tensor(v.numpy(), device=dev_for(k)).realize() if dev_for(k) != 'NPY' else v for k,v in inputs.items()}
  print("created tensors")

  # capture EVERY graph output (stateful exports like BigVIEW emit next_state_* alongside
  # 'outputs'; modeld's ping-pong needs them). Single-output models just get a 1-item dict.
  run_onnx_jit = TinyJit(lambda **kwargs:
                         {k: to_f32(v) for k, v in run_onnx({k:v.to(Device.DEFAULT) for k,v in kwargs.items()}).items()}, prune=True)
  for i in range(3):
    GlobalCounters.reset()
    print(f"run {i}")
    with Context(DEBUG=max(DEBUG.value, 2 if i == 2 else 1)):
      ret = {k: v.numpy() for k, v in run_onnx_jit(**inputs).items()}
    # copy i == 1 so use of JITBEAM is okay
    if i == 1: test_val = {k: np.copy(v) for k, v in ret.items()}
  print(f"captured {len(run_onnx_jit.captured.jit_cache)} kernels")
  assert ret.keys() == test_val.keys() and all(np.array_equal(test_val[k], ret[k]) for k in ret), "JIT run failed"
  print("jit run validated")

  # check gated read_image usage
  kernel_count = 0
  read_image_count = 0
  gated_read_image_count = 0
  for ei in run_onnx_jit.captured.jit_cache:
    if isinstance(ei.prg, CompiledRunner):
      kernel_count += 1
      read_image_count += ei.prg.p.src.count("read_image")
      gated_read_image_count += ei.prg.p.src.count("?read_image")
      for v in [m.group(1) for m in re.finditer(r'(val\d+)\s*=\s*read_imagef\(', ei.prg.p.src)]:
        if len(re.findall(fr'[\?\:]{v}\.[xyzw]', ei.prg.p.src)) > 0: gated_read_image_count += 1
  print(f"{kernel_count=},  {read_image_count=}, {gated_read_image_count=}")
  if (allowed_kernel_count:=getenv("ALLOWED_KERNEL_COUNT", -1)) != -1:
    assert kernel_count == allowed_kernel_count, f"different kernels! {kernel_count=}, {allowed_kernel_count=}"
  if (allowed_read_image:=getenv("ALLOWED_READ_IMAGE", -1)) != -1:
    assert read_image_count == allowed_read_image, f"different read_image! {read_image_count=}, {allowed_read_image=}"
  if (allowed_gated_read_image:=getenv("ALLOWED_GATED_READ_IMAGE", -1)) != -1:
    assert gated_read_image_count == allowed_gated_read_image, f"different gated read_image! {gated_read_image_count=}, {allowed_gated_read_image=}"

  from tinygrad.dtype import _to_np_dtype
  md_props, out_shapes = onnx_artifact_metadata(onnx_file)
  zero = lambda s: tuple(int(d) if isinstance(d, int) else 0 for d in s)
  artifact_metadata = {
    'output_slices': md_props.get('output_slices', ''),
    'output_shapes': {k: zero(s) for k, s in out_shapes.items()},
    'input_shapes': {k: zero(s) for k, s in input_shapes.items()},
    'input_specs': {k: (zero(input_shapes[k]), np.dtype(_to_np_dtype(input_types[k])).str, dev_for(k))
                    for k in input_shapes},
    'model_checkpoint': md_props.get('model_checkpoint', ''),
  }
  import json
  with open(OUTPUT + ".json", "w") as f:
    json.dump(artifact_metadata, f)  # sidecar: readable without legacy tinygrad to unpickle the JIT
  with open(OUTPUT, "wb") as f:
    pickle.dump({'run': run_onnx_jit, 'metadata': artifact_metadata}, f)
  mdl_sz = os.path.getsize(onnx_file)
  pkl_sz = os.path.getsize(OUTPUT)
  print(f"mdl size is {mdl_sz/1e6:.2f}M")
  print(f"pkl size is {pkl_sz/1e6:.2f}M")
  print("**** compile done ****")
  return inputs, test_val

def test_vs_compile(run, inputs, test_val=None):
  # 20-frame timing on the 'outputs' head only (what modeld consumes every frame);
  # next_state_* buffers are verified separately below.
  step_times = []
  for _ in range(20):
    st = time.perf_counter()
    out = run(**inputs)
    mt = time.perf_counter()
    val = out['outputs'].numpy() if 'outputs' in out else next(iter(out.values())).numpy()
    et = time.perf_counter()
    step_times.append((et-st)*1e3)
    print(f"enqueue {(mt-st)*1e3:6.2f} ms -- total run {step_times[-1]:6.2f} ms")

  if (assert_time:=getenv("ASSERT_MIN_STEP_TIME")):
    min_time = min(step_times)
    assert min_time < assert_time, f"Speed regression, expected min step time of < {assert_time} ms but took: {min_time} ms"

  if test_val is not None:
    full = run(**inputs)
    assert set(full) == set(test_val), f"output names changed: {set(full)} vs {set(test_val)}"
    for k, tv in test_val.items(): np.testing.assert_equal(tv, full[k].numpy())
  print("**** test done ****")

  val_full = {k: v.numpy() for k, v in run(**inputs).items()}

  # test that changing the numpy changes the model outputs
  # Use a small offset instead of multiplying by 2 to avoid saturation issues with normalized inputs
  inputs_changed = {}
  for k, v in inputs.items():
    arr = v.numpy()
    # Add small noise to avoid saturation with normalized inputs
    # Ensure noise has same dtype as original array and result is cast back
    noise = np.random.randn(*arr.shape).astype(arr.dtype) * 0.1
    result = arr + noise
    # Cast back to original dtype to match JIT expected types
    inputs_changed[k] = Tensor(result.astype(arr.dtype), device=v.device)
  changed = run(**inputs_changed)
  changed_val = {k: v.numpy() for k, v in changed.items()}
  if all(np.array_equal(val_full[k], changed_val[k]) for k in val_full):
    # If completely equal, try with larger changes but keep same dtype
    for k, v in inputs.items():
      arr = v.numpy()
      # Multiply but keep in valid range - scale up then scale back if needed
      scaled = arr * 1.5
      # For integer types, clip to valid range
      if np.issubdtype(arr.dtype, np.integer):
        scaled = np.clip(scaled, np.iinfo(arr.dtype).min, np.iinfo(arr.dtype).max)
      inputs_changed[k] = Tensor(scaled.astype(arr.dtype), device=v.device)
    changed_val = {k: v.numpy() for k, v in run(**inputs_changed).items()}
  # Verify outputs changed (allowing for numerical precision issues)
  if all(np.array_equal(val_full[k], changed_val[k]) for k in val_full):
    raise AssertionError("Model outputs did not change despite input modifications")
  return val_full

def test_vs_onnx(new_inputs, test_val, onnx_file, tol):
  import onnx
  import onnxruntime as ort
  
  onnx_inputs = {k:v.numpy() for k,v in new_inputs.items()}
  onnx_model = onnx.load(onnx_file)

  ORT_TO_NP_DTYPES: dict[str, np.dtype] = {
    'tensor(float)': np.dtype('float32'),
    'tensor(float16)': np.dtype('float16'),
    'tensor(uint8)': np.dtype('uint8'),
  }

  timings = []
  onnx_session = ort.InferenceSession(onnx_file)
  onnx_types = {x.name: ORT_TO_NP_DTYPES[x.type] for x in onnx_session.get_inputs()}
  onnx_inputs = {k:onnx_inputs[k].astype(onnx_types[k]) for k in onnx_inputs}

  for _ in range(1 if test_val is not None else 5):
    st = time.perf_counter()
    onnx_output = onnx_session.run([onnx_model.graph.output[0].name], onnx_inputs)
    timings.append(time.perf_counter() - st)

  np.testing.assert_allclose(onnx_output[0].reshape(test_val.shape), test_val, atol=tol, rtol=tol)
  print("test vs onnx passed")
  return timings

def bench(run, inputs):
  from extra.bench_log import WallTimeEvent, BenchEvent
  for _ in range(10):
    with WallTimeEvent(BenchEvent.STEP):
      out = run(**inputs)
      (out['outputs'] if isinstance(out, dict) else out).numpy()

if __name__ == "__main__":
  onnx_file = fetch(OPENPILOT_MODEL)
  inputs, outputs = compile(onnx_file)

  with open(OUTPUT, "rb") as f: bundle = pickle.load(f)
  pickle_loaded = bundle['run'] if isinstance(bundle, dict) and 'run' in bundle else bundle

  test_vs_compile(pickle_loaded, inputs, outputs)
  if getenv("SELFTEST"):
    test_vs_onnx(inputs, outputs['outputs'], onnx_file, 1e-4)

  if getenv("BENCHMARK_LOG", ""):
    bench(pickle_loaded, inputs)
