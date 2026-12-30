#!/usr/bin/env python3
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, cast
import base64
import ctypes
import gc
from functools import cached_property, partial
import os
os.environ['GMMU'] = '0' # for chestnut fast loading, noop for qcom
os.environ.setdefault('AM_POWER_LIMIT', '100')
os.environ.setdefault('AM_PERF_LEVEL', 'high')
from openpilot.common.hardware import PC
if PC:
  # The stock and folder pkls are compiled for one specific backend. tinygrad has
  # to use that same device before it is first imported, otherwise a CL/CUDA pkl
  # is deserialized onto CPU and fails as soon as a kernel runs. An explicit DEV
  # (debugging, benchmarks) still wins.
  from openpilot.common.params import Params
  from openpilot.selfdrive.modeld.model_registry import get_model_spec, get_compile_overrides
  from openpilot.selfdrive.modeld.helpers import runtime_device

  def _pc_model_backend() -> str:
    try:
      # No default: an unset PcModelName means the stock flat slots. Asking for
      # the registered default would pick the big local folder and its backend
      # even when the user selected the small/Default model.
      name = Params().get("PcModelName")
      spec = get_model_spec(name) if name else None
      if spec is not None and spec.is_compiled():
        if (backend := get_compile_overrides(name).backend) is not None:
          return backend
    except Exception:
      pass
    return runtime_device(False, None)

  os.environ.setdefault('DEV', _pc_model_backend())
from tinygrad.device import Buffer, Device
from tinygrad.dtype import DType, dtypes, _from_np_dtype
from tinygrad.engine.jit import CapturedJit
from tinygrad.codegen.compile import lower_and_compile
from tinygrad.tensor import Tensor
from tinygrad.helpers import round_up
from tinygrad.uop.ops import UOp
if TYPE_CHECKING:
  from tinygrad.runtime.ops_amd import AMDDevice
import math
import pickle
import threading
import time
import numpy as np
import openpilot.cereal.messaging as messaging
from openpilot.cereal import log
from opendbc.car.structs import car
from openpilot.cereal.messaging import PubMaster, SubMaster
from openpilot.cereal.services import SERVICE_LIST
from openpilot.cereal.visionipc import VisionStreamType
from msgq.visionipc import VisionIpcClient, VisionBuf
from opendbc.car.car_helpers import get_demo_car_params
from openpilot.common.swaglog import cloudlog
from openpilot.common.params import Params
from openpilot.common.hardware import PC
from openpilot.common.hardware.usb import cable_connected, usb_host_connected
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import config_realtime_process, DT_MDL
from openpilot.common.transformations.camera import DEVICE_CAMERAS, get_camera_intrinsics_matrix
from openpilot.system.camerad.cameras.nv12_info import get_nv12_info
from openpilot.common.transformations.model import get_warp_matrix
from openpilot.selfdrive.controls.lib.desire_helper import DesireHelper
from openpilot.selfdrive.controls.lib.drive_helpers import get_accel_from_plan, should_stop, smooth_value, get_curvature_from_plan
from openpilot.selfdrive.modeld.parse_model_outputs import Parser
from openpilot.selfdrive.modeld.ar_bench import ar_bench_active
from openpilot.selfdrive.modeld.fill_model_msg import fill_model_msg, fill_driving_model_data, fill_pose_msg, PublishState
from openpilot.selfdrive.modeld.constants import ModelConstants, Plan
from openpilot.selfdrive.modeld.helpers import (chestnut_present, chestnut_compiled, modeld_pkl_path, warp_pkl_path,
                                                load_oob, wait_for_chestnut, selected_pc_model, packed_input_layout, packed_input_size)
from openpilot.selfdrive.modeld.legacy_runner import legacy_runner_for
from openpilot.selfdrive.modeld.trt_runner import trt_runner_for
from openpilot.sunnypilot.livedelay.helpers import get_lat_delay
from openpilot.sunnypilot.modeld_v2.blendful import Blendful
from openpilot.sunnypilot.modeld_v2.modeld_base import ModelStateBase
from openpilot.sunnypilot.selfdrive.controls.lib.relc import RoadEdgeLaneChangeController

SEND_RAW_PRED = os.getenv('SEND_RAW_PRED')

LAT_SMOOTH_SECONDS = 0.0
LONG_SMOOTH_SECONDS = 0.3
MIN_LAT_CONTROL_SPEED = 0.3
BIG_MODEL_TIMEOUT = 60


