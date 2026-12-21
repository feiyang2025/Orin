import os
import sys
import time
from pathlib import Path

import numpy as np

from openpilot.common.hardware import AGNOS, PC
from openpilot.common.hardware.usb import CHESTNUT_USB_PRODUCT, USB_DEVICES_PATH, is_chestnut_usb_id

MODELS_DIR = Path(__file__).resolve().parent / 'models'


def selected_pc_model(params=None) -> str | None:
  """Name of the compiled `models/<Name>/` package selected for PC, if any.

  `PcModelName` is the same Param the on-device model picker writes.  A model
  folder that is still being compiled (or was removed) falls back to the stock
  flat slots instead of failing at load time.

  Only an explicit value counts.  Reading the Param's default here used to make
  "Default"/small selection (which removes the Param) fall back to the compiled
  BigVIEW folder, so the big model was force-loaded on every startup.
  """
  if not PC:
    return None
  try:
    if params is None:
      from openpilot.common.params import Params
      params = Params()
    name = params.get("PcModelName")
  except Exception:
    return None
  if not name:
    return None
  try:
    from openpilot.selfdrive.modeld.model_registry import get_model_spec
    spec = get_model_spec(str(name))
  except Exception:
    return None
  if spec is None or not spec.is_compiled():
    return None
  return spec.name


def modeld_pkl_path(chestnut: bool, params=None):
  if not chestnut and (name := selected_pc_model(params)) is not None:
    from openpilot.selfdrive.modeld.model_registry import get_pkl_path
    return get_pkl_path(name)
  prefix = 'big_' if chestnut else ''
  return MODELS_DIR / f'{prefix}driving_tinygrad.pkl'

def warp_pkl_path(cam_w: int, cam_h: int, chestnut: bool = False, params=None):
  """Warp JIT for this camera size.

  Folder models share the stock warp slots: the warp only depends on the camera
  resolution and model input size (both are the same for every PC model), not on
  the policy weights.  A model may still ship its own `warp_<w>x<h>_tinygrad.pkl`
  next to its pkl and that one wins.
  """
  if not chestnut and (name := selected_pc_model(params)) is not None:
    own = MODELS_DIR / name / f'warp_{cam_w}x{cam_h}_tinygrad.pkl'
    if own.exists():
      return own
  prefix = 'big_' if chestnut else ''
  return MODELS_DIR / f'{prefix}driving_warp_{cam_w}x{cam_h}_tinygrad.pkl'


def _is_tegra() -> bool:
  """Tegra 板子(Jetson/Orin, L4T)判定。

  Orin 上 nvdcv 设备栈既没有 /dev/nvidiactl 也没有 /proc/driver/nvidia/version,
  libcuda.so.1 还放在多架构的 tegra 子目录(不在 ldconfig 默认路径), 老的
  _cuda_available() 探测因此全部落空, 让 clinfo 分支把 Orin 误判成 OpenCL。
  """
  if os.path.exists('/etc/nv_tegra_release'):
    return True
  try:
    with open('/proc/device-tree/compatible', 'rb') as f:
      return b'nvidia,tegra' in f.read()
  except OSError:
    pass
  return any(os.path.exists(p) for p in ('/usr/lib/aarch64-linux-gnu/tegra/libcuda.so.1',
                                         '/usr/lib/aarch64-linux-gnu/tegra-egl'))


def _cuda_available() -> bool:
  import ctypes.util
  try:
    if ctypes.util.find_library('cuda') or ctypes.util.find_library('cudart'):
      return True
  except Exception:
    pass
  return _is_tegra() or os.path.exists('/dev/nvidiactl') or os.path.exists('/proc/driver/nvidia/version')


