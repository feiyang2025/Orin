#!/usr/bin/env python3
import os
import time
import numpy as np
from collections import deque, defaultdict

import openpilot.cereal.messaging as messaging
from opendbc.car.structs import car
from openpilot.common.constants import ACCELERATION_DUE_TO_GRAVITY
from openpilot.common.params import Params
from openpilot.common.realtime import config_realtime_process, DT_MDL
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.locationd.helpers import PointBuckets, ParameterEstimator, PoseCalibrator, Pose
from openpilot.selfdrive.locationd.learned_params_store import (
  LearnedParamsStore, keep_more_points, legacy_torque_entry,
)
from openpilot.selfdrive.locationd.seed_band import SeedBand
from openpilot.sunnypilot.livedelay.helpers import get_lat_delay
from openpilot.sunnypilot.selfdrive.locationd.torqued_ext import TorqueEstimatorExt

HISTORY = 5  # secs
POINTS_PER_BUCKET = 1500
MIN_POINTS_TOTAL = 4000
MIN_POINTS_TOTAL_QLOG = 600
FIT_POINTS_TOTAL = 2000
FIT_POINTS_TOTAL_QLOG = 600
MIN_VEL = 15  # m/s
FRICTION_FACTOR = 1.5  # ~85% of data coverage
FACTOR_SANITY = 0.3
FACTOR_SANITY_QLOG = 0.5
FRICTION_SANITY = 0.5
FRICTION_SANITY_QLOG = 0.8
STEER_MIN_THRESHOLD = 0.02
MIN_FILTER_DECAY = 50
MAX_FILTER_DECAY = 250
LAT_ACC_THRESHOLD = 1
STEER_BUCKET_BOUNDS = [(-0.5, -0.3), (-0.3, -0.2), (-0.2, -0.1), (-0.1, 0), (0, 0.1), (0.1, 0.2), (0.2, 0.3), (0.3, 0.5)]
MIN_BUCKET_POINTS = np.array([100, 300, 500, 500, 500, 500, 300, 100])
MIN_ENGAGE_BUFFER = 2  # secs

# Hard bounds for the learned quantities. These are a backstop against a *bad fit*, not a tuning
# range, so they are set at values no car can produce rather than at values a car might: the
# shipped torque_data/*.toml spans latAccelFactor 0.77 (HONDA_CRV) to 3.85 (GENESIS_G70) and
# friction 0.005 to 0.41, which leaves roughly an order of magnitude of margin on both sides.
LAF_ABS_LO = 0.1
LAF_ABS_HI = 15.0
FRICTION_ABS_LO = 0.0
FRICTION_ABS_HI = 3.0

# latAccelOffset is the one learned value with no seed at all (its filter starts at 0.0), so it
# gets a plain symmetric clamp rather than a band. It is a feedforward bias in m/s^2: real values
# are a few hundredths, so 0.3 only bites on a broken fit, but that is exactly the case where an
# unclamped bias would quietly push the car around.
OFFSET_ABS_LIMIT = 0.3


def fit_is_plausible(latAccelFactor: float, frictionCoeff: float) -> bool:
    """Joint verdict on whether one fit result means anything, covering every value it produced.

    `filtered_points.is_valid()` is not this check. That one only counts points per bucket, and it
    was measured passing on fits that are pure noise: on route 0000010e (LEXUS_ES_TSS2, 12 segments,
    calPerc 100, 2391 fits all reported valid) latAccelFactorRaw had p50 = -23.3 over a range of
    -2670 .. +12317. A negative latAccelFactor says "more steering torque turns the car less", which
    no car does.

    Why the cloud collapses is described in _lateral_acc_source: the fit only uses samples with
    |lateral_acc| <= LAT_ACC_THRESHOLD, i.e. near straight driving, and that slice of the
    (steer, lat_acc) plane has almost no extent. Total least squares on a cloud with no extent
    returns an arbitrary orientation, and it does so *consistently*, because what is actually in the
    cloud is the friction parallelogram rather than a slope.

    The verdict is joint because friction is the residual spread of the same fitted line: if the
    slope is meaningless, the spread around it is meaningless too, however tidy its value looks - that
    route's friction sat at a very convincing 0.343 +- 0.005 the whole time.

    Only positivity is required, deliberately. Anything tighter would be inventing a tuning range,
    which is the thing torque_data edits are not allowed to do without rlogs.
    """
    # bool(), because estimate_params returns numpy scalars and capnp will not take numpy.bool_.
    # NaN fails both comparisons on its own, which is the answer we want.
    return bool(latAccelFactor > 0.0 and frictionCoeff >= 0.0)


