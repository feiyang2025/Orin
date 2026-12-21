#!/usr/bin/env python3
'''
This process finds calibration values. More info on what these calibration values
are can be found here https://github.com/commaai/openpilot/tree/master/openpilot/common/transformations
While the roll calibration is a real value that can be estimated, here we assume it's zero,
and the image input into the neural network is not corrected for roll.
'''

import os
import capnp
import numpy as np
from typing import NoReturn

from openpilot.cereal import log
from opendbc.car.structs import car
import openpilot.cereal.messaging as messaging
from openpilot.common.hardware import HARDWARE
from openpilot.common.constants import CV
from openpilot.common.params import Params
from openpilot.common.realtime import config_realtime_process
from openpilot.common.transformations.orientation import rot_from_euler, euler_from_rot
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.locationd.learned_params_store import (
  LearnedParamsStore, calib_status_name, keep_more_valid_blocks, legacy_calib_entry,
)

MIN_SPEED_FILTER = 15 * CV.MPH_TO_MS
MAX_VEL_ANGLE_STD = np.radians(0.25)
MAX_YAW_RATE_FILTER = np.radians(2)  # per second

MAX_HEIGHT_STD = np.exp(-3.5)

# This is at model frequency, blocks needed for efficiency
SMOOTH_CYCLES = 10
BLOCK_SIZE = 100
INPUTS_NEEDED = 5   # Minimum blocks needed for valid calibration
INPUTS_WANTED = 50   # We want a little bit more than we need for stability
MAX_ALLOWED_YAW_SPREAD = np.radians(2)
MAX_ALLOWED_PITCH_SPREAD = np.radians(4)
RPY_INIT = np.array([0.0,0.0,0.0])
WIDE_FROM_DEVICE_EULER_INIT = np.array([0.0, 0.0, 0.0])
HEIGHT_INIT = np.array([1.22])

# These values are needed to accommodate the model frame in the narrow cam
if HARDWARE.get_device_type() == 'mici':
  PITCH_LIMITS = np.array([-0.143101, 0.22235988])
else:
  PITCH_LIMITS = np.array([-0.09074112085129739, 0.17])
YAW_LIMITS = np.array([-0.06912048084718224, 0.06912048084718235])
DEBUG = os.getenv("DEBUG") is not None


def is_calibration_valid(rpy: np.ndarray) -> bool:
  return (PITCH_LIMITS[0] < rpy[1] < PITCH_LIMITS[1]) and (YAW_LIMITS[0] < rpy[2] < YAW_LIMITS[1])


def sanity_clip(rpy: np.ndarray) -> np.ndarray:
  if np.isnan(rpy).any():
    rpy = RPY_INIT
  return np.array([rpy[0],
                   np.clip(rpy[1], PITCH_LIMITS[0] - .005, PITCH_LIMITS[1] + .005),
                   np.clip(rpy[2], YAW_LIMITS[0] - .005, YAW_LIMITS[1] + .005)])

def moving_avg_with_linear_decay(prev_mean: np.ndarray, new_val: np.ndarray, idx: int, block_size: float) -> np.ndarray:
  return (idx*prev_mean + (block_size - idx) * new_val) / block_size

