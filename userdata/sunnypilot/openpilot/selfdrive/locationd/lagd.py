#!/usr/bin/env python3
import os
import time
import numpy as np
import capnp
from collections import deque
from functools import partial

import openpilot.cereal.messaging as messaging
from openpilot.cereal import log
from opendbc.car.structs import car
from openpilot.cereal.services import SERVICE_LIST
from openpilot.common.params import Params
from openpilot.common.realtime import config_realtime_process
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.locationd.helpers import PoseCalibrator, Pose, fft_next_good_size, parabolic_peak_interp
from openpilot.selfdrive.locationd.learned_params_store import (
  LearnedParamsStore, keep_more_blocks, legacy_delay_entry,
)
from openpilot.sunnypilot.livedelay.lagd_toggle import LagdToggle

BLOCK_SIZE = 100
BLOCK_NUM = 50
BLOCK_NUM_NEEDED = 5
MOVING_WINDOW_SEC = 60.0
MIN_OKAY_WINDOW_SEC = 25.0
MIN_RECOVERY_BUFFER_SEC = 2.0
# Stock requires 50 mph (22.4 m/s). On this car the controller already works from ~50 km/h and a
# 22 m/s gate means a normal urban/highway mix never satisfies it, so the learner sat at 0 blocks
# forever. 15 m/s matches the torque learner's floor and still keeps the signal-to-noise high
# enough for the correlation to lock on.
MIN_VEGO = 15.0
MIN_ABS_YAW_RATE = 0.0
MAX_YAW_RATE_SANITY_CHECK = 1.0
MIN_NCC = 0.95
# Search window. The ceiling is widened from stock 0.65 s to 1.0 s: a narrow window makes the NCC
# peak easy to confuse with its own border and leaves no room for a car with a slower rack.
# The floor stays at 0.15 s on purpose. It is not cosmetic: when samples are masked out (steering
# override, saturation, disengage) the desired and actual signals partially collapse toward each
# other and the correlation grows a spurious peak at zero lag. Excluding lags near zero is what
# keeps that artefact out of the estimate.
MIN_LAG = 0.15
MAX_LAG = 1.0
MAX_LAG_STD = 0.1
MAX_LAT_ACCEL = 2.0
MAX_LAT_ACCEL_DIFF = 0.6
MIN_CONFIDENCE = 0.7
# NOTE: there is deliberately no CAN yaw-rate fallback here, unlike torqued.
# Measured on route 000000b7 (65 min, IMU dead the whole time): falling back to carState.yawRate
# unblocks the per-frame gates (la_agreement failures drop from dominant to 2%) but still yields
# 0 blocks, split between corr<MIN_NCC (8149 ticks) and not_enough_okay_pts (8007 ticks). The reason
# is SNR, not thresholds: comparing carState.yawRate against the calibrated IMU yaw rate over route
# 000000b2 gives a bias of only -0.0014 rad/s but a std of 0.0163 rad/s. At 20 m/s that noise is
# ~0.32 m/s^2 of lateral-accel error, while a straight cruise produces a signal of only ~0.1 m/s^2,
# so NCC can never honestly reach 0.95 - relaxing MIN_NCC would just fit noise into the delay
# estimate. Delay learning therefore still requires the phone IMU; the effective fix is keeping
# accelerometer/gyroscope publishing at all, not loosening a quality gate.
PAUSE_LOG_PERIOD = 60.0  # s between "still paused" reminders

CORR_BORDER_OFFSET = 5
LAG_CANDIDATE_CORR_THRESHOLD = 0.9
# Masked smoothing applied to both signals before correlation. Kept because it measurably
# improves the NCC peak on the noisy yaw-rate signal; it cannot mask a window out because the
# moving average divides by the mask mass and only produces NaN where the window is fully masked.
SMOOTH_K = 5
SMOOTH_SIGMA = 1.0

VERSION = 1  # bump this to invalidate old parameter caches


def masked_symmetric_moving_average(x: np.ndarray, mask: np.ndarray, k: int, sigma: float) -> np.ndarray:
  assert k >= 1 and k % 2 == 1, "k must be positive and odd"
  pad = k // 2
  i = np.arange(k) - pad
  w = np.exp(-0.5 * (i / sigma) ** 2)
  w /= w.sum()
  xp = np.pad(x * mask, pad, mode="edge")
  mp = np.pad(mask, pad, mode="edge")
  num = np.convolve(xp, w, mode="valid")
  den = np.convolve(mp, w, mode="valid")
  return np.divide(num, den, out=np.full_like(num, np.nan, dtype=np.float64), where=den != 0)