# The torque learner PAUSES when the phone IMU is not reporting. It deliberately does not fall back
# to carState.yawRate, because that fallback was measured and rejected (see _lateral_acc_source).
# Pausing costs nothing: save_cache() is monotonic in point count, so a paused learner leaves the
# stored progress untouched instead of overwriting it.

PAUSE_LOG_PERIOD = 60.0  # s between "still paused" reminders

VERSION = 1  # bump this to invalidate old parameter caches
ALLOWED_CARS = ['toyota', 'hyundai', 'rivian', 'honda', 'volkswagen']


def slope2rot(slope):
  sin = np.sqrt(slope ** 2 / (slope ** 2 + 1))
  cos = np.sqrt(1 / (slope ** 2 + 1))
  return np.array([[cos, -sin], [sin, cos]])


class TorqueBuckets(PointBuckets):
  def add_point(self, x, y):
    for bound_min, bound_max in self.x_bounds:
      if (x >= bound_min) and (x < bound_max):
        self.buckets[(bound_min, bound_max)].append([x, 1.0, y])
        break


class TorqueEstimator(ParameterEstimator, TorqueEstimatorExt):
  def __init__(self, CP, decimated=False, track_all_points=False):
    ParameterEstimator.__init__(self)
    TorqueEstimatorExt.__init__(self, CP)
    self.CP = CP
    self.hist_len = int(HISTORY / DT_MDL)
    self.lag = 0.0
    self.track_all_points = track_all_points  # for offline analysis, without max lateral accel or max steer torque filters
    if decimated:
      self.min_bucket_points: list[float] = (MIN_BUCKET_POINTS / 10).tolist()
      self.min_points_total = MIN_POINTS_TOTAL_QLOG
      self.fit_points = FIT_POINTS_TOTAL_QLOG
      self.factor_sanity = FACTOR_SANITY_QLOG
      self.friction_sanity = FRICTION_SANITY_QLOG

    else:
      self.min_bucket_points = MIN_BUCKET_POINTS.tolist()
      self.min_points_total = MIN_POINTS_TOTAL
      self.fit_points = FIT_POINTS_TOTAL
      self.factor_sanity = FACTOR_SANITY
      self.friction_sanity = FRICTION_SANITY

    self.offline_friction = 0.0
    self.offline_latAccelFactor = 0.0
    self.resets = 0.0
    self._last_pause_log_t = 0.0
    self._paused_logged = False
    # How many fits passed is_valid() but were rejected as degenerate. Surfaced in the log because a
    # learner that never updates looks identical to one that has nothing left to learn.
    self._degenerate_fits = 0.0
    self._last_degenerate_log_t = 0.0
    self.use_params = CP.brand in ALLOWED_CARS and CP.lateralTuning.which() == 'torque'

    if CP.lateralTuning.which() == 'torque':
      self.offline_friction = CP.lateralTuning.torque.friction
      self.offline_latAccelFactor = CP.lateralTuning.torque.latAccelFactor

    self.calibrator = PoseCalibrator()

    TorqueEstimatorExt.initialize_custom_params(self, decimated)

    self.reset()

    initial_params = {
      'latAccelFactor': self.offline_latAccelFactor,
      'latAccelOffset': 0.0,
      'frictionCoefficient': self.offline_friction,
      'points': []
    }
    self.decay = MIN_FILTER_DECAY
    # Seed-relative clips that can widen when the shipped value turns out to be wrong. At startup
    # these reproduce the old fixed `min/max_*` bounds exactly; see seed_band.py for why that is
    # not enough on its own.
    self.laf_band = SeedBand(self.offline_latAccelFactor, self.factor_sanity,
                             LAF_ABS_LO, LAF_ABS_HI, "latAccelFactor")
    self.friction_band = SeedBand(self.offline_friction, self.friction_sanity,
                                  FRICTION_ABS_LO, FRICTION_ABS_HI, "friction")

    # try to restore cached params
    params = Params()
    self.params = params
    self.store = LearnedParamsStore("LiveTorqueParameters", legacy_decoder=legacy_torque_entry)
    self.fingerprint = CP.carFingerprint
    cached = self.store.load(self.fingerprint, VERSION)
    if cached is not None:
      if cached.get("valid"):
        initial_params = {
          'latAccelFactor': cached['latAccelFactorFiltered'],
          'latAccelOffset': cached['latAccelOffsetFiltered'],
          'frictionCoefficient': cached['frictionCoefficientFiltered']
        }
      cached_points = [[float(p[0]), float(p[1])] for p in cached.get("points") or []]
      initial_params['points'] = cached_points
      self.decay = float(cached.get("decay", MIN_FILTER_DECAY))
      self._degenerate_fits = float(cached.get("degenerateFits", 0.0))
      self.filtered_points.load_points(cached_points)
      # Reinstate how far each band had already escaped, so a car that outgrew its shipped value
      # does not have to rediscover that on the next drive.
      seed_bands = cached.get("seedBands") or {}
      self.laf_band.restore(seed_bands.get("latAccelFactor"))
      self.friction_band.restore(seed_bands.get("friction"))
      msg = f"torqued: restored cache: {len(cached_points)} points, latAccelFactor band [{self.laf_band.lo:.4f}, {self.laf_band.hi:.4f}]"
      cloudlog.info(msg)

    self.filtered_params = {}
    for param in initial_params:
      self.filtered_params[param] = FirstOrderFilter(initial_params[param], self.decay, DT_MDL)

  def cache_entry(self) -> dict:
    """Serialisable snapshot of everything that represents learning progress."""
    return {
      "valid": bool(self.filtered_points.is_valid()),
      "useParams": bool(self.use_params),
      "latAccelFactorFiltered": float(self.filtered_params['latAccelFactor'].x),
      "latAccelOffsetFiltered": float(self.filtered_params['latAccelOffset'].x),
      "frictionCoefficientFiltered": float(self.filtered_params['frictionCoefficient'].x),
      "points": self.filtered_points.get_points()[:, [0, 2]].tolist(),
      "decay": float(self.decay),
      "resets": float(self.resets),
      "degenerateFits": float(self._degenerate_fits),
      "seedBands": {
        "latAccelFactor": self.laf_band.state(),
        "friction": self.friction_band.state(),
      },
    }

  def save_cache(self, force: bool = False) -> bool:
    """Persists progress. Never writes a smaller point set than what is already stored, so a
    blocked or reset-by-sensor learner cannot undo earlier work."""
    return self.store.save(self.fingerprint, self.cache_entry(), keep=keep_more_points, force=force)

  def reset(self):
    self.resets += 1.0
    self.decay = MIN_FILTER_DECAY
    self.raw_points = defaultdict(lambda: deque(maxlen=self.hist_len))
    self.filtered_points = TorqueBuckets(x_bounds=STEER_BUCKET_BOUNDS,
                                         min_points=self.min_bucket_points,
                                         min_points_total=self.min_points_total,
                                         points_per_bucket=POINTS_PER_BUCKET,
                                         rowsize=3)
    self.all_torque_points = []

  def estimate_params(self):
    points = self.filtered_points.get_points(self.fit_points)
    # total least square solution as both x and y are noisy observations
    # this is empirically the slope of the hysteresis parallelogram as opposed to the line through the diagonals
    try:
      _, _, v = np.linalg.svd(points, full_matrices=False)
      slope, offset = -v.T[0:2, 2] / v.T[2, 2]
      _, spread = np.matmul(points[:, [0, 2]], slope2rot(slope)).T
      friction_coeff = np.std(spread) * FRICTION_FACTOR
    except np.linalg.LinAlgError as e:
      cloudlog.exception(f"Error computing lateral torque parameters: {e}")
      slope = offset = friction_coeff = np.nan
    return slope, offset, friction_coeff

  def update_params(self, params):
    self.decay = min(self.decay + DT_MDL, MAX_FILTER_DECAY)
    for param, value in params.items():
      self.filtered_params[param].update(value)
      self.filtered_params[param].update_alpha(self.decay)

  def _lateral_acc_source(self, msg):
    """Returns (yaw_rate, road_roll) when lateral acceleration is observable, else None.

    A None here means *pause*, never *substitute something else*. That distinction matters and was
    measured on route 000000b7 (65 min, IMU absent throughout):

      * Substituting carState.yawRate with road_roll := 0 fills the buckets (5043 points, calPerc
        56%) but the total-least-squares fit is degenerate - latAccelFactorRaw comes out as -0.0000.
        Reason: lateral_acc = v*omega with no gravity term, and on a cruise both omega and the
        steering torque are small and near-constant, so the (steer, lat_acc) cloud collapses towards
        a single point and the slope is unidentifiable. Worse, if such a fit ever did pass
        is_valid(), the sanity clip would fold ~0 into the legal band and corrupt the learned values.
      * So progress that only exists because of degraded input is worse than no progress: it shows a
        moving bar while the parameters behind it are meaningless.

    Returning None therefore pauses collection. Progress is safe regardless: save_cache() refuses to
    shrink the stored point set, so a pause cannot cost anything that was already learned.

    A CAN-only pose is rejected for the same reason and one step earlier: locationd can run the pose
    filter off the car's own CAN IMU (Toyota KINEMATICS) when the device IMU is gone, which is enough
    to keep controlling. It is not enough to fit against - see the canImuOnly field in log.capnp.
    """
    if (msg.angularVelocityDevice.valid and msg.orientationNED.valid and msg.inputsOK and
        msg.sensorsOK and msg.posenetOK and not msg.canImuOnly):
      device_pose = Pose.from_device_motion(msg)
      calibrated_pose = self.calibrator.build_calibrated_pose(device_pose)
      return calibrated_pose.angular_velocity.yaw, device_pose.orientation.roll

    self._note_paused()
    return None

  def _note_paused(self):
    """Rate-limited log so a frozen progress bar is explainable from the device logs."""
    now = time.monotonic()
    if now - self._last_pause_log_t < PAUSE_LOG_PERIOD:
      return
    self._last_pause_log_t = now
    if not self._paused_logged:
      self._paused_logged = True
      msg = f"torqued: phone IMU not reporting - learning PAUSED (progress preserved: {len(self.filtered_points)} points)"
      cloudlog.warning(msg)
    else:
      cloudlog.info(f"torqued: still paused, {len(self.filtered_points)} points preserved")

  def _note_degenerate(self, latAccelFactor: float, frictionCoeff: float) -> None:
    """Rate-limited log for fits that pass is_valid() and are then rejected as meaningless.

    Without this, a learner that refuses its own data is indistinguishable from one that has simply
    finished learning: same progress bar, same frozen parameters, nothing in the log.
    """
    now = time.monotonic()
    if now - self._last_degenerate_log_t < PAUSE_LOG_PERIOD:
      return
    self._last_degenerate_log_t = now
    cloudlog.warning(f"torqued: fit rejected as degenerate ({self._degenerate_fits:.0f} so far): "
                     + f"latAccelFactor={latAccelFactor:.4f}, friction={frictionCoeff:.4f}. "
                     + "Keeping the shipped values; the (steer, lat_acc) cloud has no slope to fit.")

  def handle_log(self, t, which, msg):
    if which == "carControl":
      self.raw_points["carControl_t"].append(t + self.lag)
      self.raw_points["lat_active"].append(msg.latActive)
    elif which == "carOutput":
      self.raw_points["carOutput_t"].append(t + self.lag)
      self.raw_points["steer_torque"].append(-msg.actuatorsOutput.torque)
    elif which == "carState":
      self.raw_points["carState_t"].append(t + self.lag)
      # TODO: check if high aEgo affects resulting lateral accel
      self.raw_points["vego"].append(msg.vEgo)
      self.raw_points["steer_override"].append(msg.steeringPressed)
    elif which == "extrinsicsCalibration":
      self.calibrator.feed_extrinsics_calibration(msg)
    elif which == "lateralDelay":
      self.lag = get_lat_delay(self.params, msg.lateralDelay)
    # calculate lateral accel from past steering torque
    elif which == "deviceMotion":
      # Use the logMonoTime of this frame, not deviceMotion.timestamp: the latter is the pose
      # filter clock and freezes when the filter stops being fed (no IMU), which would make every
      # np.interp below silently clamp to the oldest history entry.
      source = self._lateral_acc_source(msg) if len(self.raw_points['steer_torque']) == self.hist_len else None
      if source is not None:
        self._paused_logged = False
        yaw_rate, roll = source

        # check lat active up to now (without lag compensation)
        lat_active = np.interp(np.arange(t - MIN_ENGAGE_BUFFER, t + self.lag, DT_MDL),
                               self.raw_points['carControl_t'], self.raw_points['lat_active']).astype(bool)
        steer_override = np.interp(np.arange(t - MIN_ENGAGE_BUFFER, t + self.lag, DT_MDL),
                                   self.raw_points['carState_t'], self.raw_points['steer_override']).astype(bool)
        vego = np.interp(t, self.raw_points['carState_t'], self.raw_points['vego'])
        steer = np.interp(t, self.raw_points['carOutput_t'], self.raw_points['steer_torque']).item()
        lateral_acc = (vego * yaw_rate) - (np.sin(roll) * ACCELERATION_DUE_TO_GRAVITY).item()
        # MIN_VEL gates the single global fit. Samples below it are discarded rather than fed to a
        # fit whose hysteresis loop is too narrow to identify a slope.
        if all(lat_active) and not any(steer_override) and (vego > MIN_VEL) and (abs(steer) > STEER_MIN_THRESHOLD):
          if abs(lateral_acc) <= LAT_ACC_THRESHOLD:
            self.filtered_points.add_point(steer, lateral_acc)

          if self.track_all_points:
            self.all_torque_points.append([steer, lateral_acc])

  def get_msg(self, valid=True, with_points=False):
    msg = messaging.new_message('lateralTorqueParameters')
    msg.valid = valid
    lateralTorqueParameters = msg.lateralTorqueParameters
    lateralTorqueParameters.version = VERSION
    lateralTorqueParameters.useParams = self.use_params

    # Calculate raw estimates when possible, only update filters when enough points are gathered
    if self.filtered_points.is_calculable():
      latAccelFactor, latAccelOffset, frictionCoeff = self.estimate_params()
      lateralTorqueParameters.latAccelFactorRaw = float(latAccelFactor)
      lateralTorqueParameters.latAccelOffsetRaw = float(latAccelOffset)
      lateralTorqueParameters.frictionCoefficientRaw = float(frictionCoeff)

      if self.filtered_points.is_valid():
        if any(val is None or np.isnan(val) for val in [latAccelFactor, latAccelOffset, frictionCoeff]):
          cloudlog.exception("Lateral torque parameters are invalid.")
          lateralTorqueParameters.valid = False
          self.reset()
          # The accumulator is poisoned, not merely starved. Persist the emptied state with
          # force=True so keep_more_points cannot leave the bad points in the cache forever.
          self.save_cache(force=True)
        else:
          plausible = fit_is_plausible(latAccelFactor, frictionCoeff)
          lateralTorqueParameters.valid = plausible
          if not plausible:
            self._degenerate_fits += 1.0
            self._note_degenerate(latAccelFactor, frictionCoeff)
          # The bands widen on their own if the fit keeps disagreeing with the shipped value. They only
          # get to disagree if the fit means something: an implausible pin is still clipped, because
          # the clip is what stands between the steering and a degenerate fit, but it cannot widen an
          # edge.
          latAccelFactor = self.laf_band.observe(latAccelFactor, plausible)
          frictionCoeff = self.friction_band.observe(frictionCoeff, plausible)
          latAccelOffset = float(np.clip(latAccelOffset, -OFFSET_ABS_LIMIT, OFFSET_ABS_LIMIT))
          if plausible:
            self.update_params({'latAccelFactor': latAccelFactor, 'latAccelOffset': latAccelOffset,
                                'frictionCoefficient': frictionCoeff})

    if with_points:
      lateralTorqueParameters.points = self.filtered_points.get_points()[:, [0, 2]].tolist()

    lateralTorqueParameters.latAccelFactorFiltered = float(self.filtered_params['latAccelFactor'].x)
    lateralTorqueParameters.latAccelOffsetFiltered = float(self.filtered_params['latAccelOffset'].x)
    lateralTorqueParameters.frictionCoefficientFiltered = float(self.filtered_params['frictionCoefficient'].x)
    lateralTorqueParameters.totalBucketPoints = len(self.filtered_points)
    lateralTorqueParameters.calPerc = self.filtered_points.get_valid_percent()
    lateralTorqueParameters.decay = self.decay
    lateralTorqueParameters.maxResets = self.resets
    return msg