def _folder_model_device() -> str:
  """Mirror SConscript.detect_gpu_device() for folder models.

  Those compile with the auto-detected PC GPU (CUDA > QCOM > OpenCL > AMD >
  CPU), not with the stock CPU:LLVM default, so the loader has to probe the
  same order or it would deserialize OpenCL kernels on the CPU device.
  Tegra 板子的 CUDA 判定在 _cuda_available() 里兜住(_is_tegra), 必须在
  clinfo 分支**之前**: L4T 自带 NVIDIA 的 OpenCL ICD, clinfo 输出含 nvidia,
  走到 clinfo 分支就会把 Orin 错配到(台架上根本不工作的)CL 后端。
  """
  if _cuda_available():
    return 'CUDA'
  try:
    import subprocess
    result = subprocess.run(['clinfo'], capture_output=True, text=True, timeout=5)
    if result.returncode == 0:
      output = result.stdout.lower()
      if any(brand in output for brand in ('amd', 'radeon', 'intel', 'nvidia')):
        return 'CL'
  except Exception:
    pass
  if os.path.exists('/dev/kfd'):
    return 'AMD'
  return 'CPU:LLVM'


def runtime_device(chestnut: bool = False, model_name: str | None = None) -> str:
  """tinygrad device the picked-up pkl was compiled for.

  SConscript compiles all PC models (stock and folder) with the auto-detected
  GPU backend, so the loader has to make the same choice: loading a CL or CUDA
  pkl on the CPU device fails as soon as a kernel runs.  Folder models may pin
  a backend in model_registry.
  """
  if chestnut:
    return 'USB+AMD:LLVM'
  if (env := os.environ.get('DEV')):
    return env
  if AGNOS:
    return 'QCOM'
  if sys.platform == 'darwin':
    return 'METAL'
  if model_name is not None:
    try:
      from openpilot.selfdrive.modeld.model_registry import get_compile_overrides
      if (backend := get_compile_overrides(model_name).backend) is not None:
        return backend
    except Exception:
      pass
    return _folder_model_device()
  return _folder_model_device()


def load_oob(path, chestnut=False, model_name: str | None = None):
  from tinygrad import Context
  with Context(DEV=runtime_device(chestnut, model_name)):
    from tinygrad_repo.examples.openpilot.helpers import load_pickle
    return load_pickle(path, out_of_band=True)


def packed_input_layout(input_shapes: dict[str, tuple[tuple[int, ...], np.dtype]], state_names) -> dict[str, tuple[tuple[int, ...], np.dtype]]:
  """Host-side (NPY) inputs packed into one upload, with their real dtypes.

  State tensors live on the device and `new_img` comes from the warp JIT, so
  both are excluded here.  Dtypes matter: the packed buffer and the device view
  have to match the graph's declared input types (e.g. uint8 image state), not
  assume float32 for every small input.
  """
  shapes = {'tfm': ((2, 3, 3), np.dtype(np.float32))}
  for name, (shape, dtype) in input_shapes.items():
    if name not in state_names and name != 'new_img':
      shapes[name] = (tuple(int(d) for d in shape), np.dtype(dtype))
  return shapes


def packed_input_size(shapes: dict[str, tuple[tuple[int, ...], np.dtype]]) -> int:
  from tinygrad.helpers import round_up
  return int(sum(round_up(int(np.prod(shape, dtype=np.int64)) * dtype.itemsize, 128) for shape, dtype in shapes.values()))


def chestnut_present() -> bool:
  for d in USB_DEVICES_PATH.glob("*"):
    try:
      usb_id = (int((d / "idVendor").read_text(), 16), int((d / "idProduct").read_text(), 16))
      product = (d / "product").read_text().strip()
      if is_chestnut_usb_id(*usb_id) and product == CHESTNUT_USB_PRODUCT:
        return True
    except Exception:
      pass
  return False

def wait_for_chestnut(timeout: float = 10.) -> None:
  # the cable is detected before chestnut enumerates
  st = time.monotonic()
  while not chestnut_present():
    if time.monotonic() - st > timeout:
      raise TimeoutError("chestnut did not enumerate")
    time.sleep(0.1)

def chestnut_compiled() -> bool:
  return False