def masked_normalized_cross_correlation(expected_sig: np.ndarray, actual_sig: np.ndarray, mask: np.ndarray, n: int):
  """
  References:
    D. Padfield. "Masked FFT registration". In Proc. Computer Vision and
    Pattern Recognition, pp. 2918-2925 (2010).
    :DOI:`10.1109/CVPR.2010.5540032`
  """

  eps = np.finfo(np.float64).eps
  expected_sig = np.asarray(expected_sig, dtype=np.float64)
  actual_sig = np.asarray(actual_sig, dtype=np.float64)

  expected_sig[~mask] = 0.0
  actual_sig[~mask] = 0.0

  rotated_expected_sig = expected_sig[::-1]
  rotated_mask = mask[::-1]

  fft = partial(np.fft.fft, n=n)

  actual_sig_fft = fft(actual_sig)
  rotated_expected_sig_fft = fft(rotated_expected_sig)
  actual_mask_fft = fft(mask.astype(np.float64))
  rotated_mask_fft = fft(rotated_mask.astype(np.float64))

  number_overlap_masked_samples = np.fft.ifft(rotated_mask_fft * actual_mask_fft).real
  number_overlap_masked_samples[:] = np.round(number_overlap_masked_samples)
  number_overlap_masked_samples[:] = np.fmax(number_overlap_masked_samples, eps)
  masked_correlated_actual_fft = np.fft.ifft(rotated_mask_fft * actual_sig_fft).real
  masked_correlated_expected_fft = np.fft.ifft(actual_mask_fft * rotated_expected_sig_fft).real

  numerator = np.fft.ifft(rotated_expected_sig_fft * actual_sig_fft).real
  numerator -= masked_correlated_actual_fft * masked_correlated_expected_fft / number_overlap_masked_samples

  actual_squared_fft = fft(actual_sig ** 2)
  actual_sig_denom = np.fft.ifft(rotated_mask_fft * actual_squared_fft).real
  actual_sig_denom -= masked_correlated_actual_fft ** 2 / number_overlap_masked_samples
  actual_sig_denom[:] = np.fmax(actual_sig_denom, 0.0)

  rotated_expected_squared_fft = fft(rotated_expected_sig ** 2)
  expected_sig_denom = np.fft.ifft(actual_mask_fft * rotated_expected_squared_fft).real
  expected_sig_denom -= masked_correlated_expected_fft ** 2 / number_overlap_masked_samples
  expected_sig_denom[:] = np.fmax(expected_sig_denom, 0.0)

  denom = np.sqrt(actual_sig_denom * expected_sig_denom)

  # zero-out samples with very small denominators
  tol = 1e3 * eps * np.max(np.abs(denom), keepdims=True)
  nonzero_indices = denom > tol

  ncc = np.zeros_like(denom, dtype=np.float64)
  ncc[nonzero_indices] = numerator[nonzero_indices] / denom[nonzero_indices]
  np.clip(ncc, -1, 1, out=ncc)

  return ncc


