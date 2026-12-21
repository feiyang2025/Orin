"""The CAN-IMU fallback in locationd: when it engages, when it refuses, and what it publishes.

The CAN IMU (Toyota KINEMATICS, 0x24) is a partial stand-in for a missing device IMU. Two properties
matter and are easy to break:

  * it must never run alongside a live device IMU - the ESP signal has a multi-degree-per-second DC
    offset, and mixing it with the real gyro would corrupt the filter's gyro-bias estimate;
  * deviceMotion.canImuOnly must be an honest label, because the whole safety story rests on the
    learners and selfdrived refusing to act on a CAN-only pose.

Measured accuracy behind the constants used here is in
analysis_oscillation/validate_can_imu_pose.py and sweep_can_imu_noise.py.
"""
import numpy as np
import pytest

from opendbc.car.structs import car

from openpilot.selfdrive.locationd.locationd import (
  CAN_IMU_ACCEL_LIMIT, CAN_IMU_YAW_LIMIT, LocationEstimator,
)


def _car_state(v_ego=25.0, yaw_rate=0.05, accel_x=0.2, imu_valid=True, can_valid=True):
  return car.CarState(vEgo=v_ego, canValid=can_valid, yawRate=yaw_rate,
                      imuAccel=accel_x, imuValid=imu_valid)


def _estimator(device_imu_alive, t0=100.0):
  est = LocationEstimator(False)
  est.set_device_imu_alive(device_imu_alive)
  est.reset(t0)
  return est


def _pose(est, sensors_valid, t=101.0):
  return est.get_msg(sensors_valid=sensors_valid, inputs_valid=True, filter_initialized=True).deviceMotion


class TestCanImuGating:
  def test_not_used_while_the_device_imu_is_alive(self):
    est = _estimator(device_imu_alive=True)
    for i in range(50):
      est.handle_log(100.0 + i * 0.01, "carState", _car_state())

    assert est.can_imu_seen is False, "the CAN IMU must stay off while the device IMU is alive"
    assert est.can_imu_rejected == 0
    assert _pose(est, sensors_valid=True).canImuOnly is False

  def test_used_once_the_device_imu_is_gone(self):
    est = _estimator(device_imu_alive=False)
    for i in range(50):
      est.handle_log(100.0 + i * 0.01, "carState", _car_state())

    assert est.can_imu_seen is True
    assert est.can_imu_rejected == 0
    assert _pose(est, sensors_valid=False).canImuOnly is True

  def test_canImuOnly_needs_a_valid_pose(self):
    """An uninitialized filter must not claim to be a CAN-only pose - it has no data either way."""
    est = _estimator(device_imu_alive=False)
    assert _pose(est, sensors_valid=False, ).canImuOnly is False

  def test_taking_the_imu_back_over_stops_the_can_path(self):
    """A CH347 that reconnects mid-drive must win again, or the two would fight over the gyro bias."""
    est = _estimator(device_imu_alive=False)
    for i in range(20):
      est.handle_log(100.0 + i * 0.01, "carState", _car_state())
    assert est.can_imu_seen is True

    est.set_device_imu_alive(True)
    accepted_before = est.can_imu_rejected
    for i in range(20, 40):
      est.handle_log(100.0 + i * 0.01, "carState", _car_state())
    assert est.can_imu_rejected == accepted_before, "no CAN reading may be inspected while the IMU is alive"
    assert _pose(est, sensors_valid=True).canImuOnly is False


class TestCanImuRefusals:
  @pytest.mark.parametrize("kwargs, why", [
    (dict(imu_valid=False), "the car does not fill the signal in"),
    (dict(can_valid=False), "CAN errors elsewhere on the bus"),
    (dict(yaw_rate=CAN_IMU_YAW_LIMIT * 2), "an absurd yaw rate"),
    (dict(yaw_rate=float('nan')), "a NaN"),
  ])
  def test_doubtful_yaw_is_never_observed(self, kwargs, why):
    est = _estimator(device_imu_alive=False)
    for i in range(50):
      est.handle_log(100.0 + i * 0.01, "carState", _car_state(**kwargs))

    assert est.can_imu_seen is False, f"must not observe: {why}"
    assert _pose(est, sensors_valid=False).canImuOnly is False

  def test_a_bad_accel_does_not_throw_away_a_good_yaw_rate(self):
    """The two channels are independent: ACCEL_X being garbage must not cost us the yaw rate.

    The yaw rate is the channel that is actually accurate (rmse 0.0015-0.0040 rad/s against the device
    IMU), so discarding it because the accelerometer looked wrong would be the wrong trade.
    """
    from openpilot.selfdrive.locationd.models.constants import ObservationKind

    est = _estimator(device_imu_alive=False)
    for i in range(50):
      est.handle_log(100.0 + i * 0.01, "carState", _car_state(accel_x=CAN_IMU_ACCEL_LIMIT * 2))

    assert est.can_imu_seen is True, "a usable yaw rate must still be taken"
    assert np.allclose(est.observations[ObservationKind.PHONE_ACCEL], 0.0), \
        "the acceleration observation must be left untouched"
    assert _pose(est, sensors_valid=False).canImuOnly is True

  def test_car_speed_is_still_tracked_when_the_imu_is_refused(self):
    """The CAN path must not become a new way for carState handling to be skipped."""
    est = _estimator(device_imu_alive=False)
    est.handle_log(100.0, "carState", _car_state(v_ego=-18.0, imu_valid=False))
    assert est.car_speed == 18.0


class TestCanImuObservationShape:
  def test_gravity_is_carried_in_the_vertical_channel(self):
    """KINEMATICS is gravity-compensated, so a level road reads ~0 on ACCEL_X, not -9.81.

    The filter's observation model expects total specific force. Omitting the gravity term made the
    pitch estimate wrong by 20 degrees before this was caught.
    """
    from openpilot.selfdrive.locationd.models.pose_kf import EARTH_G

    est = _estimator(device_imu_alive=False)
    for i in range(50):
      est.handle_log(100.0 + i * 0.01, "carState", _car_state(accel_x=0.0))

    observed = est.observations[10]  # ObservationKind.PHONE_ACCEL
    assert abs(observed[2] + EARTH_G) < 0.5, f"vertical channel must carry -g, got {observed[2]}"

  def test_lateral_channel_follows_the_yaw_rate(self):
    """The lateral axis is reconstructed from v * omega, not zeroed.

    A zero there would let the filter read cornering as road roll; the generated observation model
    predicts the centripetal term, so the measurement has to contain it too.
    """
    from openpilot.selfdrive.locationd.models.constants import ObservationKind

    yaw_rate, v_ego = 0.2, 25.0
    est = _estimator(device_imu_alive=False)
    for i in range(50):
      est.handle_log(100.0 + i * 0.01, "carState", _car_state(yaw_rate=yaw_rate, v_ego=v_ego))

    # device_from_calib is identity before a calibration is published
    observed = est.observations[ObservationKind.PHONE_ACCEL]
    assert abs(observed[1] - yaw_rate * v_ego) < 0.5, f"lateral channel = {observed[1]}"