def main():
  config_realtime_process([0, 1, 2, 3], 5)

  DEBUG = bool(int(os.getenv("DEBUG", "0")))

  pm = messaging.PubMaster(['lateralTorqueParameters'])
  sm = messaging.SubMaster(['carControl', 'carOutput', 'carState', 'extrinsicsCalibration', 'deviceMotion', 'lateralDelay'],
                           poll='deviceMotion')

  params = Params()
  estimator = TorqueEstimator(messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams))

  while True:
    sm.update()
    if sm.all_checks():
      for which in sm.updated.keys():
        if sm.updated[which]:
          t = sm.logMonoTime[which] * 1e-9
          estimator.handle_log(t, which, sm[which])

    TorqueEstimatorExt.update_use_params(estimator)

    # 4Hz driven by deviceMotion
    if sm.frame % 5 == 0:
      pm.send('lateralTorqueParameters', estimator.get_msg(valid=sm.all_checks(), with_points=DEBUG))

    # Persist progress every ~24s. save_cache() refuses to shrink the stored point set, so a drive
    # where nothing can be learned (dead IMU, too slow, engaged) leaves the cache untouched
    # instead of overwriting it with an empty one.
    if sm.frame % 100 == 0:
      estimator.save_cache()


if __name__ == "__main__":
  main()
