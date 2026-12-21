"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import sys

import numpy as np

from openpilot.selfdrive.modeld import helpers, model_registry


class FakeParams:
  def __init__(self, values, defaults=None):
    self.values = values
    self.defaults = defaults or {}

  def get(self, name, block=False, return_default=False):
    if name in self.values:
      return self.values[name]
    return self.defaults.get(name) if return_default else None


class FakeSpec:
  def __init__(self, name, compiled=True):
    self.name = name
    self._compiled = compiled

  def is_compiled(self):
    return self._compiled


def test_packed_input_layout_keeps_real_dtypes():
  shapes = {
    'new_img': ((2, 6, 128, 256), np.uint8),
    'desire': ((8,), np.float32),
    'nav_map': ((1, 1, 256, 256), np.float32),
    'navigation': ((1, 47), np.float32),
    'small_mask': ((4,), np.uint8),
    'state_feat_q': ((128, 1, 16384), np.float32),
  }

  layout = helpers.packed_input_layout(shapes, {'state_feat_q'})
  assert layout['nav_map'][1] == np.float32
  assert layout['small_mask'][1] == np.uint8
  assert layout['navigation'][1] == np.float32
  assert layout['tfm'] == ((2, 3, 3), np.dtype(np.float32))
  assert 'new_img' not in layout
  assert 'state_feat_q' not in layout

  size = helpers.packed_input_size(layout)
  assert isinstance(size, int)
  assert size >= 256 * 256 * 4 + 47 * 4 + 4
  assert size % 128 == 0


def test_selected_pc_model_requires_a_compiled_folder(monkeypatch):
  monkeypatch.setattr(helpers, 'PC', True)

  monkeypatch.setattr(model_registry, 'get_model_spec', lambda name: FakeSpec('BigVIEW') if name == 'BigVIEW' else None)
  assert helpers.selected_pc_model(FakeParams({'PcModelName': 'BigVIEW'})) == 'BigVIEW'

  # Folder exists but the pkl is still missing: keep the stock slots.
  monkeypatch.setattr(model_registry, 'get_model_spec', lambda name: FakeSpec('BigVIEW', compiled=False))
  assert helpers.selected_pc_model(FakeParams({'PcModelName': 'BigVIEW'})) is None

  # Unknown/missing names fall back as well.
  monkeypatch.setattr(model_registry, 'get_model_spec', lambda name: None)
  assert helpers.selected_pc_model(FakeParams({'PcModelName': 'Nope'})) is None
  assert helpers.selected_pc_model(FakeParams({})) is None


def test_missing_pc_model_never_falls_back_to_the_param_default(monkeypatch):
  # Removing PcModelName is how "Default"/small is stored. The old code asked
  # for the Param default and got the big folder back, so startup force-loaded
  # the big model even though the user picked the small one.
  monkeypatch.setattr(helpers, 'PC', True)
  monkeypatch.setattr(model_registry, 'get_model_spec', lambda name: FakeSpec(name))
  params = FakeParams({}, defaults={'PcModelName': 'BigVIEW'})
  assert helpers.selected_pc_model(params) is None


def test_modeld_pkl_path_prefers_the_selected_folder(monkeypatch):
  monkeypatch.setattr(helpers, 'selected_pc_model', lambda params=None: 'BigVIEW')
  monkeypatch.setattr(model_registry, 'get_pkl_path', lambda name: helpers.MODELS_DIR / name / f'{name}_tinygrad.pkl')

  assert helpers.modeld_pkl_path(False).name == 'BigVIEW_tinygrad.pkl'
  assert helpers.modeld_pkl_path(False).parent.name == 'BigVIEW'
  # The chestnut slot is never replaced by a folder model.
  assert helpers.modeld_pkl_path(True).name == 'big_driving_tinygrad.pkl'


def test_runtime_device_matches_the_compile_backend(monkeypatch):
  import subprocess
  monkeypatch.delenv('DEV', raising=False)
  monkeypatch.setattr(helpers, 'AGNOS', False)
  monkeypatch.setattr(helpers, 'PC', True)
  monkeypatch.setattr(sys, 'platform', 'linux')

  # 不依赖测试机有没有 OpenCL ICD: CL 探测按"没有"处理
  monkeypatch.setattr(subprocess, 'run', lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError('clinfo')))

  monkeypatch.setattr(helpers, '_cuda_available', lambda: True)
  assert helpers.runtime_device() == 'CUDA'

  monkeypatch.setattr(helpers, '_cuda_available', lambda: False)
  assert helpers.runtime_device() == 'CPU:LLVM'

  monkeypatch.setenv('DEV', 'CL')
  assert helpers.runtime_device() == 'CL'


def test_folder_model_uses_the_pc_gpu_probe_and_overrides(monkeypatch):
  monkeypatch.delenv('DEV', raising=False)
  monkeypatch.setattr(helpers, 'AGNOS', False)
  monkeypatch.setattr(sys, 'platform', 'linux')

  monkeypatch.setattr(model_registry, 'get_compile_overrides', lambda name: type('O', (), {'backend': None})())
  monkeypatch.setattr(helpers, '_folder_model_device', lambda: 'CL')
  assert helpers.runtime_device(model_name='CD210') == 'CL'

  monkeypatch.setattr(model_registry, 'get_compile_overrides', lambda name: type('O', (), {'backend': 'AMD'})())
  assert helpers.runtime_device(model_name='BigVIEW') == 'AMD'


def test_tegra_never_falls_to_opencl(monkeypatch):
  """Orin/L4T: find_library 找不到 libcuda(tegra 子目录)、nvdcv 无 /dev/nvidiactl,
  而 clinfo 会输出 NVIDIA 的 OpenCL ICD —— 必须在 CL 分支之前判成 CUDA。"""
  import subprocess
  from ctypes import util as ctypes_util
  monkeypatch.delenv('DEV', raising=False)
  monkeypatch.setattr(helpers, 'AGNOS', False)
  monkeypatch.setattr(sys, 'platform', 'linux')
  monkeypatch.setattr(helpers, '_is_tegra', lambda: True)
  monkeypatch.setattr(ctypes_util, 'find_library', lambda name: None)

  def no_clinfo(*args, **kwargs):
    raise AssertionError('the OpenCL probe must not run on Tegra')
  monkeypatch.setattr(subprocess, 'run', no_clinfo)
  assert helpers.runtime_device() == 'CUDA'


def test_is_tegra_requires_tegra_markers(monkeypatch):
  monkeypatch.setattr(helpers.os.path, 'exists', lambda p: p == '/etc/nv_tegra_release')
  assert helpers._is_tegra()

  monkeypatch.setattr(helpers.os.path, 'exists', lambda p: False)
  import builtins
  def no_read(*args, **kwargs):
    raise OSError('no device tree')
  monkeypatch.setattr(builtins, 'open', no_read)
  assert not helpers._is_tegra()
