#!/usr/bin/env python3
"""
Replay CAN data as a drop-in replacement for a real panda.

Two data sources are supported:

  1. npz data collected by data_collector.py, via --data-dir
     python3 tools/sim/replay_data.py --data-dir ./collected_20250101_120000
     COLLECTED_DATA_DIR=./collected_20250101_120000 python3 tools/sim/replay_data.py

  2. rlog route data recorded by openpilot, read from Paths.log_root().
     The latest route is auto-detected unless --route is given.
     python3 tools/sim/replay_data.py --start-offset 0 --speed 1.0 --auto-engage
     python3 tools/sim/replay_data.py --route 00000078--3a04a526a5 --max-seg 9

Publishes can, pandaStates and peripheralState. When the recording also carries
accelerometer/gyroscope samples, zeroed IMU messages are published at 100 Hz so
that consumers see the service come alive.

The data is streamed: frames are only pulled from disk as their timestamp comes
up, so multi-segment recordings do not have to fit in memory.
"""

import argparse
import json
import os
import re
import signal
import time
from pathlib import Path

import numpy as np
import zstandard as zstd

from openpilot.cereal import messaging
from openpilot.common.hardware.hw import Paths
from openpilot.selfdrive.pandad.pandad_api_impl import can_list_to_can_capnp
from openpilot.tools.lib.logreader import LogReader

RUNNING = True

# Cap a single can publication. A segment can hold a whole 60 s of CAN data; the
# socket has a finite queue, so drain due frames in chunks and let the loop
# breathe between them.
MAX_BATCH = 2048


def signal_handler(signum, frame):
  global RUNNING
  print("\n[replay_data] Stopping...")
  RUNNING = False


def env_bool(name: str, default: bool) -> bool:
  value = os.getenv(name)
  if value is None:
    return default
  return value.lower() in ("1", "true", "yes", "on")


def iter_rebased(frames, start_offset: float):
  """Yield (relative_ns, addr, bus, dat), skipping start_offset seconds.

  The clock is rebased on the first kept frame, so replay starts at t=0 even
  when an offset was requested.
  """
  base = None
  skip_ns = int(max(0.0, start_offset) * 1e9)
  started = False
  for t, addr, bus, dat in frames:
    if base is None:
      base = t
    if not started:
      if t - base < skip_ns:
        continue
      started = True
      base = t
    yield t - base, addr, bus, dat


class CollectedDataLoader:
  """npz segments written by tools/sim/data_collector.py."""

  def __init__(self, data_dir: str):
    self.data_dir = Path(data_dir)
    if not self.data_dir.is_dir():
      raise SystemExit(f"[replay_data] Data directory does not exist: {self.data_dir}")

    self.metadata = {}
    self.segments = sorted(self.data_dir.glob("can_*.npz"))
    self.sensor_files = sorted(self.data_dir.glob("sensors_*.json*"))
    self._load_metadata()

  def _load_metadata(self):
    meta_path = self.data_dir / "metadata.json"
    if meta_path.exists():
      with open(meta_path) as f:
        self.metadata = json.load(f)
    print(f"[replay_data] Loading from: {self.data_dir}")
    print(f"[replay_data] Services: {self.metadata.get('services', 'unknown')}")
    if not self.segments:
      raise SystemExit(f"[replay_data] No can_*.npz segments found in {self.data_dir}")

  def iter_can(self):
    for seg_path in self.segments:
      with np.load(seg_path) as data:
        meta = data["meta"]
        dats = data["dats"]
        dats_len = data["dats_len"]
        offset = 0
        for i in range(len(meta)):
          addr = int(meta[i]["addr"])
          bus = int(meta[i]["bus"])
          t = int(meta[i]["time"])
          length = int(dats_len[i])
          dat = bytes(dats[offset : offset + length].tolist())
          offset += length
          yield t, addr, bus, dat

  def iter_sensor(self, service: str):
    for seg_path in self.sensor_files:
      with open(seg_path, "rb") as f:
        raw = f.read()
      if seg_path.suffix == ".zst":
        raw = zstd.decompress(raw)
      segment = json.loads(raw)
      yield from segment.get(service, ())

  def has_sensor(self, service: str) -> bool:
    return next(self.iter_sensor(service), None) is not None

  def duration_ns(self) -> int | None:
    """Span between the first and last frame, read from the meta arrays only."""
    first = last = None
    for seg_path in self.segments:
      with np.load(seg_path) as data:
        meta = data["meta"]
        if len(meta) == 0:
          continue
        if first is None:
          first = int(meta[0]["time"])
        last = int(meta[-1]["time"])
    if first is None or last is None:
      return None
    return last - first