def get_action_from_model(model_output: dict[str, np.ndarray], prev_action: log.ModelDataV2.Action,
                          lat_action_t: float, long_action_t: float, v_ego: float,
                          blendful: Callable[[float], float] | None = None) -> log.ModelDataV2.Action:
  if 'action' not in model_output:
    plan = model_output['plan'][0]
    desired_accel = get_accel_from_plan(plan[:,Plan.VELOCITY][:,0],
                                        plan[:,Plan.ACCELERATION][:,0],
                                        ModelConstants.T_IDXS,
                                        action_t=long_action_t)
    desired_curvature = get_curvature_from_plan(plan[:,Plan.T_FROM_CURRENT_EULER][:,2],
                                                plan[:,Plan.ORIENTATION_RATE][:,2],
                                                ModelConstants.T_IDXS,
                                                v_ego,
                                                lat_action_t)
  else:
    desired_accel = model_output['action'][0,1]
    desired_curvature = model_output['action'][0,0] / (max(2.5, v_ego))**2
  if blendful is not None:
    desired_curvature += blendful(desired_curvature)
  stop = should_stop(v_ego, desired_accel)
  desired_accel = smooth_value(desired_accel, prev_action.desiredAcceleration, LONG_SMOOTH_SECONDS)
  if v_ego > MIN_LAT_CONTROL_SPEED:
    desired_curvature = smooth_value(desired_curvature, prev_action.desiredCurvature, LAT_SMOOTH_SECONDS)
  else:
    desired_curvature = prev_action.desiredCurvature

  return log.ModelDataV2.Action(desiredCurvature=float(desired_curvature),
                                desiredAcceleration=float(desired_accel),
                                shouldStop=bool(stop))


class ChestnutGpuState:
  # GPU metrics require modeld's GPU context
  def __init__(self, pm: PubMaster, big: bool):
    self.pm = pm
    self.big = big
    self.valid = True
    self.sends = 0
    self.metrics = {}

  @cached_property
  def power_limit(self) -> int:
    smu = cast("AMDDevice", Device["AMD"]).iface.dev_impl.smu
    return smu._send_msg(smu.smu_mod.PPSMC_MSG_GetPptLimit, 0, read_back_arg=True, timeout=100)

  def send(self) -> None:
    msg = messaging.new_message('chestnutGpuState')
    state = msg.chestnutGpuState
    self.sends += 1
    if self.big and "AMD" in Device._opened_devices and self.sends % 100 == 1:
      try:
        smu = cast("AMDDevice", Device["AMD"]).iface.dev_impl.smu
        metrics_t = smu.smu_mod.SmuMetricsExternal_t
        smu._send_msg(smu.smu_mod.PPSMC_MSG_TransferTableSmu2Dram, smu.smu_mod.TABLE_SMU_METRICS, timeout=100)
        metrics_buf = bytearray(smu.adev.vram.view(smu.driver_table_paddr, ctypes.sizeof(metrics_t))[:])
        metrics = metrics_t.from_buffer(metrics_buf).SmuMetrics
        self.metrics = {'tempC': metrics.AvgTemperature[smu.smu_mod.TEMP_HOTSPOT],
                        'memoryTempC': metrics.AvgTemperature[smu.smu_mod.TEMP_MEM],
                        'powerDrawW': metrics.AverageSocketPower,
                        'powerLimitW': self.power_limit,
                        'gpuUsagePercent': metrics.AverageGfxActivity,
                        'gpuClockMhz': metrics.AverageGfxclkFrequencyPostDs,
                        'fanSpeedRpm': metrics.AvgFanRpm}
        self.valid = True
      except Exception:
        if self.valid:
          cloudlog.exception("chestnut state read failed")
        self.valid = False
        self.metrics.clear()
    if self.big:
      for k, v in self.metrics.items():
        setattr(state, k, v)

    msg.valid = not self.big or (self.valid and bool(self.metrics))
    self.pm.send('chestnutGpuState', msg)


class FrameMeta:
  frame_id: int = 0
  timestamp_sof: int = 0
  timestamp_eof: int = 0

  def __init__(self, vipc=None):
    if vipc is not None:
      self.frame_id, self.timestamp_sof, self.timestamp_eof = vipc.frame_id, vipc.timestamp_sof, vipc.timestamp_eof


def input_view(buffer: Buffer, shape: tuple[int, ...], dtype: DType, offset: int) -> Tensor:
  view = buffer.view(math.prod(shape) * dtype.itemsize, offset).ensure_allocated()
  return Tensor(UOp.from_buffer(view, dtype)).reshape(shape)


