#!/usr/bin/env python3
# Legacy-tinygrad inference worker for folder models (e.g. BigVIEW) whose pkl artifacts are
# compiled by tinygrad_legacy's compile3.py and can only be unpickled by the old-API tinygrad.
# Spawned by openpilot.selfdrive.modeld.legacy_runner with PYTHONPATH=tinygrad_legacy DEV=CUDA.
#
# Protocol (argv: <pkl> <shm_name> <layout.json>):
#   layout.json  {"inputs": {name: [offset, shape, np_dtype_str]}, "outputs": [offset, count]}
#   stdout: b"READY\n" after warmup, then one byte per frame request:
#   stdin:  b"R" = run one frame (inputs read from shm, 'outputs' head written back to shm)
#           b"S" = zero the persistent state queues
#           b"Q" = exit
# The worker keeps state_img_q / state_feat_q / ... resident on the GPU and feeds each frame's
# next_state_* outputs back in as the next frame's inputs (classic supercombo ping-pong), so
# modeld only ever exchanges the warped image, the small npy inputs and the outputs head.
import os, sys, json, pickle
import numpy as np

def main():
  pkl_path, shm_name, layout_path = sys.argv[1], sys.argv[2], sys.argv[3]
  from multiprocessing import shared_memory
  from tinygrad import Tensor, Device
  assert Device.DEFAULT == 'CUDA', f"legacy worker expects CUDA, got {Device.DEFAULT}"

  bundle = pickle.load(open(pkl_path, 'rb'))
  run = bundle['run'] if isinstance(bundle, dict) else bundle
  pkl_meta = bundle['metadata'] if isinstance(bundle, dict) else {}
  layout = json.load(open(layout_path))
  shm = shared_memory.SharedMemory(name=shm_name)

  dev = Device.DEFAULT
  # state queues never cross shm: names/shapes/devices come from the pkl's own metadata
  state_names = [n for n in pkl_meta['input_specs'] if n.startswith('state_')]
  states = {}
  for name in state_names:
    shape, dtype_str, sdev = pkl_meta['input_specs'][name]
    states[name] = Tensor(np.zeros(shape, dtype=np.dtype(dtype_str)), device=sdev).contiguous().realize()

  def frame():
    inputs = dict(states)
    for name, (off, shape, dt) in layout['inputs'].items():
      if name in states:
        continue
      # .copy(): the JIT takes references to host arrays; shm will be overwritten next frame
      arr = np.frombuffer(shm.buf, dtype=np.dtype(dt), count=int(np.prod(shape)), offset=off).reshape(shape).copy()
      inputs[name] = Tensor(arr, device=(dev if 'img' in name else 'NPY')).contiguous().realize()
    out = run(**inputs)
    out_off, out_count = layout['outputs']
    np.frombuffer(shm.buf, dtype=np.float32, count=out_count, offset=out_off)[:] = out['outputs'].numpy().reshape(-1)
    # ping-pong: next_state_* -> state_* (same-buffer device assign when the state is GPU-resident)
    for name in state_names:
      states[name].assign(out['next_' + name].to(states[name].device)).realize()

  def reset():
    for name in state_names:
      states[name].assign(Tensor(np.zeros(states[name].shape, dtype=states[name].numpy().dtype), device=dev)).realize()

  frame(); frame(); reset()  # warm the JIT (kernel plan realizes on first calls), then start clean
  os.write(1, b"READY\n")
  while (cmd := os.read(0, 1)):
    if cmd == b"R":
      frame()
      os.write(1, b"K")
    elif cmd == b"S":
      reset()
      os.write(1, b"K")
    elif cmd == b"Q":
      break
  shm.close()

if __name__ == '__main__':
  try:
    main()
  except Exception:
    import traceback; traceback.print_exc()
    sys.exit(1)