class RlogRouteLoader:
  """Load CAN data directly from rlog.zst route segments under Paths.log_root()."""

  def __init__(self, route: str | None = None, max_seg: int | None = None):
    self.log_root = Paths.log_root()
    self.route = route or self._find_latest_route()
    self.max_seg = max_seg
    self.segments = self._find_segments()
    print(f"[replay_data] Route: {self.route}")
    print(f"[replay_data] Segments: {self.segments}")

  def _iter_segment_dirs(self):
    if not os.path.isdir(self.log_root):
      return
    for name in sorted(os.listdir(self.log_root)):
      full = os.path.join(self.log_root, name)
      if os.path.isdir(full):
        yield name, full

  def _find_latest_route(self) -> str:
    routes = set()
    for name, _ in self._iter_segment_dirs():
      m = re.match(r"^(?P<route>[0-9a-f]{8}--[a-z0-9]{10})--(?P<seg>\d+)$", name)
      if m:
        routes.add(m.group("route"))
    if not routes:
      raise ValueError(f"[replay_data] No routes found in {self.log_root}")
    latest = max(routes, key=lambda r: int(r.split("--")[0], 16))
    print(f"[replay_data] Auto-detected latest route: {latest}")
    return latest

  def _find_segments(self) -> list[str]:
    segs = []
    prefix = f"{self.route}--"
    for name, full in self._iter_segment_dirs():
      if not name.startswith(prefix):
        continue
      seg_str = name[len(prefix) :]
      if not seg_str.isdigit():
        continue
      seg = int(seg_str)
      if self.max_seg is not None and seg > self.max_seg:
        continue
      rlog = os.path.join(full, "rlog.zst")
      if os.path.exists(rlog):
        segs.append((seg, rlog))
    segs.sort(key=lambda x: x[0])
    if not segs:
      raise ValueError(f"[replay_data] No rlog.zst segments found for route {self.route} in {self.log_root}")
    return [rlog for _, rlog in segs]

  def iter_can(self):
    for rlog in self.segments:
      try:
        lr = LogReader([rlog])
      except Exception as e:
        print(f"[replay_data] WARNING: failed to open {rlog}: {e}")
        continue
      for m in lr:
        if m.which() != "can":
          continue
        t = m.logMonoTime
        for f in m.can:
          yield t, f.address, f.src, f.dat

  def iter_sensor(self, service: str):
    return iter(())

  def has_sensor(self, service: str) -> bool:
    return False


