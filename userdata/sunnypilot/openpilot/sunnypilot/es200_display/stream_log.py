"""Small opt-in transfer log. Sampling, network probes and disk I/O stay off the encoder thread."""
from __future__ import annotations

import json
from collections import deque
import sys
import struct
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

LIMIT = 2 * 1024 * 1024
RESERVE = 128 * 1024 * 1024
LABELS = ("unknown", "phone", "wireless", "wired")


class AckTracker:
  """Observe cumulative TCP acknowledgements on one HTTP/TS connection.

  Relative byte offsets work even when logging begins midstream. Keep no
  payloads. This measures peer TCP receipt plus the return path and sampling
  delay, never a decoder or display timestamp.
  """
  def __init__(self, connection, stats):
    self.connection = connection
    self.stats = stats
    self.pending = deque(maxlen=64)
    self.written = 0
    self.supported = sys.platform == "linux"
    self.epoch = stats._epoch

  def sent(self, size, captured):
    if self.epoch != self.stats._epoch:
      self.pending.clear()
      self.epoch = self.stats._epoch
    if captured is None or not self.stats.enabled:
      return
    now = time.monotonic()
    self.stats.timing("cameraToWrite", (now-captured)*1000)
    if self.supported:
      self.written += size
      self.pending.append((self.written, captured, now))
      self.observe()

  def observe(self):
    if not self.pending:
      return
    if self.epoch != self.stats._epoch or not self.stats.enabled:
      self.pending.clear()
      return
    try:
      import fcntl
      import termios
      # Linux TCP TIOCOUTQ counts bytes not yet cumulatively acknowledged.
      remaining = struct.unpack("I", fcntl.ioctl(self.connection, termios.TIOCOUTQ, bytes(4)))[0]
    except (OSError, ImportError, AttributeError, ValueError):
      self.supported = False
      self.pending.clear()
      return
    self.acknowledge(self.written - remaining, time.monotonic())

  def acknowledge(self, offset, now):
    while self.pending and self.pending[0][0] <= offset:
      _, captured, _ = self.pending.popleft()
      self.stats.timing("cameraToAckSeen", (now-captured)*1000)

  def wait_timeout(self):
    return .005 if self.pending and time.monotonic()-self.pending[-1][2] < .5 else 5.0


def _output(cmd):
  try:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=.45, check=False)
    return r.stdout if not r.returncode else ""
  except (OSError, subprocess.SubprocessError):
    return ""


def _wifi():
  result = {}
  for device in Path("/sys/class/net").glob("wl*"):
    try:
      if (device/"operstate").read_text().strip() != "up":
        continue
      report = _output(["/usr/sbin/wpa_cli", "-i", device.name, "signal_poll"])
      names = {"RSSI":"rssiDbm", "LINKSPEED":"linkMbps", "FREQUENCY":"freqMHz", "NOISE":"noiseDbm"}
      for field, value in re.findall(r"^(\w+)=(-?\d+)$", report, re.M):
        if field in names:
          result[names[field]] = int(value)
      for metric in ("tx_dropped", "tx_errors", "rx_dropped"):
        result[metric] = int((device/"statistics"/metric).read_text())
      break
    except (OSError, ValueError):
      continue
  return result


def _tcp(previous):
  # Only service sockets. Addresses are used as transient keys, never persisted.
  raw = _output(["/usr/bin/ss", "-Htni", "state", "established",
                 "( sport = :7000 or sport = :7001 )"])
  current, totals = {}, {}
  lines = raw.splitlines()
  for index, line in enumerate(lines[:-1]):
    parts = line.split()
    if len(parts) < 4 or not parts[1].isdecimal():
      continue
    local, remote = parts[2:4]
    port = local.rsplit(":", 1)[-1]
    if port not in ("7000", "7001"):
      continue
    values = dict(re.findall(r"\b(bytes_acked|bytes_retrans|rtt|retrans):([0-9./]+)", lines[index+1]))
    if "bytes_acked" not in values:
      continue
    key = local, remote
    counters = (int(values["bytes_acked"]), int(values.get("bytes_retrans", 0)),
                int(values.get("retrans", "0").split("/")[-1]))
    current[key] = counters
    prev = previous.get(key)
    # Skip bytes from before the first observation of this connection.
    delta = [max(0, v-p) for v, p in zip(counters, prev or counters)]
    if counters[0] < 32768 and int(parts[1]) < 16384:
      continue
    obj = totals.setdefault(port, dict(acked=0, retransBytes=0, retrans=0, sendQ=0, rttMs=0, flows=0))
    obj["acked"] += delta[0]
    obj["retransBytes"] += delta[1]
    obj["retrans"] += delta[2]
    obj["sendQ"] += int(parts[1])
    obj["rttMs"] = max(obj["rttMs"], float(values.get("rtt", "0").split("/")[0]))
    obj["flows"] += 1
  return current, totals


