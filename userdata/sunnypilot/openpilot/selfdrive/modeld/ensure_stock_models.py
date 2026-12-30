#!/usr/bin/env python3
"""Make sure the stock driving pkl + warp match the PC GPU backend.

`SConscript` compiles these at build time.  A source checkout can still hold
artifacts from another machine (or from a CPU-only build), and modeld cannot
load a CPU-compiled pkl on OpenCL/CUDA.  This helper detects the backend tinygrad
will use, checks the device recorded inside each artifact, and rebuilds only the
ones that are missing or stale.  It prints the backend so the caller can export
`DEV` before starting modeld.

Usage:
  DEV=$(python3 -m openpilot.selfdrive.modeld.ensure_stock_models --camera 1920x1080)
"""
import argparse
import io
import os
import pickle
import struct
import subprocess
import sys
from pathlib import Path

MODELS_DIR = Path(__file__).resolve().parent / 'models'
BASEDIR = Path(__file__).resolve().parents[3]
COMPILER_DIR = BASEDIR / 'tinygrad_repo' / 'examples' / 'openpilot'


def _first_device(specs) -> str | None:
  for spec in specs.values():
    if isinstance(spec, (tuple, list)) and len(spec) >= 3:
      return str(spec[2])
  return None


def out_of_band_device(path: Path) -> str | None:
  try:
    with open(path, 'rb') as f:
      size = struct.unpack('<q', f.read(8))[0]
      if not 0 < size < (64 << 20):
        return None
      opcodes = f.read(size)
    unpickler = pickle.Unpickler(io.BytesIO(opcodes))
    unpickler.persistent_load = lambda pid: None
    return _first_device(unpickler.load().get('input_specs', {}))
  except Exception:
    return None


def in_band_device_and_frame_size(path: Path) -> tuple[str | None, int | None]:
  try:
    with open(path, 'rb') as f:
      specs = pickle.load(f).get('input_specs', {})
    dev = _first_device(specs)
    frame_spec = specs.get('input_frame')
    frame_sz = int(frame_spec[0][1]) if isinstance(frame_spec, (tuple, list)) and len(frame_spec) >= 1 and len(frame_spec[0]) == 2 else None
    return dev, frame_sz
  except Exception:
    return None, None


def in_band_device(path: Path) -> str | None:
  return in_band_device_and_frame_size(path)[0]


def _run(cmd: list[str], env: dict[str, str]) -> None:
  print(f"[models] {' '.join(cmd)}", flush=True)
  subprocess.run(cmd, check=True, env=env, cwd=BASEDIR)


def main() -> int:
  parser = argparse.ArgumentParser()
  parser.add_argument('--camera', default='1920x1080', help='camera resolution WxH')
  parser.add_argument('--padded', action='store_true', help='use 32-row aligned padded NV12 (get_nv12_info) instead of tight op-bridge NV12')
  args = parser.parse_args()
  cam_w, cam_h = (int(v) for v in args.camera.lower().split('x'))

  sys.path.insert(0, str(BASEDIR))
  from openpilot.common.transformations.model import MEDMODEL_INPUT_SIZE
  from openpilot.selfdrive.modeld.helpers import _folder_model_device

  backend = os.environ.get('MODEL_BACKEND') or _folder_model_device()
  env = dict(os.environ, DEV=backend, GMMU='0', PYTHONPATH=os.pathsep.join(
    [str(BASEDIR), str(BASEDIR / 'tinygrad_repo'), os.environ.get('PYTHONPATH', '')]))
  os.environ.setdefault('DEV', backend)

  onnx = MODELS_DIR / 'driving_supercombo.onnx'
  pkl = MODELS_DIR / 'driving_tinygrad.pkl'
  stale = (not pkl.exists()) or out_of_band_device(pkl) != backend
  if onnx.exists() and pkl.exists() and onnx.stat().st_mtime > pkl.stat().st_mtime:
    stale = True
  if stale:
    _run([sys.executable, str(COMPILER_DIR / 'compile_onnx.py'), str(onnx), str(pkl),
          '--out-of-band', '--benchmark-runs', '1'], env)
  else:
    print(f"[models] stock driving pkl is {backend} ({pkl.name})", flush=True)

  if args.padded:
    from openpilot.system.camerad.cameras.nv12_info import get_nv12_info
    stride, y_height, uv_height, _ = get_nv12_info(cam_w, cam_h)
    frame_size = stride * (y_height + uv_height)
  else:
    # BYD op-bridge / PC VisionIPC frames are tight NV12 (matches modeld.py frame_copy_size)
    stride, y_height, uv_height = cam_w, cam_h, cam_h // 2
    frame_size = cam_w * cam_h * 3 // 2
  model_w, model_h = MEDMODEL_INPUT_SIZE
  warp = MODELS_DIR / f'driving_warp_{cam_w}x{cam_h}_tinygrad.pkl'
  warp_dev, warp_frame_sz = in_band_device_and_frame_size(warp) if warp.exists() else (None, None)
  warp_stale = (not warp.exists()) or warp_dev != backend or (warp_frame_sz is not None and warp_frame_sz != frame_size)
  if warp_stale:
    _run([sys.executable, str(COMPILER_DIR / 'compile_warp.py'),
          '--frame', f'{cam_w},{cam_h},{stride},{y_height},{uv_height},{frame_size}',
          '--warp-to', f'{model_w}x{model_h}', '--layout', 'yuv420', '--frames', '2',
          '--output', str(warp)], env)
  else:
    print(f"[models] {cam_w}x{cam_h} warp is {backend} frame_size={warp_frame_sz} ({warp.name})", flush=True)

  print(backend)
  return 0


if __name__ == '__main__':
  sys.exit(main())
