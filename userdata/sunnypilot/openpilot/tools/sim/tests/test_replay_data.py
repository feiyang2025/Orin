import json
import os
import tempfile
import unittest

import numpy as np

from openpilot.tools.sim.replay_data import CollectedDataLoader, iter_rebased


def write_segment(directory: str, index: int, frames: list[tuple[int, int, int, bytes]]):
  """Write one npz segment in the format used by data_collector.py.

  Frames are (address, bus, time_ns, data).
  """
  meta = np.array(
    [(addr, bus, t) for addr, bus, t, dat in frames],
    dtype=[("addr", "u4"), ("bus", "u1"), ("time", "u8")],
  )
  dats = b"".join(dat for _, _, _, dat in frames)
  lengths = np.array([len(dat) for _, _, _, dat in frames], dtype="u1")
  path = os.path.join(directory, f"can_{index:06d}.npz")
  np.savez_compressed(path, meta=meta, dats=np.frombuffer(dats, dtype="u1"), dats_len=lengths)


class TestReplayData(unittest.TestCase):
  def test_loader_reads_segments_in_order(self):
    with tempfile.TemporaryDirectory() as tmp:
      write_segment(tmp, 0, [(0x25, 2, 1000, b"\x01\x02"), (0x24, 0, 2000, b"\x03")])
      write_segment(tmp, 1, [(0x344, 2, 3000, b"\x04\x05\x06")])

      loader = CollectedDataLoader(tmp)
      frames = list(loader.iter_can())

      self.assertEqual([t for t, _, _, _ in frames], [1000, 2000, 3000])
      self.assertEqual([addr for _, addr, _, _ in frames], [0x25, 0x24, 0x344])
      self.assertEqual([dat for _, _, _, dat in frames], [b"\x01\x02", b"\x03", b"\x04\x05\x06"])
      self.assertEqual(loader.duration_ns(), 2000)

  def test_start_offset_skips_and_rebases(self):
    frames = [(1000, 1, 0, b"a"), (2000, 2, 0, b"b"), (3000, 3, 0, b"c"), (5000, 4, 0, b"d")]

    replayed = list(iter_rebased(frames, start_offset=2e-6))  # 2000 ns

    self.assertEqual([t for t, _, _, _ in replayed], [0, 2000])
    self.assertEqual([addr for _, addr, _, _ in replayed], [3, 4])

  def test_sensor_presence_is_detected(self):
    with tempfile.TemporaryDirectory() as tmp:
      write_segment(tmp, 0, [(0x25, 2, 1000, b"\x01")])
      with open(os.path.join(tmp, "sensors_000000.json"), "w") as f:
        json.dump({"accelerometer": [{"logMonoTime": 1, "valid": True}], "gyroscope": []}, f)

      loader = CollectedDataLoader(tmp)

      self.assertTrue(loader.has_sensor("accelerometer"))
      self.assertFalse(loader.has_sensor("gyroscope"))
      self.assertFalse(loader.has_sensor("gpsLocationExternal"))


if __name__ == "__main__":
  unittest.main()