class ReplayPublisher:
  def __init__(self, loader, can_speed: float = 1.0, start_offset: float = 0.0, auto_engage: bool = False, loop: bool = False):
    self.loader = loader
    self.can_speed = max(1e-3, can_speed)
    self.start_offset = max(0.0, start_offset)
    # Accepted for compatibility with the route replay scripts. pandaStates
    # always advertises controlsAllowed, since that is what lets the stack
    # engage while replaying.
    self.auto_engage = auto_engage
    self.loop = loop

    self.has_can = next(loader.iter_can(), None) is not None
    self.has_imu = loader.has_sensor("accelerometer") or loader.has_sensor("gyroscope")

    services = []
    if self.has_can:
      services += ["can", "pandaStates", "peripheralState"]
    if self.has_imu:
      services += ["accelerometer", "gyroscope"]
    if not services:
      raise SystemExit("[replay_data] No CAN or sensor data to publish")
    self.services = services
    print(f"[replay_data] Publishing: {self.services}")
    self.pm = messaging.PubMaster(self.services)

    duration = getattr(loader, "duration_ns", lambda: None)()
    if duration:
      print(f"[replay_data] Recording length: {duration / 1e9:.1f}s")
    if self.start_offset > 0:
      print(f"[replay_data] Skipping the first {self.start_offset:.1f}s")

    # panda state config
    self.panda_type = os.getenv("FAKE_PANDA_TYPE", "blackPanda")
    self.safety_model = os.getenv("FAKE_PANDA_SAFETY_MODEL", "toyota")
    self.alt_exp = int(os.getenv("FAKE_PANDA_ALT_EXP", "0"))
    self.ignition = env_bool("FAKE_PANDA_IGNITION", True)

    self._stream = self._iter_rebased()
    self._head = None
    self._done = False
    self.sent_frames = 0

  def _iter_rebased(self):
    return iter_rebased(self.loader.iter_can(), self.start_offset)

  def _collect_due(self, elapsed_ns: float):
    batch = []
    while len(batch) < MAX_BATCH:
      frame = self._head
      if frame is None:
        frame = next(self._stream, None)
        if frame is None:
          self._done = True
          break
      if frame[0] <= elapsed_ns:
        batch.append(frame)
        self._head = None
      else:
        self._head = frame
        break
    return batch

  def send_panda_state(self):
    msg = messaging.new_message("pandaStates", 1)
    msg.valid = True
    msg.pandaStates[0] = {
      "ignitionLine": self.ignition,
      "ignitionCan": self.ignition,
      "controlsAllowed": True,
      "pandaType": self.panda_type,
      "safetyModel": self.safety_model,
      "safetyParam": int(os.getenv("FAKE_PANDA_SAFETY_PARAM", "0")),
      "alternativeExperience": self.alt_exp,
      "voltage": 12000,
      "current": 500,
      "powerSaveEnabled": False,
      "heartbeatLost": False,
      "safetyRxChecksInvalid": False,
    }
    self.pm.send("pandaStates", msg)

  def send_peripheral_state(self):
    msg = messaging.new_message("peripheralState")
    msg.valid = True
    msg.peripheralState = {
      "pandaType": self.panda_type,
      "voltage": 12000,
      "current": 500,
      "fanSpeedRpm": 1000,
    }
    self.pm.send("peripheralState", msg)

  def send_can_frames(self, frames):
    can_list = [(addr, dat, bus) for _, addr, bus, dat in frames]
    self.pm.send("can", can_list_to_can_capnp(can_list))
    self.sent_frames += len(frames)

  def send_imu(self):
    accel = messaging.new_message("accelerometer", valid=True)
    accel.accelerometer.sensor = 4
    accel.accelerometer.type = 0x10
    accel.accelerometer.timestamp = accel.logMonoTime
    accel.accelerometer.init("acceleration")
    accel.accelerometer.acceleration.v = [0.0, 0.0, 0.0]
    self.pm.send("accelerometer", accel)

    gyro = messaging.new_message("gyroscope", valid=True)
    gyro.gyroscope.sensor = 5
    gyro.gyroscope.type = 0x10
    gyro.gyroscope.timestamp = gyro.logMonoTime
    gyro.gyroscope.init("gyroUncalibrated")
    gyro.gyroscope.gyroUncalibrated.v = [0.0, 0.0, 0.0]
    self.pm.send("gyroscope", gyro)

  def run(self):
    print("[replay_data] Starting replay...")
    stream_start = time.monotonic()
    panda_interval = 1.0 / 10
    periph_interval = 1.0 / 2
    imu_interval = 1.0 / 100
    last_panda = last_periph = last_imu = 0.0

    while RUNNING:
      now = time.monotonic()
      elapsed_ns = (now - stream_start) * 1e9 * self.can_speed

      batch = self._collect_due(elapsed_ns)
      if batch:
        self.send_can_frames(batch)

      if now - last_panda >= panda_interval:
        self.send_panda_state()
        last_panda = now
      if now - last_periph >= periph_interval:
        self.send_peripheral_state()
        last_periph = now
      if self.has_imu and now - last_imu >= imu_interval:
        self.send_imu()
        last_imu = now

      if self._done and self._head is None:
        if self.loop:
          print("[replay_data] Replay complete, looping")
          self._stream = self._iter_rebased()
          self._done = False
          stream_start = time.monotonic()
        else:
          print(f"[replay_data] Replay complete ({self.sent_frames} CAN frames)")
          self._park()
          return

      time.sleep(0.001)

    print("[replay_data] Stopped")

  def _park(self):
    """Keep panda/peripheral state flowing so openpilot does not fault."""
    last_panda = last_periph = last_imu = 0.0
    while RUNNING:
      now = time.monotonic()
      if now - last_panda >= 1.0 / 10:
        self.send_panda_state()
        last_panda = now
      if now - last_periph >= 1.0 / 2:
        self.send_peripheral_state()
        last_periph = now
      if self.has_imu and now - last_imu >= 1.0 / 100:
        self.send_imu()
        last_imu = now
      time.sleep(0.01)


def main():
  parser = argparse.ArgumentParser(description="Replay CAN data for PC simulation")
  parser.add_argument("--data-dir", "-d", default=None, help="Collected data directory (npz)")
  parser.add_argument("--route", default=None, help="Route name to replay (auto-detect latest if omitted)")
  parser.add_argument("--max-seg", type=int, default=None, help="Load segments up to this index")
  parser.add_argument("--start-offset", type=float, default=0.0, help="Skip the first N seconds of the route")
  parser.add_argument("--auto-engage", action="store_true", help="Accepted for compatibility; controls are always allowed")
  parser.add_argument("--loop", action="store_true", help="Restart the recording when it ends")
  parser.add_argument("--speed", "-s", type=float, default=1.0, help="Replay speed multiplier")
  args = parser.parse_args()
  signal.signal(signal.SIGINT, signal_handler)
  signal.signal(signal.SIGTERM, signal_handler)

  if args.data_dir or os.getenv("COLLECTED_DATA_DIR"):
    data_dir = args.data_dir or os.getenv("COLLECTED_DATA_DIR")
    loader = CollectedDataLoader(data_dir)
  elif args.route:
    loader = RlogRouteLoader(route=args.route, max_seg=args.max_seg)
  else:
    dirs = sorted(Path(".").glob("collected_*"))
    if dirs:
      print(f"[replay_data] Auto-detected: {dirs[-1]}")
      loader = CollectedDataLoader(str(dirs[-1]))
    else:
      loader = RlogRouteLoader(route=args.route, max_seg=args.max_seg)

  publisher = ReplayPublisher(loader, can_speed=args.speed, start_offset=args.start_offset, auto_engage=args.auto_engage, loop=args.loop)
  publisher.run()


if __name__ == "__main__":
  main()