def compile_copy(tensor: Tensor) -> Callable[[], Tensor]:
  fn, externs = Tensor.export(tensor)
  jit = CapturedJit(tensor, Tensor.compile(fn), externs, [], [], {})
  return lambda: jit([], {})


class ModelState(ModelStateBase):
  prev_desire: np.ndarray  # for tracking the rising edge of the pulse

  def __init__(self, cam_w: int, cam_h: int, chestnut: bool):
    ModelStateBase.__init__(self)
    self.model_name = None if chestnut else selected_pc_model()
    # 老 API tinygrad 编译的 folder 模型(BigVIEW/CUDA)由 legacy worker 子进程跑, 见 legacy_runner.py
    # TRT_MODEL_META 指向活的 /dev/shm daemon 时优先走 TensorRT engine, 见 trt_runner.py
    self.legacy = None if chestnut else (trt_runner_for(self.model_name) or legacy_runner_for(self.model_name))
    jits = self.legacy.bundle_like if self.legacy is not None else load_oob(modeld_pkl_path(chestnut), chestnut, self.model_name)
    self.model_device = jits['input_specs']['new_img'][2]
    self.input_shapes = {name: (shape, np.dtype(dtype)) for name, (shape, dtype, _) in jits['input_specs'].items()}
    self.state_pairs = {name: f'next_{name}' for name in self.input_shapes if f'next_{name}' in jits['metadata']['output_shapes']}
    self.vision_input_names = ('img', 'big_img')
    self.output_slices = pickle.loads(base64.b64decode(jits['metadata']['metadata']['output_slices']))

    self.prev_desire = np.zeros(ModelConstants.DESIRE_LEN, dtype=np.float32)
    self.chestnut = chestnut

    # op-bridge VisionIPC frames are tight NV12 (no padding to align(cam_h,32)):
    # 1920x1080 -> 1920*1080*1.5 = 3110400 B.  get_nv12_info's padded size
    # 1920*(1088+544)=3133440 overruns the real frame buffer in np.frombuffer.
    self.frame_copy_size = cam_w * cam_h * 3 // 2
    self.pack_inputs()
    with open(warp_pkl_path(cam_w, cam_h, chestnut), 'rb') as f:
      warp_pkl = pickle.load(f)
    warp_spec = warp_pkl.get('input_specs', {}).get('input_frame')
    if warp_spec is not None and tuple(warp_spec[0]) != (2, self.frame_copy_size):
      raise RuntimeError(f"warp input_frame shape {warp_spec[0]} != expected {(2, self.frame_copy_size)}")
    self.run_warp = warp_pkl['run']
    self.run_warp.captured._linear = lower_and_compile(self.run_warp.captured._linear)
    if self.legacy is None:
      self.run_model = jits['run']
      self.run_model.captured._linear = lower_and_compile(self.run_model.captured._linear)
    self.outputs = {name: Tensor(np.zeros(shape, dtype=dtype), device=device).realize() for name, (shape, dtype, device) in jits['output_specs'].items()}
    if self.legacy is None:
      for name, next_name in self.state_pairs.items():
        state = self.input_queues[name]
        self.outputs[next_name] = input_view(state._buffer(), self.input_shapes[name][0], state.dtype, 0)
      self.copy_outputs = compile_copy(self.outputs['outputs'].to('CPU'))
    self.parser = Parser()

  def pack_inputs(self) -> None:
    # Pack host inputs into one upload to reduce USB transfer overhead for the eGPU.
    self.input_queues = {name: Tensor(np.zeros(shape, dtype=dtype), device=self.model_device).realize()
                         for name, (shape, dtype) in self.input_shapes.items() if name in self.state_pairs}
    shapes = packed_input_layout(self.input_shapes, self.state_pairs)
    npy_size = packed_input_size(shapes)
    self.packed_input = np.zeros(npy_size + 2 * self.frame_copy_size, dtype=np.uint8)
    self.input_host = Tensor(self.packed_input, device='NPY')
    self.input_device = self.input_host.to(self.model_device)
    self.copy_inputs = compile_copy(self.input_device)
    self.copy_inputs()
    self.npy = {}
    offset = 0
    for name, (shape, dtype) in shapes.items():
      self.npy[name] = np.ndarray(shape, dtype=dtype, buffer=self.packed_input, offset=offset)
      self.input_queues[name] = input_view(self.input_device._buffer(), shape, _from_np_dtype(dtype), offset)
      offset += round_up(self.npy[name].nbytes, 128)
    self.frames = self.packed_input[npy_size:].reshape(2, self.frame_copy_size)
    self.warp_inputs = {'input_frame': input_view(self.input_device._buffer(), self.frames.shape, dtypes.uint8, npy_size),
                        'M_inv': self.input_queues.pop('tfm')}

  def slice_outputs(self, model_outputs: np.ndarray, output_slices: dict[str, slice]) -> dict[str, np.ndarray]:
    return {k: model_outputs[np.newaxis, v] for k,v in output_slices.items()}

  def run(self, bufs: Mapping[str, VisionBuf | np.ndarray], transforms: dict[str, np.ndarray],
          inputs: dict[str, np.ndarray], after_enqueue: Callable[[], None] | None = None) -> dict[str, np.ndarray]:
    for i, key in enumerate(self.vision_input_names):
      self.npy['tfm'][i] = transforms[key]

    # Model decides when action is completed, so desire input is just a pulse triggered on rising edge
    inputs['desire_pulse'][0] = 0
    self.npy['desire'][:] = np.where(inputs['desire_pulse'] - self.prev_desire > .99, inputs['desire_pulse'], 0)
    self.prev_desire[:] = inputs['desire_pulse']
    self.npy['traffic_convention'][:] = inputs['traffic_convention']
    self.npy['action_t'][:] = inputs['action_t']
    # BigVIEW also consumes a rasterised nav map and nav features. Nothing in
    # this branch produces them yet; feed zeros so the stateful graph still runs
    # instead of being handed stale packed-buffer contents.
    for key in ('nav_map', 'navigation'):
      if key in self.npy:
        self.npy[key][:] = inputs.get(key, 0)

    dma = getattr(self, "camera_dma", None)
    if dma is None or not dma.upload(self, bufs):
      for i, key in enumerate(self.vision_input_names):
        np.copyto(self.frames[i], np.frombuffer(bufs[key].data, dtype=np.uint8, count=self.frame_copy_size))
      self.copy_inputs()
    self.input_queues['new_img'] = self.run_warp(**self.warp_inputs)
    if self.legacy is not None:
      warp = self.input_queues['new_img']
      bridge = getattr(self, "warp_bridge", None)
      if bridge is None:
        image = warp.numpy()
      else:
        try:
          image = bridge.convert(warp)
        except (ValueError, AttributeError, TypeError):
          # Layout/API incompatibility before dispatch. Never retry a failed CUDA sync.
          self.warp_bridge = None
          cloudlog.exception("Orin Warp input incompatible, reverting to NumPy")
          image = warp.numpy()
      model_output = self.legacy.step(image, {k: self.npy[k] for k in self.legacy.input_names})
    else:
      self.run_model(output_buffers=self.outputs, **self.input_queues)
      if self.chestnut and (err := Device[cast(str, self.outputs['outputs'].device)].error_state.host.view(fmt='q')[0]):
        raise RuntimeError(f"chestnut failed with {err}")
      model_output = self.copy_outputs().numpy()[0]
      if self.chestnut and not np.all(np.isfinite(model_output)):
        raise RuntimeError("model output not finite")
    if after_enqueue is not None:
      after_enqueue()
    outputs_dict = self.parser.parse_outputs(self.slice_outputs(model_output, self.output_slices))

    if SEND_RAW_PRED:
      outputs_dict['raw_pred'] = model_output.copy()
    return outputs_dict

  def warmup(self) -> None:
    dummy_frames = {k: np.zeros(self.frame_copy_size, dtype=np.uint8) for k in self.vision_input_names}
    eye = np.eye(3, dtype=np.float32)
    dims = {'desire_pulse': ModelConstants.DESIRE_LEN, 'traffic_convention': 2, 'action_t': 2}
    self.run(dummy_frames, dict.fromkeys(self.vision_input_names, eye), {k: np.zeros(v, dtype=np.float32) for k, v in dims.items()})
    self.packed_input[:] = 0
    for key in self.state_pairs:
      self.input_queues[key].assign(0).realize()
    if self.legacy is not None:
      self.legacy.reset()
    self.prev_desire[:] = 0