class Points:
  def __init__(self, num_points: int):
    self.times = deque[float]([0.0] * num_points, maxlen=num_points)
    self.okay = deque[bool]([False] * num_points, maxlen=num_points)
    self.desired = deque[float]([0.0] * num_points, maxlen=num_points)
    self.actual = deque[float]([0.0] * num_points, maxlen=num_points)

  @property
  def num_points(self):
    return len(self.desired)

  @property
  def num_okay(self):
    return np.count_nonzero(self.okay)

  def update(self, t: float, desired: float, actual: float, okay: bool):
    self.times.append(t)
    self.okay.append(okay)
    self.desired.append(desired)
    self.actual.append(actual)

  def get(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    return np.array(self.times), np.array(self.desired), np.array(self.actual), np.array(self.okay)


class BlockAverage:
  def __init__(self, num_blocks: int, block_size: int, valid_blocks: int, initial_value: float, idx: int = 0):
    self.num_blocks = num_blocks
    self.block_size = block_size
    self.block_idx = valid_blocks % num_blocks
    # idx is the in-block cursor; it is persisted so a restart resumes mid-block instead of
    # discarding up to BLOCK_SIZE (25 s of driving at 4 Hz) of accumulated averages
    self.idx = idx

    self.values = np.tile(initial_value, (num_blocks, 1))
    self.valid_blocks = valid_blocks

  def update(self, value: float):
    self.values[self.block_idx] = (self.idx * self.values[self.block_idx] + value) / (self.idx + 1)
    self.idx = (self.idx + 1) % self.block_size
    if self.idx == 0:
      self.block_idx = (self.block_idx + 1) % self.num_blocks
      self.valid_blocks = min(self.valid_blocks + 1, self.num_blocks)

  def get(self) -> tuple[float, float, float, float]:
    valid_block_idx = [i for i in range(self.valid_blocks) if i != self.block_idx]
    valid_and_current_idx = valid_block_idx + ([self.block_idx] if self.idx > 0 else [])

    if len(valid_block_idx) > 0:
      valid_mean = float(np.mean(self.values[valid_block_idx], axis=0).item())
      valid_std = float(np.std(self.values[valid_block_idx], axis=0).item())
    else:
      valid_mean, valid_std = float('nan'), float('nan')

    if len(valid_and_current_idx) > 0:
      current_mean = float(np.mean(self.values[valid_and_current_idx], axis=0).item())
      current_std = float(np.std(self.values[valid_and_current_idx], axis=0).item())
    else:
      current_mean, current_std = float('nan'), float('nan')

    return valid_mean, valid_std, current_mean, current_std


class LateralLagEstimator:
  inputs = {"carControl", "carState", "controlsState", "extrinsicsCalibration", "deviceMotion"}

  def __init__(self, CP: car.CarParams, dt: float,
               block_count: int = BLOCK_NUM, min_valid_block_count: int = BLOCK_NUM_NEEDED, block_size: int = BLOCK_SIZE,
               window_sec: float = MOVING_WINDOW_SEC, okay_window_sec: float = MIN_OKAY_WINDOW_SEC, min_recovery_buffer_sec: float = MIN_RECOVERY_BUFFER_SEC,
               min_vego: float = MIN_VEGO, min_yr: float = MIN_ABS_YAW_RATE, min_ncc: float = MIN_NCC,
               max_lat_accel: float = MAX_LAT_ACCEL, max_lat_accel_diff: float = MAX_LAT_ACCEL_DIFF, min_confidence: float = MIN_CONFIDENCE):
    self.dt = dt
    self.window_sec = window_sec
    self.okay_window_sec = okay_window_sec
    self.min_recovery_buffer_sec = min_recovery_buffer_sec
    self.initial_lag = CP.steerActuatorDelay + 0.2
    self.block_size = block_size
    self.block_count = block_count
    self.min_valid_block_count = min_valid_block_count
    self.min_vego = min_vego
    self.min_yr = min_yr
    self.min_ncc = min_ncc
    self.min_confidence = min_confidence
    self.max_lat_accel = max_lat_accel
    self.max_lat_accel_diff = max_lat_accel_diff

    self.t = 0.0
    self.lat_active = False
    self.steering_pressed = False
    self.steering_saturated = False
    self.desired_curvature = 0.0
    self.v_ego = 0.0
    self.yaw_rate = 0.0
    self.yaw_rate_std = 0.0
    self.pose_valid = False
    self._last_pause_log_t = 0.0
    self._paused_logged = False

    self.last_lat_inactive_t = 0.0
    self.last_steering_pressed_t = 0.0
    self.last_steering_saturated_t = 0.0
    self.last_pose_invalid_t = 0.0
    self.last_estimate_t = 0.0

    self.calibrator = PoseCalibrator()
    self.fingerprint = CP.carFingerprint
    self.store = LearnedParamsStore("LiveDelay", legacy_decoder=legacy_delay_entry)

    self.reset(self.initial_lag, 0)

  def reset(self, initial_lag: float, valid_blocks: int, idx: int = 0):
    window_len = int(self.window_sec / self.dt)
    self.points = Points(window_len)
    self.block_avg = BlockAverage(self.block_count, self.block_size, valid_blocks, initial_lag, idx)

  def cache_entry(self) -> dict:
    """Snapshot of everything that represents lag-learning progress."""
    current_mean_lag = self.block_avg.get()[2]   # includes the partially filled block
    # Must be finite: the store serialises to strict JSON (NaN is not valid JSON) and the settings
    # page parses the same document.
    lag = float(current_mean_lag) if np.isfinite(current_mean_lag) else float(self.initial_lag)
    return {
      "lag": lag,
      "blocks": int(self.block_avg.valid_blocks),
      "idx": int(self.block_avg.idx),
    }

  def save_cache(self) -> bool:
    """Persists progress. keep_more_blocks makes the write monotonic in (blocks, idx), so a drive
    with no qualifying data cannot roll the learner back to zero."""
    return self.store.save(self.fingerprint, self.cache_entry(), keep=keep_more_blocks)

  def get_msg(self, valid: bool, debug: bool = False) -> capnp._DynamicStructBuilder:
    msg = messaging.new_message('lateralDelay')

    msg.valid = valid

    lateralDelay = msg.lateralDelay

    valid_mean_lag, valid_std, current_mean_lag, current_std = self.block_avg.get()
    if self.block_avg.valid_blocks >= self.min_valid_block_count and not np.isnan(valid_mean_lag) and not np.isnan(valid_std):
      if valid_std > MAX_LAG_STD:
        lateralDelay.status = log.LateralDelay.Status.invalid
      else:
        lateralDelay.status = log.LateralDelay.Status.estimated
    else:
      lateralDelay.status = log.LateralDelay.Status.unestimated

    if lateralDelay.status == log.LateralDelay.Status.estimated:
      lateralDelay.lateralDelay = min(MAX_LAG, max(MIN_LAG, valid_mean_lag))
    else:
      lateralDelay.lateralDelay = self.initial_lag

    if not np.isnan(current_mean_lag) and not np.isnan(current_std):
      lateralDelay.lateralDelayEstimate = current_mean_lag
      lateralDelay.lateralDelayEstimateStd = current_std
    else:
      lateralDelay.lateralDelayEstimate = self.initial_lag
      lateralDelay.lateralDelayEstimateStd = 0.0

    lateralDelay.validBlocks = self.block_avg.valid_blocks
    lateralDelay.calPerc = min(100 * (self.block_avg.valid_blocks * self.block_size + self.block_avg.idx) //
                            (self.min_valid_block_count * self.block_size), 100)
    if debug:
      lateralDelay.points = self.block_avg.values.flatten().tolist()
    lateralDelay.version = VERSION

    return msg

  def handle_log(self, t: float, which: str, msg: capnp._DynamicStructReader):
    if which == "carControl":
      self.lat_active = msg.latActive
    elif which == "carState":
      self.steering_pressed = msg.steeringPressed
      self.v_ego = msg.vEgo
    elif which == "controlsState":
      self.steering_saturated = getattr(msg.lateralControlState, msg.lateralControlState.which()).saturated
      self.desired_curvature = msg.desiredCurvature
    elif which == "extrinsicsCalibration":
      self.calibrator.feed_extrinsics_calibration(msg)
    elif which == "deviceMotion":
      # Decoupling, first thing: validity is checked BEFORE any pose math. With the phone IMU down,
      # orientationNED / angularVelocityDevice carry nan_to_num(NaN), and building a calibrated pose
      # from them yields a NaN yaw rate that then flows into Points.actual. So a paused frame is
      # dropped here, and self.yaw_rate keeps its last good value instead of being poisoned.
      # canImuOnly rejects a pose running off the car's CAN IMU: locationd can drive the filter from
      # it so control keeps working without a device IMU, but the yaw rate is far too coarse to
      # measure a steering lag with - on a steady cruise it sits on a single LSB, which would put a
      # spike at zero lag in the cross-correlation.
      if not (msg.angularVelocityDevice.valid and msg.posenetOK and msg.inputsOK and not msg.canImuOnly):
        self.pose_valid = False
        self._note_paused()
        return

      device_pose = Pose.from_device_motion(msg)
      calibrated_pose = self.calibrator.build_calibrated_pose(device_pose)
      yaw_rate = calibrated_pose.angular_velocity.yaw
      if not np.isfinite(yaw_rate) or not np.isfinite(calibrated_pose.angular_velocity.yaw_std):
        self.pose_valid = False
        self._note_paused()
        return

      self.yaw_rate = yaw_rate
      self.yaw_rate_std = calibrated_pose.angular_velocity.yaw_std
      self.pose_valid = True
      self._paused_logged = False
    self.t = t

  def _note_paused(self):
    """Rate-limited log so a frozen progress bar is explainable from the device logs."""
    now = time.monotonic()
    if now - self._last_pause_log_t < PAUSE_LOG_PERIOD:
      return
    self._last_pause_log_t = now
    if not self._paused_logged:
      self._paused_logged = True
      msg = f"lagd: phone IMU not reporting - learning PAUSED (progress preserved: {self.block_avg.valid_blocks} blocks, idx {self.block_avg.idx})"
      cloudlog.warning(msg)
    else:
      cloudlog.info(f"lagd: still paused, {self.block_avg.valid_blocks} blocks preserved")

  def points_enough(self):
    return self.points.num_points >= int(self.okay_window_sec / self.dt)

  def points_valid(self):
    return self.points.num_okay >= int(self.okay_window_sec / self.dt)

  def update_points(self):
    la_desired = self.desired_curvature * self.v_ego * self.v_ego
    la_actual_pose = self.yaw_rate * self.v_ego

    fast = self.v_ego > self.min_vego
    turning = np.abs(self.yaw_rate) >= self.min_yr
    sensors_valid = self.pose_valid and np.abs(self.yaw_rate) < MAX_YAW_RATE_SANITY_CHECK and self.yaw_rate_std < MAX_YAW_RATE_SANITY_CHECK
    la_valid = np.abs(la_actual_pose) <= self.max_lat_accel and np.abs(la_desired - la_actual_pose) <= self.max_lat_accel_diff
    calib_valid = self.calibrator.calib_valid

    if not self.lat_active:
      self.last_lat_inactive_t = self.t
    if self.steering_pressed:
      self.last_steering_pressed_t = self.t
    if self.steering_saturated:
      self.last_steering_saturated_t = self.t
    if not sensors_valid or not la_valid:
      self.last_pose_invalid_t = self.t

    has_recovered = all( # wait for recovery after !lat_active, steering_pressed, steering_saturated, !sensors/la_valid
      self.t - last_t >= self.min_recovery_buffer_sec
      for last_t in [self.last_lat_inactive_t, self.last_steering_pressed_t, self.last_steering_saturated_t, self.last_pose_invalid_t]
    )
    okay = self.lat_active and not self.steering_pressed and not self.steering_saturated and \
           fast and turning and has_recovered and calib_valid and sensors_valid and la_valid

    self.points.update(self.t, la_desired, la_actual_pose, okay)

  def update_estimate(self):
    if not self.points_enough():
      return

    times, desired, actual, okay = self.points.get()
    # check if there are any new valid data points since the last update
    # NOTE: stock additionally required (actual.max() - actual.min()) >= MIN_LAT_ACCEL_RANGE, i.e.
    # >= 0.5 m/s^2 of lateral acceleration *excursion inside the window*. On a straight highway
    # cruise that is never true, so a perfectly good delay estimate was thrown away. The
    # correlation + confidence checks below already reject windows without excitation, and
    # MIN_NCC/MIN_CONFIDENCE are the real signal-quality gates.
    is_valid = self.points_valid()
    if self.last_estimate_t != 0 and times[0] <= self.last_estimate_t:
      new_values_start_idx = next(-i for i, t in enumerate(reversed(times)) if t <= self.last_estimate_t)
      is_valid = is_valid and not (new_values_start_idx == 0 or not np.any(okay[new_values_start_idx:]))

    desired = masked_symmetric_moving_average(desired, okay, SMOOTH_K, SMOOTH_SIGMA)
    actual = masked_symmetric_moving_average(actual, okay, SMOOTH_K, SMOOTH_SIGMA)

    delay, corr, confidence = self.actuator_delay(desired, actual, okay, self.dt, MIN_LAG, MAX_LAG)
    if corr < self.min_ncc or confidence < self.min_confidence or not is_valid:
      return

    self.block_avg.update(delay)
    self.last_estimate_t = self.t

  @staticmethod
  def actuator_delay(expected_sig: np.ndarray, actual_sig: np.ndarray, mask: np.ndarray,
                     dt: float, min_lag: float, max_lag: float) -> tuple[float, float, float]:
    assert len(expected_sig) == len(actual_sig)
    min_lag_samples, max_lag_samples, one_sec_samples = int(round(min_lag / dt)), int(round(max_lag / dt)), int(round(1.0 / dt))
    padded_size = fft_next_good_size(len(expected_sig) + max(max_lag_samples, one_sec_samples))

    ncc = masked_normalized_cross_correlation(expected_sig, actual_sig, mask, padded_size)

    # only consider lags from ranges:
    roi = np.s_[len(expected_sig) - 1 + min_lag_samples: len(expected_sig) - 1 + max_lag_samples] # min_lag - max_lag range
    threshold_roi = np.s_[len(expected_sig) - 1: len(expected_sig) - 1 + one_sec_samples] # 0 - 1 second range
    confidence_roi = np.s_[threshold_roi.start - CORR_BORDER_OFFSET: threshold_roi.stop + CORR_BORDER_OFFSET] # threshold range +/- border
    roi_ncc, confidence_roi_ncc, threshold_roi_ncc = ncc[roi], ncc[confidence_roi], ncc[threshold_roi]

    max_corr_index = np.argmax(roi_ncc)
    corr = roi_ncc[max_corr_index]
    lag = parabolic_peak_interp(roi_ncc, max_corr_index) * dt + min_lag

    # to estimate lag confidence, gather all high-correlation candidates and see how spread they are
    # if e.g. 0.8 and 0.4 are both viable, this is an ambiguous case
    ncc_thresh = (threshold_roi_ncc.max() - threshold_roi_ncc.min()) * LAG_CANDIDATE_CORR_THRESHOLD + threshold_roi_ncc.min()
    good_lag_candidate_mask = confidence_roi_ncc >= ncc_thresh
    good_lag_candidate_edges = np.diff(good_lag_candidate_mask.astype(int), prepend=0, append=0)
    starts, ends = np.where(good_lag_candidate_edges == 1)[0], np.where(good_lag_candidate_edges == -1)[0] - 1
    run_idx = np.searchsorted(starts, max_corr_index + CORR_BORDER_OFFSET, side='right') - 1
    width = ends[run_idx] - starts[run_idx] + 1
    confidence = np.clip(1 - width * dt, 0, 1)

    return lag, corr, confidence


def retrieve_initial_lag(store: LearnedParamsStore, CP: car.CarParams):
  """Restores (lag, valid_blocks, idx) for this car.

  Deliberately does *not* consult CarParamsPrevRoute and does not delete the cache on failure:
  the old version did both, and together they meant one opendbc update or one cleared param
  silently reset the learner to zero blocks.
  """
  entry = store.load(CP.carFingerprint, VERSION)
  if entry is None:
    return None

  try:
    blocks = int(entry.get("blocks", 0))
    idx = int(entry.get("idx", 0))
    assert blocks <= BLOCK_NUM, f"invalid block count {blocks}"
    assert 0 <= idx < BLOCK_SIZE, f"invalid block cursor {idx}"
    return float(entry["lag"]), blocks, idx
  except Exception as e:
    cloudlog.error(f"Failed to retrieve initial lag: {e}")
    return None


def main():
  config_realtime_process([0, 1, 2, 3], 5)

  DEBUG = bool(int(os.getenv("DEBUG", "0")))

  pm = messaging.PubMaster(['lateralDelay'])
  sm = messaging.SubMaster(['deviceMotion', 'extrinsicsCalibration', 'carState', 'controlsState', 'carControl'], poll='deviceMotion')

  params = Params()
  CP = messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams)

  lag_learner = LateralLagEstimator(CP, 1. / SERVICE_LIST['deviceMotion'].frequency)
  if (initial_lag_params := retrieve_initial_lag(lag_learner.store, CP)) is not None:
    lag, valid_blocks, idx = initial_lag_params
    lag_learner.reset(lag, valid_blocks, idx)
    cloudlog.info(f"restored lag learning: blocks={valid_blocks} idx={idx}")

  lagd_toggle = LagdToggle(CP)

  while True:
    sm.update()
    if sm.all_checks():
      for which in sorted(sm.updated.keys(), key=lambda x: sm.logMonoTime[x]):
        if sm.updated[which]:
          t = sm.logMonoTime[which] * 1e-9
          lag_learner.handle_log(t, which, sm[which])
      lag_learner.update_points()

    # 4Hz driven by deviceMotion
    if sm.frame % 5 == 0:
      lag_learner.update_estimate()
      lag_msg = lag_learner.get_msg(sm.all_checks(), DEBUG)
      pm.send('lateralDelay', lag_msg.to_bytes())

      # Persist progress every ~20s. save_cache() is monotonic in (blocks, idx) so a drive that
      # qualifies nothing leaves the stored progress alone instead of resetting it to zero.
      if sm.frame % 80 == 0:
        lag_learner.save_cache()

      if sm.frame % 60 == 0:  # read from and write to params every 3 seconds
        lagd_toggle.update(lag_msg)


if __name__ == "__main__":
  main()