class StreamLog:
  def __init__(self, directory, interval=2.0):
    self.root = Path(directory) / "stream-log"
    self.files = (self.root/"previous.jsonl", self.root/"current.jsonl")
    self.flag = self.root/"enabled"
    self.enabled = self.flag.is_file()
    self.label = "unknown"
    self.interval = interval
    self._lock = threading.Lock()
    self._io = threading.Lock()
    self._change = threading.Event()
    self._quit = False
    self._epoch = 0
    self.error = ""
    self.last = {}
    self._reset()
    self._worker = None
    if self.enabled:
      self._start()

  def _start(self):
    if self._worker is None:
      self._worker = threading.Thread(target=self._loop, name="es200-statistics", daemon=True)
      self._worker.start()

  def _reset(self):
    self._data = {}
    self._start_time = time.monotonic()
    self._last_frame = None

  def event(self, **values):
    if not self.enabled:
      return
    with self._lock:
      if self.enabled:
        self._data.update(values)

  def count(self, **values):
    if not self.enabled:
      return
    with self._lock:
      if self.enabled:
        for k,v in values.items():
          self._data[k] = self._data.get(k, 0) + v

  def sent(self, size, delay_ms, depth=0):
    if not self.enabled:
      return
    with self._lock:
      if not self.enabled:
        return
      d = self._data
      d["sentBytes"] = d.get("sentBytes", 0) + size
      d["writeMaxMs"] = max(d.get("writeMaxMs", 0), round(delay_ms, 2))
      d["queueMax"] = max(d.get("queueMax", 0), depth)

  def timing(self, key, ms):
    with self._lock:
      if self.enabled:
        d = self._data
        d[key+"Count"] = d.get(key+"Count", 0) + 1
        d[key+"Total"] = d.get(key+"Total", 0) + ms
        d[key+"MaxMs"] = max(d.get(key+"MaxMs", 0), round(ms, 2))

  def frame(self, pkt, mode, size, compose_ms, encode_ms, keyframe=False):
    if not self.enabled:
      return
    now = time.monotonic()
    with self._lock:
      if not self.enabled:
        return
      d = self._data
      d["output"] = mode
      d["camera"] = pkt.telemetry.get("cameraMode", "other")
      d["frames"] = d.get("frames", 0) + 1
      d["bytes"] = d.get("bytes", 0) + size
      if keyframe:
        d["idrMax"] = max(size, d.get("idrMax", 0))
      model_id = pkt.telemetry.get("modelFrameId")
      if model_id is not None:
        d["modelFrameDelta"] = pkt.frame_id - int(model_id)
      for name, val in (("cameraToMux", (now-pkt.timestamp)*1000), ("compose", compose_ms),
                        ("encodeMux", encode_ms)):
        d[name] = d.get(name, 0) + val
      if self._last_frame is not None:
        gap = round((now-self._last_frame)*1000, 2)
        d["gapMaxMs"] = max(d.get("gapMaxMs", 0), gap)
        if gap > 100:
          d["gapsOver100"] = d.get("gapsOver100", 0) + 1
      self._last_frame = now

  def _take(self):
    with self._lock:
      data = self._data
      duration = max(.001, time.monotonic()-self._start_time)
      last_frame = self._last_frame
      self._reset()
      if data.get("frames"):
        self._last_frame = last_frame
      label = self.label
    if data.get("frames"):
      data["fps"] = round(data["frames"]/duration, 2)
      data["muxMbps"] = round(data["bytes"]*8/duration/1e6, 3)
      for name in ("cameraToMux", "compose", "encodeMux"):
        data[name+"Ms"] = round(data.pop(name)/data["frames"], 2)
    if not data:
      return {}
    for key in ("cameraToWrite","cameraToAckSeen"):
      if data.get(key+"Count"):
        data[key+"Ms"] = round(data.pop(key+"Total") / data[key+"Count"], 2)
    return dict(ts=int(time.time()*1000), seconds=round(duration,3), test=label, **data)

  def _append(self, data):
    if not data:
      return
    try:
      self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
      if shutil.disk_usage(self.root).free < RESERVE:
        self.error = "low_space"
        return
      raw = (json.dumps(data, separators=(",", ":"), allow_nan=False) + "\n").encode()
      previous, current = self.files
      if len(raw) > LIMIT//2:
        return
      if current.exists() and current.stat().st_size + len(raw) > LIMIT//2:
        os.replace(current, previous)
      with current.open("ab") as f:
        f.write(raw)
      self.last = data
      self.error = ""
    except (OSError, ValueError):
      self.error = "write_failed"

  def _loop(self):
    prev = {}
    while not self._quit:
      if self._change.wait(self.interval if self.enabled else None):
        self._change.clear()
        prev = {}
        continue
      epoch = self._epoch
      if not self.enabled:
        continue
      try:
        prev, tcp = _tcp(prev)
        with self._io:
          if epoch != self._epoch or not self.enabled:
            continue
          record = self._take()
          web = tcp.get("7000", {})
          if not record and (web.get("acked", 0) >= 32768 or web.get("sendQ", 0) >= 32768):
            record = dict(ts=int(time.time()*1000), test=self.label, output="web7000")
        if record:
          record.update(tcp=tcp, wifi=_wifi())
          with self._io:
            if self.enabled and epoch == self._epoch:
              self._append(record)
      except Exception:
        self.error = "sample_failed"

  def change(self, action, label=None):
    with self._io:
      if action == "clear":
        for path in self.files:
          path.unlink(missing_ok=True)
        self.last = {}
        self.error = ""
      elif action in ("start","stop","label"):
        if label is not None and label not in LABELS:
          raise ValueError("invalid_label")
        if action == "start":
          self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
          self.flag.touch(mode=0o600)
        elif action == "stop":
          self.flag.unlink(missing_ok=True)
        if self.enabled:
          self._append(self._take())
        if label is not None:
          self.label = label
      else:
        raise ValueError("invalid_action")
      with self._lock:
        self._epoch += 1
        self._reset()
        if action in ("start","stop"):
          self.enabled = action == "start"
      if self.enabled:
        self._start()
      self._change.set()

  def status(self):
    with self._io:
      size = sum(p.stat().st_size for p in self.files if p.is_file())
      return dict(enabled=self.enabled, label=self.label, bytes=size, limit=LIMIT, error=self.error, last=self.last)

  def export(self):
    with self._io:
      return b"".join(p.read_bytes() for p in self.files if p.is_file())

  def close(self):
    self._quit = True
    self._change.set()
    if self._worker:
      self._worker.join(timeout=1.5)
    with self._io:
      if self.enabled:
        self._append(self._take())