def main(demo=False):
  from contextlib import ExitStack
  with ExitStack() as cleanup:
    return _main(demo, cleanup)


def _main(demo, cleanup):
  cloudlog.warning("modeld init")

  # a cable is a chestnut on its way, unless a USB host is on it
  CHESTNUT = chestnut_compiled() and (chestnut_present() or (cable_connected() and not usb_host_connected()))
  if CHESTNUT:
    from tinygrad.runtime.ops_amd import AMDDevice
    AMDDevice.wait_timeout_ms = 3000
  params = Params()
  params.put_bool("ChestnutLoading", CHESTNUT)
  params.remove("ChestnutActive")

  gc.disable()

  # visionipc clients
  while True:
    available_streams = VisionIpcClient.available_streams("camerad", block=False)
    if available_streams:
      use_extra_client = VisionStreamType.VISION_STREAM_WIDE_ROAD in available_streams and VisionStreamType.VISION_STREAM_NARROW_ROAD in available_streams
      main_wide_camera = VisionStreamType.VISION_STREAM_NARROW_ROAD not in available_streams
      break
    time.sleep(.1)

  vipc_client_main_stream = VisionStreamType.VISION_STREAM_WIDE_ROAD if main_wide_camera else VisionStreamType.VISION_STREAM_NARROW_ROAD
  vipc_client_main = VisionIpcClient("camerad", vipc_client_main_stream, True)
  vipc_client_extra = VisionIpcClient("camerad", VisionStreamType.VISION_STREAM_WIDE_ROAD, False)
  cloudlog.warning(f"vision stream set up, main_wide_camera: {main_wide_camera}, use_extra_client: {use_extra_client}")

  while not vipc_client_main.connect(False):
    time.sleep(0.1)
  while use_extra_client and not vipc_client_extra.connect(False):
    time.sleep(0.1)

  cam_w, cam_h = vipc_client_main.width, vipc_client_main.height
  assert cam_w is not None and cam_h is not None
  cloudlog.warning(f"connected main cam with buffer size: {vipc_client_main.buffer_len} ({cam_w} x {cam_h})")
  if use_extra_client:
    cloudlog.warning(f"connected extra cam with buffer size: {vipc_client_extra.buffer_len} ({vipc_client_extra.width} x {vipc_client_extra.height})")

  st = time.monotonic()
  cloudlog.warning("loading model")
  model = None
  if CHESTNUT:
    big_model = None
    def load_big():
      nonlocal big_model
      try:
        wait_for_chestnut()
        m = ModelState(cam_w, cam_h, True)
        m.warmup()
        big_model = m
      except Exception:
        cloudlog.exception("big model load failed")
    loader = threading.Thread(target=load_big, daemon=True)
    loader.start()
    loader.join(BIG_MODEL_TIMEOUT)
    model = big_model
    if model is None and not params.get_bool("ChestnutRetry"):
      # a crank can cut the chestnut power during the load, retry once with an onroad cycle
      cloudlog.error("big model load failed, cycling onroad to retry")
      params.put_bool("ChestnutRetry", True)
      params.put_bool("OnroadCycleRequested", True)
    else:
      params.put_bool("ChestnutActive", model is not None)

  small_model = ModelState(cam_w, cam_h, False) if model is None or CHESTNUT else None
  if model is None:
    model = small_model
  assert model is not None
  params.put_bool("ChestnutLoading", False)
  cloudlog.warning(f"models loaded in {time.monotonic() - st:.1f}s, modeld starting "
                   f"(model={model.model_name or 'stock'})")

  if (use_extra_client and model.model_name and model.model_device == "CUDA"
      and not model.chestnut and os.getenv("TRT_MODEL_META")):
    from openpilot.selfdrive.modeld import trt_runner as tr
    expected_plan = tr.DEVICE_PLANS.get(model.model_name)
    if (expected_plan is not None and isinstance(model.legacy, tr.TrtModelRunner)
        and os.getenv("TRT_MODEL_META") == tr.DEFAULT_META
        and model.legacy.runner.meta.get("plan") == expected_plan
        and model.legacy.runner.meta.get("sock") == tr.DEFAULT_SOCKET):
      clients = (vipc_client_main, vipc_client_extra)
      if os.getenv("ORIN_CAMERA_DMA", "1") == "1":
        try:
          from openpilot.selfdrive.modeld.camera_dma import CameraDMA
          if all((v.width, v.height, v.stride, v.buffer_len) == (1920, 1080, 1920, 3110400) for v in clients):
            model.camera_dma = CameraDMA(model, Device["CUDA"], clients)
            cleanup.callback(model.camera_dma.close)
        except (ImportError, RuntimeError, OSError, AttributeError, TypeError, ValueError):
          cloudlog.exception("Using packed camera input")
      if os.getenv("ORIN_WARP_DIRECT", "1") == "1":
        try:
          from openpilot.selfdrive.modeld.warp_bridge import Bridge
          model.warp_bridge = Bridge(model.legacy.runner, model.model_name)
          cleanup.callback(model.warp_bridge.close)
        except (ImportError, RuntimeError, OSError, AttributeError, TypeError, ValueError):
          cloudlog.exception("Using NumPy Warp input")
      cloudlog.warning(f"Orin {model.model_name} TRT input setup dma={hasattr(model, 'camera_dma')} direct={hasattr(model, 'warp_bridge')}")

  config_realtime_process(7, 54)

  # messaging
  pub_socks = ["modelV2", "drivingModelData", "cameraOdometry", "modelDataV2SP", "noaLaneStatus"] + (["chestnutGpuState"] if CHESTNUT else [])
  pm = PubMaster(pub_socks)
  sm_services = ["deviceState", "carState", "narrowRoadCameraState", "extrinsicsCalibration", "driverMonitoringState",
                 "carControl", "controlsState", "lateralDelay", "bydNavInfo", "gpsLocationExternal"]
  if PC:
    # DM 在 PC 上禁用,driverMonitoringState 不再发布;避免无谓的订阅依赖。
    sm_services.remove("driverMonitoringState")
  sm = SubMaster(sm_services, ignore_alive=["bydNavInfo", "gpsLocationExternal"],
                 ignore_avg_freq=["bydNavInfo", "gpsLocationExternal"])
  try:
    from openpilot.selfdrive.modeld.byd_nav_input import BydNavInput
    byd_nav_input = BydNavInput()
  except Exception:
    byd_nav_input = None

  publish_state = PublishState()
  params = Params()
  chestnut_state = ChestnutGpuState(pm, model.chestnut) if CHESTNUT else None

  # setup filter to track dropped frames
  frame_dropped_filter = FirstOrderFilter(0., 10., 1. / ModelConstants.MODEL_RUN_FREQ)
  frame_id = 0
  last_vipc_frame_id = 0
  run_count = 0

  model_transform_main = np.zeros((3, 3), dtype=np.float32)
  model_transform_extra = np.zeros((3, 3), dtype=np.float32)
  extrinsics_calibration_seen = False
  buf_main, buf_extra = None, None
  meta_main = FrameMeta()
  meta_extra = FrameMeta()

  # Preview uses only process-local demo parameters. Never populate CarParams for other services.
  bench_preview = PC and ar_bench_active() and not params.get("CarParams") and not params.get_bool("IsEngaged")
  if demo or bench_preview:
    CP = get_demo_car_params()
    if bench_preview:
      cloudlog.warning("AR bench preview: demo parameters, no vehicle calibration")
      cameras = DEVICE_CAMERAS[("pc", "unknown")]
      narrow = get_camera_intrinsics_matrix("FcamIntrinsics", cameras.narrow_road)
      wide = get_camera_intrinsics_matrix("EcamIntrinsics", cameras.wide_road)
      neutral = np.zeros(3, dtype=np.float32)
      model_transform_main = get_warp_matrix(neutral, wide if main_wide_camera else narrow, False).astype(np.float32)
      model_transform_extra = get_warp_matrix(neutral, wide if use_extra_client or main_wide_camera else narrow, True).astype(np.float32)
      # Keep extrinsics_calibration_seen false. A neutral preview is not a calibrated vehicle.
  else:
    CP = messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams)
  cloudlog.info("modeld got CarParams: %s", CP.brand)

  # TODO this needs more thought, use .2s extra for now to estimate other delays
  # TODO Move smooth seconds to action function
  long_delay = CP.longitudinalActuatorDelay + LONG_SMOOTH_SECONDS
  prev_action = log.ModelDataV2.Action()

  DH = DesireHelper()
  RELC = RoadEdgeLaneChangeController()
  blendful = Blendful()
  blendful_enabled = False

  while True:
    # Keep receiving frames until we are at least 1 frame ahead of previous extra frame
    while meta_main.timestamp_sof < meta_extra.timestamp_sof + 25000000:
      buf_main = vipc_client_main.recv()
      meta_main = FrameMeta(vipc_client_main)
      if buf_main is None:
        break

    if buf_main is None:
      cloudlog.debug("vipc_client_main no frame")
      continue

    if use_extra_client:
      # Keep receiving extra frames until frame id matches main camera
      while True:
        buf_extra = vipc_client_extra.recv()
        meta_extra = FrameMeta(vipc_client_extra)
        if buf_extra is None or meta_main.timestamp_sof < meta_extra.timestamp_sof + 25000000:
          break

      if buf_extra is None:
        cloudlog.debug("vipc_client_extra no frame")
        continue

      if abs(meta_main.timestamp_sof - meta_extra.timestamp_sof) > 10000000:
        cloudlog.error(f"frames out of sync! main: {meta_main.frame_id} ({meta_main.timestamp_sof / 1e9:.5f}),\
                         extra: {meta_extra.frame_id} ({meta_extra.timestamp_sof / 1e9:.5f})")

    else:
      # Use single camera
      buf_extra = buf_main
      meta_extra = meta_main

    sm.update(0)
    if bench_preview and run_count % 10 == 0 and (not ar_bench_active() or params.get("CarParams") or params.get_bool("IsEngaged")):
      cloudlog.warning("AR bench preview session ended")
      return
    desire = DH.desire
    # PC 上没有 DM,沿用之前检测/保存的右舵标记。
    is_rhd = params.get_bool("IsRhdDetected") if PC else sm["driverMonitoringState"].isRHD
    frame_id = sm["narrowRoadCameraState"].frameId
    v_ego = max(sm["carState"].vEgo, 0.)
    model.lat_delay = get_lat_delay(params, sm["lateralDelay"].lateralDelay)
    lat_delay = sm["lateralDelay"].lateralDelay + LAT_SMOOTH_SECONDS
    if sm.frame % 60 == 0:
      blendful_enabled = params.get_bool("Blendful")
    if not bench_preview and sm.updated["extrinsicsCalibration"] and sm.seen['narrowRoadCameraState'] and sm.seen['deviceState']:
      device_from_calib_euler = np.array(sm["extrinsicsCalibration"].rpyCalib, dtype=np.float32)
      dc = DEVICE_CAMERAS[(str(sm['deviceState'].deviceType), str(sm['narrowRoadCameraState'].sensor))]
      fcam_intrinsics = get_camera_intrinsics_matrix("FcamIntrinsics", dc.narrow_road)
      ecam_intrinsics = get_camera_intrinsics_matrix("EcamIntrinsics", dc.wide_road)
      main_intrinsics = ecam_intrinsics if main_wide_camera else fcam_intrinsics
      model_transform_main = get_warp_matrix(device_from_calib_euler, main_intrinsics, False).astype(np.float32)
      has_wide_camera = use_extra_client or main_wide_camera
      extra_intrinsics = ecam_intrinsics if has_wide_camera else fcam_intrinsics
      model_transform_extra = get_warp_matrix(device_from_calib_euler, extra_intrinsics, True).astype(np.float32)
      extrinsics_calibration_seen = True

    traffic_convention = np.zeros(2)
    traffic_convention[int(is_rhd)] = 1

    vec_desire = np.zeros(ModelConstants.DESIRE_LEN, dtype=np.float32)
    if desire >= 0 and desire < ModelConstants.DESIRE_LEN:
      vec_desire[desire] = 1

    # tracked dropped frames
    vipc_dropped_frames = max(0, meta_main.frame_id - last_vipc_frame_id - 1)
    frames_dropped = frame_dropped_filter.update(min(vipc_dropped_frames, 10))
    if run_count < 10: # let frame drops warm up
      frame_dropped_filter.x = 0.
      frames_dropped = 0.
    run_count = run_count + 1

    frame_drop_ratio = frames_dropped / (1 + frames_dropped)

    bufs = {name: buf_extra if 'big' in name else buf_main for name in model.vision_input_names}
    transforms = {name: model_transform_extra if 'big' in name else model_transform_main for name in model.vision_input_names}
    frame_delay = DT_MDL # compensate for time passed since the frame was captured: current_time - timestamp_eof is 50ms on average
    action_delay = DT_MDL / 2 # middle of the interval between model output (current state) and next frame (expected state)
    lat_action_t = lat_delay + frame_delay + action_delay
    long_action_t = long_delay + frame_delay + action_delay
    inputs: dict[str, np.ndarray] = {
      'desire_pulse': vec_desire,
      'traffic_convention': traffic_convention,
      'action_t': np.array([lat_action_t, long_action_t], dtype=np.float32),
    }
    if byd_nav_input is not None:
      inputs.update(byd_nav_input.update(sm))
    # Only the opt-in, validated navigation input for THIS frame can request
    # a virtual blinker. Missing GPS, a disabled switch or stale data fail closed.
    nav_accepted = 'navigation' in inputs and sm.valid['bydNavInfo']

    mt1 = time.perf_counter()
    try:
      send_chestnut = (chestnut_state is not None and
                       run_count % round(ModelConstants.MODEL_RUN_FREQ / SERVICE_LIST['chestnutGpuState'].frequency) == 0)
      model_output = model.run(bufs, transforms, inputs, chestnut_state.send if send_chestnut else None)
    except Exception:
      if not model.chestnut:
        raise
      # fallback to small model
      cloudlog.exception("big model failed, fall back to small")
      params.put_bool("ChestnutActive", False)
      assert small_model is not None
      model = small_model
      assert model is not None
      if chestnut_state is not None:
        chestnut_state.big = False
      run_count = 0
      model_output = None
    mt2 = time.perf_counter()
    model_execution_time = mt2 - mt1

    if model_output is not None:
      modelv2_send = messaging.new_message('modelV2')
      drivingdata_send = messaging.new_message('drivingModelData')
      posenet_send = messaging.new_message('cameraOdometry')
      mdv2sp_send = messaging.new_message('modelDataV2SP')

      if not sm['carControl'].latActive:
        prev_action.desiredCurvature = sm['controlsState'].curvature
      blendful_active = desire == log.Desire.none and DH.lane_change_state == log.LaneChangeState.off
      action = get_action_from_model(model_output, prev_action, lat_action_t, long_action_t, v_ego,
                                     partial(blendful.update, model_output, v_ego, blendful_active, enabled=blendful_enabled))
      prev_action = action
      fill_model_msg(modelv2_send, model_output, action,
                     publish_state, meta_main.frame_id, meta_extra.frame_id, frame_id,
                     frame_drop_ratio, meta_main.timestamp_eof, model_execution_time, extrinsics_calibration_seen)
      modelv2_send.modelV2.big = model.chestnut

      desire_state = modelv2_send.modelV2.meta.desireState
      l_lane_change_prob = desire_state[log.Desire.laneChangeLeft]
      r_lane_change_prob = desire_state[log.Desire.laneChangeRight]
      lane_change_prob = l_lane_change_prob + r_lane_change_prob
      left_edge, right_edge = RELC.update_and_fill(modelv2_send.modelV2, mdv2sp_send.modelDataV2SP, v_ego)
      # bydNavInfo age: logMonoTime shares this process's monotonic clock
      # (same idiom as timed.py); before the first packet the feed is "stale".
      nav = sm['bydNavInfo'] if nav_accepted and sm.seen['bydNavInfo'] else None
      nav_age = time.monotonic() - sm.logMonoTime['bydNavInfo'] / 1e9 if nav is not None else float('inf')
      DH.update(sm['carState'], sm['carControl'].latActive, lane_change_prob, left_edge, right_edge,
                byd_nav=nav, nav_age=nav_age, model_v2=modelv2_send.modelV2)
      modelv2_send.modelV2.meta.laneChangeState = DH.lane_change_state
      modelv2_send.modelV2.meta.laneChangeDirection = DH.lane_change_direction
      noa_send = messaging.new_message('noaLaneStatus')
      DH.fill_noa_lane_status(noa_send.noaLaneStatus)
      mdv2sp_send.valid = modelv2_send.valid
      mdv2sp_send.modelDataV2SP.laneTurnDirection = DH.lane_turn_direction
      mdv2sp_send.modelDataV2SP.blendfulCurvature = blendful.curvature
      mdv2sp_send.modelDataV2SP.blendfulTrust = float(blendful.trust)
      mdv2sp_send.modelDataV2SP.modelCurvature = float(blendful.model_curvature)
      mdv2sp_send.modelDataV2SP.blendfulGoingAround = bool(blendful.going_around)
      mdv2sp_send.modelDataV2SP.blendfulLeftProb = blendful.l_prob
      mdv2sp_send.modelDataV2SP.blendfulRightProb = blendful.r_prob
      mdv2sp_send.modelDataV2SP.blendfulLaneWidth = float(blendful.lane_width.x)

      fill_driving_model_data(drivingdata_send, modelv2_send)
      fill_pose_msg(posenet_send, model_output, meta_main.frame_id, vipc_dropped_frames, meta_main.timestamp_eof, extrinsics_calibration_seen)
      pm.send('modelV2', modelv2_send)
      pm.send('drivingModelData', drivingdata_send)
      pm.send('cameraOdometry', posenet_send)
      pm.send('modelDataV2SP', mdv2sp_send)
      pm.send('noaLaneStatus', noa_send)
    last_vipc_frame_id = meta_main.frame_id

if __name__ == "__main__":
  try:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true', help='A boolean for demo mode.')
    args = parser.parse_args()
    main(demo=args.demo)
  except KeyboardInterrupt:
    cloudlog.warning("got SIGINT")
