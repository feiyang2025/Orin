import unittest
from unittest.mock import patch

import numpy as np

from openpilot.common.transformations import camera


class _FakeParams:
  def __init__(self, store=None):
    self.store = store if store is not None else {}

  def get(self, key, *args, **kwargs):
    return self.store.get(key)

  def put(self, key, value, *args, **kwargs):
    self.store[key] = value


def _fake_params(store):
  def factory(*args, **kwargs):
    return _FakeParams(store)
  return factory


class TestCameraIntrinsics(unittest.TestCase):
  cfg = camera.DEVICE_CAMERAS[("tici", "ar0231")].narrow_road

  def _matrix(self, store, key="FcamIntrinsics"):
    with patch("openpilot.common.params.Params", _fake_params(store)):
      return camera.get_camera_intrinsics_matrix(key, self.cfg)

  def test_missing_param_uses_hardware_default(self):
    np.testing.assert_allclose(self._matrix({}), self.cfg.intrinsics)

  def test_exact_resolution_wins(self):
    w, h = self.cfg.width, self.cfg.height
    store = {"FcamIntrinsics": {
      "calibrations": {f"{w}x{h}": {"fl": 2100.0, "cx": w / 2 + 5, "cy": h / 2 - 7}},
    }}
    k = self._matrix(store)
    self.assertAlmostEqual(k[0, 0], 2100.0)
    self.assertAlmostEqual(k[0, 2], w / 2 + 5)
    self.assertAlmostEqual(k[1, 2], h / 2 - 7)

  def test_scales_from_calibrated_resolution(self):
    store = {"FcamIntrinsics": {
      "calibrations": {"1920x1080": {"fl": 2000.0, "cx": 960.0, "cy": 540.0}},
    }}
    k = self._matrix(store)
    self.assertAlmostEqual(k[0, 0], 2000.0 * self.cfg.width / 1920)
    self.assertAlmostEqual(k[0, 2], 960.0 * self.cfg.width / 1920)
    self.assertAlmostEqual(k[1, 2], 540.0 * self.cfg.height / 1080)

  def test_prefers_closest_resolution(self):
    store = {"EcamIntrinsics": {
      "calibrations": {
        "640x360": {"fl": 100.0, "cx": 320.0, "cy": 180.0},
        "1920x1080": {"fl": 700.0, "cx": 960.0, "cy": 540.0},
      },
    }}
    wide_cfg = camera.DEVICE_CAMERAS[("tici", "ar0231")].wide_road
    with patch("openpilot.common.params.Params", _fake_params(store)):
      k = camera.get_camera_intrinsics_matrix("EcamIntrinsics", wide_cfg)
    self.assertAlmostEqual(k[0, 0], 700.0 * wide_cfg.width / 1920)

  def test_top_level_fallback(self):
    store = {"FcamIntrinsics": {"fl": 1900.0, "cx": 100.0, "cy": 200.0}}
    k = self._matrix(store)
    self.assertAlmostEqual(k[0, 0], 1900.0)
    self.assertAlmostEqual(k[0, 2], 100.0)
    self.assertAlmostEqual(k[1, 2], 200.0)

  def test_write_then_read_roundtrip(self):
    store = {}
    with patch("openpilot.common.params.Params", _fake_params(store)):
      camera.write_intrinsics("FcamIntrinsics", 2175.0, 1920, 1080)
      self.assertEqual(camera.read_intrinsics_fl("FcamIntrinsics", 1.0, 1920, 1080), 2175.0)
      # A different resolution scales from the stored entry.
      scaled = camera.read_intrinsics_fl("FcamIntrinsics", 1.0, self.cfg.width, self.cfg.height)
      self.assertAlmostEqual(scaled, 2175.0 * self.cfg.width / 1920)


if __name__ == "__main__":
  unittest.main()
