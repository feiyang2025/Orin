import ctypes
import time
from pathlib import Path

from openpilot.cereal import log
from openpilot.common.hardware.base import HardwareBase


class _NvmlUtilization(ctypes.Structure):
  _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


def _nvml_open():
  """First NVIDIA GPU through NVML (ctypes, no nvidia-ml-py dependency).
  NVIDIA ships libnvidia-ml.so.1 with the driver on both desktop and JetPack/Orin.
  Returns (lib, handle) or None; the handle for device 0 never goes away while plugged in."""
  try:
    lib = ctypes.CDLL("libnvidia-ml.so.1")
    if lib.nvmlInit_v2() != 0:
      return None
    count = ctypes.c_uint()
    if lib.nvmlDeviceGetCount_v2(ctypes.byref(count)) != 0 or count.value == 0:
      return None
    handle = ctypes.c_void_p()
    if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) != 0:
      return None
    return lib, handle
  except (OSError, AttributeError):
    return None


class HardwarePc(HardwareBase):
  GPU_SAMPLE_S = 1.0  # min interval between devfreq reads (cumulative counters, see _gpu_tegra)
  GPU_RETRY_S = 10.0  # retry the probe chain this often while no source works: hardwared boots
  # while the GPU/driver is still busy and a one-shot probe can fail there
  # for good (observed: deviceState.gpuUsagePercent stuck at 0 on boot)

  def __init__(self):
    self._nvml = None  # None = not probed, False = unavailable, (lib, handle) = usable
    self._devfreq_prev = None  # (monotonic, total_us, idle_us) of the last devfreq sample
    self._devfreq_percent = 0.0
    self._gpu_probe = None
    self._gpu_probe_deadline = 0.0
    self._try_probes()

  def _try_probes(self):
    # NVML state is per attempt: a failed init must not poison later retries
    self._nvml = None
    for probe in (self._gpu_nvml, self._gpu_amdgpu, self._gpu_tegra):
      try:
        if probe() is not None:
          self._gpu_probe = probe
          return
      except Exception:
        continue  # a broken source just falls through to the next vendor

  def get_device_type(self):
    return "pc"

  def get_network_type(self):
    # some stuff is gated on wifi, so just assume for now
    return log.DeviceState.NetworkType.wifi

  def get_gpu_usage_percent(self):
    if self._gpu_probe is None:
      now = time.monotonic()
      if now >= self._gpu_probe_deadline:
        self._gpu_probe_deadline = now + self.GPU_RETRY_S
        self._try_probes()
    if self._gpu_probe is None:
      return 0.0
    try:
      percent = self._gpu_probe()
    except Exception:
      percent = None
    if percent is None:
      # source went stale mid-session (driver reload, device gone): demote and re-probe
      self._gpu_probe = None
      return 0.0
    return percent

  def _gpu_nvml(self):
    if self._nvml is None:
      self._nvml = _nvml_open()
    if not self._nvml:
      return None
    lib, handle = self._nvml
    util = _NvmlUtilization()
    if lib.nvmlDeviceGetUtilizationRates(handle, ctypes.byref(util)) != 0:
      return None
    return float(util.gpu)

  def _gpu_amdgpu(self):
    # amdgpu exposes an already-computed busy percentage per card
    for p in Path("/sys/class/drm").glob("card[0-9]*/device/gpu_busy_percent"):
      try:
        return float(p.read_text().strip())
      except (OSError, ValueError):
        continue
    return None

  def _gpu_tegra(self):
    # Orin/Xavier: the nvgpu devfreq device exposes accumulated time per operating point (us),
    # the lowest point being the idle clock. Utilization = busy share between two samples - the
    # counters are cumulative since boot, so one read says nothing. hardwared polls at 2 Hz;
    # results are cached for GPU_SAMPLE_S so the read rate stays ~1 Hz.
    # (time_in_state is the mainline devfreq name, trans_stat the one JetPack's nvgpu driver
    # fills with time-in-state; whichever parses wins. Needs a real Orin to confirm.)
    now = time.monotonic()
    if self._devfreq_prev is not None and now - self._devfreq_prev[0] < self.GPU_SAMPLE_S:
      return self._devfreq_percent

    times = None
    candidates = sorted(Path("/sys/class/devfreq").glob("*gpu*/time_in_state")) + sorted(Path("/sys/class/devfreq").glob("*gpu*/trans_stat"))
    for stat in candidates:
      try:
        parsed = {int(f): int(t) for f, t in (line.split() for line in stat.read_text().splitlines() if len(line.split()) == 2)}
      except (OSError, ValueError):
        continue
      if parsed:
        times = parsed
        break
    if times is None:
      return None

    total, idle = sum(times.values()), times[min(times)]
    prev = self._devfreq_prev
    self._devfreq_prev = (now, total, idle)
    if prev is not None:
      d_total, d_idle = total - prev[1], idle - prev[2]
      # d_total < 0 means the counters reset (rebind/driver reload): keep the last value
      if d_total > 0 and 0 <= d_idle <= d_total:
        self._devfreq_percent = 100.0 * (d_total - d_idle) / d_total
    return self._devfreq_percent
