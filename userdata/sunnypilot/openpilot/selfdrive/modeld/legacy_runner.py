# Client side of the legacy-tinygrad folder-model runtime (see legacy_worker.py for the protocol).
# Client side of the second-tinygrad folder-model runtime (see legacy_worker.py for the protocol).
# CUDA builds compile BigVIEW-class models through tinygrad_tn (classic CUDA backend, compile_tn.py,
# see modeld/SConscript) because the main tinygrad_repo deadlocks executing that graph on its
# HCQ-CUDA backend; the pkl only that fork can unpickle, so inference runs in a worker subprocess
# with PYTHONPATH=<fork> (sidecar json "tinygrad_root" picks it; absent means tinygrad_legacy,
# the old-API route) and frames/state cross through shared memory. This module deliberately
# imports no tinygrad: it runs inside modeld, which lives in the main-tinygrad world.
import atexit
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from multiprocessing import shared_memory
from pathlib import Path

import numpy as np

from openpilot.common.basedir import BASEDIR

SHM_ALIGN = 64

def _round_up(n: int, a: int) -> int:
  return (n + a - 1) // a * a

class LegacyModelRunner:
  def __init__(self, pkl_path: Path):
    self.meta = json.load(open(pkl_path.with_suffix(pkl_path.suffix + '.json')))
    specs = self.meta['input_specs']  # name -> [shape, np dtype str, device]
    self.state_names = [n for n in specs if n.startswith('state_')]
    out_shape = tuple(self.meta['output_shapes']['outputs'])
    self.output_count = math.prod(out_shape)

    offset = 0
    self._layout = {'inputs': {}, 'outputs': [0, self.output_count]}
    for name in sorted(specs):
      shape, dtype_str, _ = specs[name]
      if name.startswith('state_'):
        continue
      self._layout['inputs'][name] = [offset, list(shape), np.dtype(dtype_str).str]
      offset += _round_up(int(np.prod(shape)) * np.dtype(dtype_str).itemsize, SHM_ALIGN)
    self._layout['outputs'][0] = offset
    total = offset + _round_up(self.output_count * 4, SHM_ALIGN)

    self.input_names = [n for n in self._layout['inputs'] if n != 'new_img']
    self._model_inputs = self.input_names

    self._shm = shared_memory.SharedMemory(create=True, size=total)
    self._views = {name: np.ndarray(shape, dtype=np.dtype(dt), buffer=self._shm.buf, offset=off)
                   for name, (off, shape, dt) in self._layout['inputs'].items()}
    self._out = np.ndarray((self.output_count,), dtype=np.float32, buffer=self._shm.buf, offset=self._layout['outputs'][0])

    layout_file = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
    json.dump(self._layout, layout_file)
    layout_file.close()
    self._layout_path = layout_file.name

    # which vendored tinygrad unpickles this pkl: the sidecar records it (tinygrad_tn for the
    # tn-pc-rebased-new classic-CUDA chain, compile_tn.py; default tinygrad_legacy for old pkls)
    legacy_root = Path(BASEDIR) / self.meta.get('tinygrad_root', 'tinygrad_legacy')
    worker = Path(__file__).resolve().parent / 'legacy_worker.py'
    # always run the worker under the repo venv (tinygrad_legacy's deps live there), even when
    # the client was started from another interpreter (e.g. an onnxruntime benchmark venv)
    worker_python = Path(BASEDIR) / '.venv' / 'bin' / 'python3'
    env = dict(os.environ, PYTHONPATH=str(legacy_root), DEV='CUDA')
    self._proc = subprocess.Popen([str(worker_python if worker_python.is_file() else sys.executable),
                                   '-u', str(worker), str(pkl_path), self._shm.name, layout_file.name],
                                  cwd=BASEDIR, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    atexit.register(self.close)
    ready = self._proc.stdout.readline()
    if ready != b'READY\n':
      detail = self._proc.stdout.read().decode(errors='replace')[-2000:]
      raise RuntimeError(f"legacy model worker failed to start ({ready!r}); worker output:\n{detail}")

  def step(self, new_img: np.ndarray, inputs: dict[str, np.ndarray]) -> np.ndarray:
    self._views['new_img'][:] = new_img
    for name in self._model_inputs:
      self._views[name][:] = inputs[name]
    self._proc.stdin.write(b'R')
    self._proc.stdin.flush()
    self._ack()
    return self._out.copy()

  def reset(self) -> None:
    self._proc.stdin.write(b'S')
    self._proc.stdin.flush()
    self._ack()

  def _ack(self, timeout_s: float = 300.0) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
      b = self._proc.stdout.read(1)
      if b == b'K':
        return
      if b == b'' or time.monotonic() > deadline:
        detail = self._proc.stdout.read().decode(errors='replace')[-2000:]
        raise RuntimeError(f"legacy model worker died (rc={self._proc.poll()}): {detail}")

  def close(self) -> None:
    atexit.unregister(self.close)
    try:
      if self._proc.poll() is None:
        self._proc.stdin.write(b'Q')
        self._proc.stdin.flush()
        self._proc.wait(timeout=10)
    except Exception:
      self._proc.kill()
    try:
      os.unlink(self._layout_path)
    except OSError:
      pass
    self._shm.close()
    try:
      self._shm.unlink()
    except FileNotFoundError:
      pass

  @property
  def bundle_like(self) -> dict:
    """Shaped like the native (new-tinygrad) oob bundle so ModelState's setup can proceed unchanged."""
    return {'input_specs': {name: (tuple(spec[0]), spec[1], spec[2]) for name, spec in self.meta['input_specs'].items()},
            'metadata': {'metadata': {'output_slices': self.meta['output_slices']},
                         'output_shapes': {k: tuple(v) for k, v in self.meta['output_shapes'].items()}},
            'output_specs': {'outputs': (tuple(self.meta['output_shapes']['outputs']), '<f4', 'CUDA')}}

def legacy_runner_for(model_name: str | None):
  """Return a runner when the selected model's artifact is a legacy compile3 bundle (sidecar json
  next to the pkl), else None. Only PC/CUDA folder models compile that way; AMD/CL keep the
  native in-process path."""
  if model_name is None:
    return None
  from openpilot.selfdrive.modeld.model_registry import get_pkl_path
  pkl = get_pkl_path(model_name)
  if not pkl.with_suffix(pkl.suffix + '.json').is_file():
    return None
  return LegacyModelRunner(pkl)
