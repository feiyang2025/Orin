# TensorRT folder-model runner for BigVIEW-class models (route B runtime).
# Same duck-type as LegacyModelRunner (input_names / step / reset / bundle_like) but the engine
# lives in the /dev/shm RPC daemon (trt_shm_daemon.py, TRT 8.6 + py3.8 because the system python
# has the tensorrt bindings while the repo venv has numpy). The daemon answers "E" to the
# GPU-state probe only on the host-state fallback. With "K" the daemon
# alternates two CUDA graphs and retains recurrent tensors on the GPU.
#
# Selection: set TRT_MODEL_META=/dev/shm/op_trt_big_meta.json (see trt_runner_for below); the
# sidecar pkl json still supplies output_slices/output_shapes so ModelState needs no changes.
import json
import math
import os
import time
from pathlib import Path

import numpy as np

from openpilot.selfdrive.modeld.trt_shm_client import GenericTensorRTRunner

DTYPES = {"FLOAT": np.float32, "HALF": np.float16, "UINT8": np.uint8, "INT8": np.int8, "INT32": np.int32, "BOOL": np.uint8}


class TrtModelRunner:
  def __init__(self, pkl_path: Path, meta_path: str):
    self.meta = json.load(open(pkl_path.with_suffix(pkl_path.suffix + '.json')))
    self.runner = GenericTensorRTRunner(meta_path)
    engine = self.runner.meta
    # Both plans expose the same binding names and shapes. Reject a stale
    # selection before probing the socket or resetting any recurrent state.
    if meta_path == DEFAULT_META and pkl_path.parent.name in DEVICE_PLANS:
      expected = expected_plan_for(pkl_path.parent.name)
      if engine.get("plan") != expected:
        raise RuntimeError(f"TRT engine mismatch for {pkl_path.parent.name}: {engine.get('plan')!r} != {expected!r}")
    self._engine_in = {b['name']: b for b in engine['bindings'] if b['input']}
    missing = [n for n in self.meta['input_specs'] if n not in self._engine_in]
    if missing:
      raise RuntimeError(f"TRT engine is missing model inputs: {missing}")
    # every input the daemon does not own: everything except the recurrent queues (this runner
    # keeps those) and the warped image (step() argument)
    self.input_names = [n for n in self.meta['input_specs'] if not n.startswith('state_') and n != 'new_img']
    out_shape = tuple(self.meta['output_shapes']['outputs'])
    self.output_count = math.prod(out_shape)
    self._out = self.runner.views['outputs'].reshape(-1)
    self._state = [n for n in self._engine_in if n.startswith('state_')]
    self._gpu_state = self.runner.probe_gpu_state()
    print(f"TRT runner engaged: pkl={pkl_path.name} meta={meta_path} gpu_state={self._gpu_state}", flush=True)
    self.reset()

  def step(self, new_img: np.ndarray, inputs: dict[str, np.ndarray]) -> np.ndarray:
    self.runner.write('new_img', new_img)
    for name in self.input_names:
      self.runner.write(name, inputs[name])
    self.runner.run()
    out = self._out[:self.output_count].astype(np.float32, copy=True)
    if not self._gpu_state:
      for name in self._state:  # quantized round-trip like modeld: engine dtypes match both sides
        nxt = self.runner.views['next_' + name]
        cur = self.runner.views[name]
        cur[...] = nxt  # ndarray assignment casts to the view dtype
    return out

  def reset(self) -> None:
    if self._gpu_state:
      self.runner.zero_states()
    else:
      for name in self._state:
        self.runner.views[name].fill(0)

  def close(self) -> None:
    pass

  @property
  def bundle_like(self) -> dict:
    """Shaped like the native (new-tinygrad) oob bundle so ModelState's setup can proceed unchanged."""
    return {'input_specs': {name: (tuple(spec[0]), spec[1], spec[2]) for name, spec in self.meta['input_specs'].items()},
            'metadata': {'metadata': {'output_slices': self.meta['output_slices']},
                         'output_shapes': {k: tuple(v) for k, v in self.meta['output_shapes'].items()}},
            'output_specs': {'outputs': (tuple(self.meta['output_shapes']['outputs']), '<f4', 'CUDA')}}


DEFAULT_META = "/dev/shm/op_trt_big_meta.json"
DEFAULT_SOCKET = "/dev/shm/op_trt_big.sock"
BIGVIEW_PRECISION_PATH = "/applog/sunnypilot/params/d/BigViewPrecision"
BIGVIEW_PLANS = {
  "fp16": "/userdata/sunnypilot/tmpwork/big_fp16_opt.plan",
  "fp32": "/userdata/sunnypilot/tmpwork/big_f32.plan",
}
DEVICE_PLANS = {"BigVIEW": BIGVIEW_PLANS["fp16"],
                "N16_Nav": "/userdata/sunnypilot/tmpwork/n16_fp16_ln32.plan"}


def bigview_precision() -> str:
  try:
    val = Path(BIGVIEW_PRECISION_PATH).read_text(encoding="utf-8").strip().lower()
    if val in BIGVIEW_PLANS:
      return val
  except OSError:
    pass
  return "fp16"


def expected_plan_for(model_name: str | None) -> str | None:
  if model_name == "BigVIEW":
    return BIGVIEW_PLANS[bigview_precision()]
  return DEVICE_PLANS.get(model_name or "")


def trt_runner_for(model_name: str | None):
  """Return the TRT runner when TRT_MODEL_META points at a live daemon meta file, else None."""
  if model_name is None:
    return None
  meta = os.environ.get('TRT_MODEL_META', '')
  if meta == DEFAULT_META and model_name in DEVICE_PLANS:
    # Only during local model startup. The daemon publishes metadata just
    # before binding the socket. Never delay other models or explicit replays.
    deadline = time.monotonic() + 5.
    while not (Path(meta).is_file() and Path(DEFAULT_SOCKET).is_socket()):
      if time.monotonic() >= deadline:
        if model_name == "BigVIEW":
          print("TensorRT not ready, using the BigVIEW legacy runner", flush=True)
          return None
        # N16_Nav has a TRT_ONLY marker instead of a runnable legacy bundle.
        raise RuntimeError(f"TensorRT service not ready for {model_name}")
      time.sleep(.05)
  if not meta or not Path(meta).is_file():
    return None
  from openpilot.selfdrive.modeld.model_registry import get_pkl_path
  pkl = get_pkl_path(model_name)
  if not pkl.with_suffix(pkl.suffix + '.json').is_file():
    return None
  return TrtModelRunner(pkl, meta)