class Calibrator:
  def __init__(self, param_put: bool = False, fingerprint: str | None = None):
    self.param_put = param_put
    # The extrinsics describe where *this* car's camera points, so the cache is keyed by
    # carFingerprint. With one global blob, switching vehicles puts car B on car A's numbers: it
    # reports "calibrated" immediately, the model is warped wrong, and lateral control fights the
    # driver until the spread check below finally trips - minutes later.
    self.fingerprint = fingerprint or ""
    self.store = LearnedParamsStore("CalibrationParams", legacy_decoder=legacy_calib_entry) if param_put else None
    # Set when a reset is deliberate (the mount moved / we switched cars) and must survive the
    # monotonic-progress guard in save_cache().
    self._force_save = False

    self.not_car = False

    # Read saved calibration for this vehicle. Absent means uncalibrated, which is the honest answer
    # for "this car has never been calibrated" - it is never filled in from another car's values.
    rpy_init = RPY_INIT
    wide_from_device_euler = WIDE_FROM_DEVICE_EULER_INIT
    height = HEIGHT_INIT
    valid_blocks = 0
    self.cal_status = log.ExtrinsicsCalibration.Status.uncalibrated

    if self.store is not None:
      try:
        cached = self.store.load(self.fingerprint)
        if cached is not None:
          rpy_init = np.array(cached.get("rpy") or [])
          valid_blocks = int(cached.get("validBlocks", 0))
          wide_from_device_euler = np.array(cached.get("wideFromDeviceEuler") or [])
          height = np.array(cached.get("height") or [])
          if len(rpy_init) != 3:
            cloudlog.warning(f"CalibrationParams entry for {self.fingerprint} has {len(rpy_init)} rpy values, starting uncalibrated")
            rpy_init, valid_blocks = RPY_INIT, 0
            wide_from_device_euler, height = WIDE_FROM_DEVICE_EULER_INIT, HEIGHT_INIT
      except Exception:
        cloudlog.exception("Error reading cached CalibrationParams")

    self.reset(rpy_init, valid_blocks, wide_from_device_euler, height)
    self.seeded = self.valid_blocks > 0
    self.update_status()

  def reset(self, rpy_init: np.ndarray = RPY_INIT,
                  valid_blocks: int = 0,
                  wide_from_device_euler_init: np.ndarray = WIDE_FROM_DEVICE_EULER_INIT,
                  height_init: np.ndarray = HEIGHT_INIT,
                  smooth_from: np.ndarray | None = None) -> None:
    if not np.isfinite(rpy_init).all():
      self.rpy = RPY_INIT.copy()
    else:
      self.rpy = rpy_init.copy()

    if not np.isfinite(height_init).all() or len(height_init) != 1:
      self.height = HEIGHT_INIT.copy()
    else:
      self.height = height_init.copy()

    if not np.isfinite(wide_from_device_euler_init).all() or len(wide_from_device_euler_init) != 3:
      self.wide_from_device_euler = WIDE_FROM_DEVICE_EULER_INIT.copy()
    else:
      self.wide_from_device_euler = wide_from_device_euler_init.copy()

    if not np.isfinite(valid_blocks) or valid_blocks < 0:
      self.valid_blocks = 0
    else:
      self.valid_blocks = valid_blocks

    self.rpys = np.tile(self.rpy, (INPUTS_WANTED, 1))
    self.wide_from_device_eulers = np.tile(self.wide_from_device_euler, (INPUTS_WANTED, 1))
    self.heights = np.tile(self.height, (INPUTS_WANTED, 1))

    self.idx = 0
    self.block_idx = 0
    self.v_ego = 0.0

    if smooth_from is None:
      self.old_rpy = RPY_INIT
      self.old_rpy_weight = 0.0
    else:
      self.old_rpy = smooth_from
      self.old_rpy_weight = 1.0

  def get_valid_idxs(self) -> list[int]:
    # exclude current block_idx from validity window
    before_current = list(range(self.block_idx))
    after_current = list(range(min(self.valid_blocks, self.block_idx + 1), self.valid_blocks))
    return before_current + after_current

  def update_status(self) -> None:
    valid_idxs = self.get_valid_idxs()
    if valid_idxs:
      self.wide_from_device_euler = np.mean(self.wide_from_device_eulers[valid_idxs], axis=0)
      self.height = np.mean(self.heights[valid_idxs], axis=0)
      rpys = self.rpys[valid_idxs]
      self.rpy = np.mean(rpys, axis=0)
      max_rpy_calib = np.array(np.max(rpys, axis=0))
      min_rpy_calib = np.array(np.min(rpys, axis=0))
      self.calib_spread = np.abs(max_rpy_calib - min_rpy_calib)
    else:
      self.calib_spread = np.zeros(3)

    if self.valid_blocks < INPUTS_NEEDED:
      if self.cal_status == log.ExtrinsicsCalibration.Status.recalibrating:
        self.cal_status = log.ExtrinsicsCalibration.Status.recalibrating
      else:
        self.cal_status = log.ExtrinsicsCalibration.Status.uncalibrated
    elif is_calibration_valid(self.rpy):
      self.cal_status = log.ExtrinsicsCalibration.Status.calibrated
    else:
      self.cal_status = log.ExtrinsicsCalibration.Status.invalid

    # If spread is too high, assume mounting was changed and reset to last block.
    # Make the transition smooth. Abrupt transitions are not good for feedback loop through supercombo model.
    # TODO: add height spread check with smooth transition too
    spread_too_high = self.calib_spread[1] > MAX_ALLOWED_PITCH_SPREAD or self.calib_spread[2] > MAX_ALLOWED_YAW_SPREAD
    if spread_too_high and self.cal_status == log.ExtrinsicsCalibration.Status.calibrated:
      self.reset(self.rpys[self.block_idx - 1], valid_blocks=1, smooth_from=self.rpy)
      self.cal_status = log.ExtrinsicsCalibration.Status.recalibrating
      # This reset is a decision, not an accident: the mount moved, or the car changed mid-route.
      # It has to reach storage even though it lowers progress, otherwise the guard in save_cache()
      # keeps the stale entry and the next power cycle restores exactly the state we just rejected.
      self._force_save = True

    write_this_cycle = (self.idx == 0) and (self.block_idx % (INPUTS_WANTED//5) == 5)
    if self.param_put and (write_this_cycle or self._force_save):
      self.save_cache(force=self._force_save)
      self._force_save = False

  def handle_v_ego(self, v_ego: float) -> None:
    self.v_ego = v_ego

  def get_smooth_rpy(self) -> np.ndarray:
    if self.old_rpy_weight > 0:
      return self.old_rpy_weight * self.old_rpy + (1.0 - self.old_rpy_weight) * self.rpy
    else:
      return self.rpy

  def cache_entry(self) -> dict:
    """Serialisable snapshot of this vehicle's extrinsics, in the store's JSON layout.

    Mirrors what used to be persisted as a capnp blob: the smoothed rpy, the block count, the
    wide-angle mount euler and the camera height. calStatus is stored as text so the entry reads as
    "calibrated" rather than as an opaque int.
    """
    return {
      "rpy": [float(v) for v in self.get_smooth_rpy()],
      "validBlocks": int(self.valid_blocks),
      "wideFromDeviceEuler": [float(v) for v in self.wide_from_device_euler],
      "height": [float(v) for v in self.height],
      "calStatus": calib_status_name(self.cal_status),
    }

  def save_cache(self, force: bool = False) -> bool:
    """Persists this vehicle's extrinsics. Never lowers progress unless the reset was deliberate,
    so a car that has just been switched to cannot overwrite the car it replaced."""
    if self.store is None:
      return False
    return self.store.save(self.fingerprint, self.cache_entry(), keep=keep_more_valid_blocks, force=force)

  def handle_cam_odom(self, trans: list[float],
                            rot: list[float],
                            wide_from_device_euler: list[float],
                            trans_std: list[float],
                            road_transform_trans: list[float],
                            road_transform_trans_std: list[float]) -> np.ndarray | None:
    self.old_rpy_weight = max(0.0, self.old_rpy_weight - 1/SMOOTH_CYCLES)

    straight_and_fast = ((self.v_ego > MIN_SPEED_FILTER) and (trans[0] > MIN_SPEED_FILTER) and (abs(rot[2]) < MAX_YAW_RATE_FILTER))
    angle_std_threshold = MAX_VEL_ANGLE_STD
    height_std_threshold = MAX_HEIGHT_STD
    rpy_certain = np.arctan2(trans_std[1], trans[0]) < angle_std_threshold
    if len(road_transform_trans_std) == 3:
      height_certain = road_transform_trans_std[2] < height_std_threshold
    else:
      height_certain = True

    certain_if_calib = (rpy_certain and height_certain) or (self.valid_blocks < INPUTS_NEEDED)
    if not (straight_and_fast and certain_if_calib):
      return None

    observed_rpy = np.array([0,
                             -np.arctan2(trans[2], trans[0]),
                             np.arctan2(trans[1], trans[0])])
    new_rpy = euler_from_rot(rot_from_euler(self.get_smooth_rpy()).dot(rot_from_euler(observed_rpy)))
    new_rpy = sanity_clip(new_rpy)

    if len(wide_from_device_euler) == 3:
      new_wide_from_device_euler = np.array(wide_from_device_euler)
    else:
      new_wide_from_device_euler = WIDE_FROM_DEVICE_EULER_INIT

    if (len(road_transform_trans) == 3):
      new_height = np.array([road_transform_trans[2]])
    else:
      new_height = HEIGHT_INIT

    self.rpys[self.block_idx] = moving_avg_with_linear_decay(self.rpys[self.block_idx], new_rpy, self.idx, float(BLOCK_SIZE))
    self.wide_from_device_eulers[self.block_idx] = moving_avg_with_linear_decay(self.wide_from_device_eulers[self.block_idx],
                                                                                new_wide_from_device_euler, self.idx, float(BLOCK_SIZE))
    self.heights[self.block_idx] = moving_avg_with_linear_decay(self.heights[self.block_idx], new_height, self.idx, float(BLOCK_SIZE))

    self.idx = (self.idx + 1) % BLOCK_SIZE
    if self.idx == 0 and not self.seeded:
      # first block's rpy can be many degrees off on steep windshields, only change the warp
      # without saving it which could trigger recalibration on completion
      self.seeded = True
      self.rpy = self.rpys[0].copy()
    elif self.idx == 0:
      self.block_idx += 1
      self.valid_blocks = max(self.block_idx, self.valid_blocks)
      self.block_idx = self.block_idx % INPUTS_WANTED

    self.update_status()

    return new_rpy

  def get_msg(self, valid: bool) -> capnp.lib.capnp._DynamicStructBuilder:
    smooth_rpy = self.get_smooth_rpy()

    msg = messaging.new_message('extrinsicsCalibration')
    msg.valid = valid

    extrinsicsCalibration = msg.extrinsicsCalibration
    extrinsicsCalibration.validBlocks = self.valid_blocks
    extrinsicsCalibration.calStatus = self.cal_status
    extrinsicsCalibration.calPerc = min(100 * ((self.seeded + self.valid_blocks) * BLOCK_SIZE + self.idx) // ((1 + INPUTS_NEEDED) * BLOCK_SIZE), 100)
    extrinsicsCalibration.rpyCalib = smooth_rpy.tolist()
    extrinsicsCalibration.rpyCalibSpread = self.calib_spread.tolist()
    extrinsicsCalibration.wideFromDeviceEuler = self.wide_from_device_euler.tolist()
    extrinsicsCalibration.height = self.height.tolist()

    if self.not_car:
      extrinsicsCalibration.validBlocks = INPUTS_NEEDED
      extrinsicsCalibration.calStatus = log.ExtrinsicsCalibration.Status.calibrated
      extrinsicsCalibration.calPerc = 100.
      extrinsicsCalibration.rpyCalib = [0, 0, 0]
      extrinsicsCalibration.rpyCalibSpread = self.calib_spread.tolist()

    return msg

  def send_data(self, pm: messaging.PubMaster, valid: bool) -> None:
    pm.send('extrinsicsCalibration', self.get_msg(valid))


def main() -> NoReturn:
  config_realtime_process([0, 1, 2, 3], 5)

  pm = messaging.PubMaster(['extrinsicsCalibration'])
  sm = messaging.SubMaster(['cameraOdometry', 'carState'], poll='cameraOdometry')

  params_reader = Params()
  CP = messaging.log_from_bytes(params_reader.get("CarParams", block=True), car.CarParams)

  # card writes CarParams before onroad processes start, and manager cycles them whenever the car
  # changes, so the fingerprint is known before a single block is accumulated or saved.
  cloudlog.info(f"calibrationd: vehicle is {CP.carFingerprint}, extrinsics are keyed on it")
  calibrator = Calibrator(param_put=True, fingerprint=CP.carFingerprint)
  calibrator.not_car = CP.notCar

  while 1:
    timeout = 0 if sm.frame == -1 else 100
    sm.update(timeout)

    if sm.updated['cameraOdometry']:
      calibrator.handle_v_ego(sm['carState'].vEgo)
      new_rpy = calibrator.handle_cam_odom(sm['cameraOdometry'].trans,
                                           sm['cameraOdometry'].rot,
                                           sm['cameraOdometry'].wideFromDeviceEuler,
                                           sm['cameraOdometry'].transStd,
                                           sm['cameraOdometry'].roadTransformTrans,
                                           sm['cameraOdometry'].roadTransformTransStd)

      if DEBUG and new_rpy is not None:
        print('got new rpy', new_rpy)

    # 4Hz driven by cameraOdometry
    if sm.frame % 5 == 0:
      calibrator.send_data(pm, sm.all_checks())


if __name__ == "__main__":
  main()
