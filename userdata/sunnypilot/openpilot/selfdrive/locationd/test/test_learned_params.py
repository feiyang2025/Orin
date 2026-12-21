"""Tests for the reworked live-learner persistence and IMU gating.

Covers the properties that were violated in the field and caused LD/LT to sit at 0%:
  1. progress is stored per carFingerprint and never silently dropped,
  2. a save can never move progress backwards,
  3. the learners pause when the phone IMU is gone instead of accumulating meaningless data,
  4. a CAN-only pose is never learned from.
"""
import json
import unittest

from opendbc.car.structs import car
from openpilot.cereal import log, messaging
from openpilot.common.params import Params
from openpilot.common.test import OpenpilotTestCase

from openpilot.selfdrive.locationd.learned_params_store import (
  LearnedParamsStore, STORE_VERSION, keep_more_points, keep_more_blocks,
  legacy_delay_entry, legacy_torque_entry,
)
from openpilot.selfdrive.locationd.lagd import LateralLagEstimator, retrieve_initial_lag, BLOCK_SIZE
from openpilot.selfdrive.locationd.torqued import TorqueEstimator


def _cp(fingerprint="TORQUE_CAR"):
  return car.CarParams(carFingerprint=fingerprint,
                       lateralTuning={'torque': {'friction': 0.1, 'latAccelFactor': 2.0}})


def _device_motion(imu_ok: bool, yaw_rate: float = 0.0, yaw_std: float = 0.01, can_imu_only: bool = False):
  return log.DeviceMotion(
    angularVelocityDevice=log.DeviceMotion.XYZMeasurement(z=yaw_rate, zStd=yaw_std, valid=imu_ok),
    orientationNED=log.DeviceMotion.XYZMeasurement(x=0.0, valid=imu_ok),
    velocityDevice=log.DeviceMotion.XYZMeasurement(valid=imu_ok),
    accelerationDevice=log.DeviceMotion.XYZMeasurement(valid=imu_ok),
    inputsOK=True, posenetOK=True, sensorsOK=imu_ok, canImuOnly=can_imu_only,
  )


def _fill_hist(est, vego=25.0, torque=-0.25):
  """Feeds the estimator enough history for handle_log to reach the deviceMotion branch."""
  t = 0.0
  for i in range(est.hist_len):
    t = i * 0.01
    est.handle_log(t, "carControl", car.CarControl(latActive=True))
    est.handle_log(t, "carOutput", car.CarOutput(actuatorsOutput=car.CarControl.Actuators(torque=torque)))
    est.handle_log(t, "carState", car.CarState(vEgo=vego, steeringPressed=False, canValid=True, yawRate=0.0))
  return t


class TestLearnedParamsStore(OpenpilotTestCase):
  KEY = "LiveTorqueParameters"

  def setUp(self):
    super().setUp()
    LearnedParamsStore(self.KEY).clear()
    LearnedParamsStore("LiveDelay").clear()

  def tearDown(self):
    LearnedParamsStore(self.KEY).clear()
    LearnedParamsStore("LiveDelay").clear()
    super().tearDown()

  def test_per_vehicle_isolation(self):
    store = LearnedParamsStore(self.KEY)
    store.save("CAR_A", {"points": [1.0, 2.0], "decay": 50})
    store.save("CAR_B", {"points": [3.0], "decay": 90})

    assert len(LearnedParamsStore(self.KEY).load("CAR_A")["points"]) == 2
    assert len(LearnedParamsStore(self.KEY).load("CAR_B")["points"]) == 1
    assert LearnedParamsStore(self.KEY).load("CAR_C") is None

  def test_never_shrinks(self):
    store = LearnedParamsStore(self.KEY)
    store.save("CAR", {"points": [1.0] * 500})
    # a learner that collected nothing must not overwrite the good point set
    assert not store.save("CAR", {"points": []}, keep=keep_more_points)
    assert len(store.load("CAR")["points"]) == 500

  def test_force_overrides_guard(self):
    """A deliberately reset accumulator must still be persistable."""
    store = LearnedParamsStore(self.KEY)
    store.save("CAR", {"points": [1.0] * 500})
    assert store.save("CAR", {"points": []}, keep=keep_more_points, force=True)
    assert store.load("CAR")["points"] == []

  def test_version_mismatch_is_ignored_not_fatal(self):
    store = LearnedParamsStore(self.KEY)
    store.save("CAR", {"points": [1.0]}, version=1)
    fresh = LearnedParamsStore(self.KEY)
    assert fresh.load("CAR", version=1) is not None
    assert fresh.load("CAR", version=99) is None

  def test_corrupt_cache_does_not_raise(self):
    store = LearnedParamsStore(self.KEY)
    store.params.put(self.KEY, b"\xff\xfe not json not capnp", block=True)
    assert LearnedParamsStore(self.KEY).load("CAR") is None

  def test_legacy_capnp_import(self):
    """A flat log.Event cache from the previous format is still picked up."""
    store = LearnedParamsStore(self.KEY)
    msg = messaging.new_message('lateralTorqueParameters')
    msg.lateralTorqueParameters.version = 1
    msg.lateralTorqueParameters.valid = True
    msg.lateralTorqueParameters.useParams = True
    msg.lateralTorqueParameters.latAccelFactorFiltered = 1.75
    msg.lateralTorqueParameters.frictionCoefficientFiltered = 0.13
    msg.lateralTorqueParameters.points = [[0.12, 1.5], [-0.08, -1.1]]
    store.params.put(self.KEY, msg.to_bytes(), block=True)

    entry = LearnedParamsStore(self.KEY, legacy_decoder=legacy_torque_entry).load("ANY_FINGERPRINT", 1)
    assert entry is not None
    assert abs(entry["latAccelFactorFiltered"] - 1.75) < 1e-6
    assert len(entry["points"]) == 2
    assert entry["useParams"] is True

  def test_legacy_delay_import(self):
    store = LearnedParamsStore("LiveDelay")
    msg = messaging.new_message('lateralDelay')
    msg.lateralDelay.lateralDelayEstimate = 0.37
    msg.lateralDelay.validBlocks = 4
    msg.lateralDelay.version = 1
    store.params.put("LiveDelay", msg.to_bytes(), block=True)

    entry = LearnedParamsStore("LiveDelay", legacy_decoder=legacy_delay_entry).load("ANY", 1)
    assert entry is not None
    assert entry["blocks"] == 4
    assert entry["idx"] == 0
    assert abs(entry["lag"] - 0.37) < 1e-6

  def test_keep_predicates(self):
    assert keep_more_points(None, {"points": []})
    assert keep_more_points({"points": [1, 2]}, {"points": [1, 2, 3]})
    assert not keep_more_points({"points": [1, 2, 3]}, {"points": [1]})
    assert keep_more_blocks({"blocks": 2, "idx": 5}, {"blocks": 2, "idx": 6})
    assert keep_more_blocks({"blocks": 2, "idx": 99}, {"blocks": 3, "idx": 0})
    assert not keep_more_blocks({"blocks": 3, "idx": 0}, {"blocks": 2, "idx": 99})

  def test_clear_one_vehicle_keeps_the_others(self):
    """A per-car reset must not wipe the other vehicles' progress."""
    store = LearnedParamsStore(self.KEY)
    store.save("CAR_A", {"points": [1.0]})
    store.save("CAR_B", {"points": [2.0]})

    store.clear("CAR_A")
    fresh = LearnedParamsStore(self.KEY)
    assert fresh.load("CAR_A") is None
    assert fresh.load("CAR_B") is not None, "CAR_B must survive a CAR_A reset"

  def test_clear_all_removes_everything(self):
    store = LearnedParamsStore(self.KEY)
    store.save("CAR_A", {"points": [1.0]})
    store.clear()
    assert LearnedParamsStore(self.KEY).load("CAR_A") is None

  def test_rejects_non_finite_values(self):
    """NaN is not valid JSON; it would make the document unreadable to the settings page."""
    store = LearnedParamsStore(self.KEY)
    assert not store.save("CAR_A", {"points": [], "lag": float("nan")})
    store.save("CAR_A", {"points": [1.0]})
    assert not store.save("CAR_A", {"points": [], "lag": float("nan")})
    assert len(LearnedParamsStore(self.KEY).load("CAR_A")["points"]) == 1

  def test_document_is_strict_json(self):
    """What we write must be readable by a non-Python JSON parser."""
    store = LearnedParamsStore(self.KEY)
    store.save("CAR_A", {"points": [[0.1, 0.2]], "blocks": 1, "idx": 2})
    raw = Params().get(self.KEY)
    parsed = json.loads(raw.decode("utf-8"))
    assert "CAR_A" in parsed
    assert parsed["CAR_A"]["version"] == STORE_VERSION

  def test_lag_percentage_matches_the_learner(self):
    from openpilot.selfdrive.ui.layouts.settings.device import _current_lag_perc
    for blocks, idx in [(0, 0), (0, 1), (0, 99), (1, 0), (2, 50), (4, 99), (5, 0), (7, 33)]:
      with self.subTest(blocks=blocks, idx=idx):
        expected = min(100 * (blocks * BLOCK_SIZE + idx) // (5 * BLOCK_SIZE), 100)
        assert _current_lag_perc(blocks, idx) == expected

  def test_torque_percentage(self):
    from openpilot.selfdrive.ui.layouts.settings.device import _torque_cal_perc
    assert _torque_cal_perc(0) == 0
    assert _torque_cal_perc(2000) == 50
    assert _torque_cal_perc(4000) == 100
    assert _torque_cal_perc(8000) == 100


class TestTorquedConditionLadder(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    LearnedParamsStore("LiveTorqueParameters").clear()

  def tearDown(self):
    LearnedParamsStore("LiveTorqueParameters").clear()
    super().tearDown()

  def test_imu_path_collects(self):
    est = TorqueEstimator(_cp())
    est.reset()
    t = _fill_hist(est)
    before = len(est.filtered_points)
    est.handle_log(t + 0.01, "deviceMotion", _device_motion(True, yaw_rate=0.02))
    assert len(est.filtered_points) > before

  def test_no_imu_pauses_without_substituting(self):
    """No IMU -> pause. No CAN substitute, and certainly no sample from a guessed roll."""
    est = TorqueEstimator(_cp())
    est.reset()
    t = _fill_hist(est)
    assert est._lateral_acc_source(_device_motion(True, yaw_rate=0.02)) is not None
    assert est._lateral_acc_source(_device_motion(False)) is None
    before = len(est.filtered_points)
    est.handle_log(t + 0.01, "deviceMotion", _device_motion(False))
    assert len(est.filtered_points) == before

  def test_override_and_disengage_still_block(self):
    est = TorqueEstimator(_cp())
    est.reset()
    for i in range(est.hist_len):
      t = i * 0.01
      est.handle_log(t, "carControl", car.CarControl(latActive=True))
      est.handle_log(t, "carOutput", car.CarOutput(actuatorsOutput=car.CarControl.Actuators(torque=-0.25)))
      est.handle_log(t, "carState", car.CarState(vEgo=25.0, steeringPressed=True, canValid=True, yawRate=0.0))
    est.handle_log(est.hist_len * 0.01 + 0.01, "deviceMotion", _device_motion(True, yaw_rate=0.02))
    assert len(est.filtered_points) == 0, "steering override must still block samples"


class TestPausedLearnerKeepsProgress(OpenpilotTestCase):
  """The whole point of pausing rather than substituting: a pause must cost nothing."""

  def setUp(self):
    super().setUp()
    LearnedParamsStore("LiveTorqueParameters").clear()
    LearnedParamsStore("LiveDelay").clear()

  def tearDown(self):
    LearnedParamsStore("LiveTorqueParameters").clear()
    LearnedParamsStore("LiveDelay").clear()
    super().tearDown()

  def test_torqued_pause_preserves_stored_points(self):
    est = TorqueEstimator(_cp("PAUSE_CAR"))
    est.reset()
    key = list(est.filtered_points.buckets)[3]
    for i in range(300):
      est.filtered_points.add_point((key[0] + key[1]) / 2.0, 0.3 * i)
    assert est.save_cache()
    assert len(LearnedParamsStore("LiveTorqueParameters").load("PAUSE_CAR")["points"]) == 300

    # a fresh process on a drive with no IMU at all: learns nothing, must not shrink the cache
    for _ in range(5):
      paused = TorqueEstimator(_cp("PAUSE_CAR"))
      paused.reset()
      assert len(paused.filtered_points) == 0
      assert not paused.save_cache()

    assert len(LearnedParamsStore("LiveTorqueParameters").load("PAUSE_CAR")["points"]) == 300

  def test_lagd_pause_preserves_blocks_and_idx(self):
    store = LearnedParamsStore("LiveDelay")
    est = LateralLagEstimator(car.CarParams(carFingerprint="PAUSE_CAR", steerActuatorDelay=0.12), 0.05)
    est.reset(0.31, 4, 37)
    assert est.save_cache()

    for _ in range(5):
      paused = LateralLagEstimator(car.CarParams(carFingerprint="PAUSE_CAR", steerActuatorDelay=0.12), 0.05)
      got = retrieve_initial_lag(store, car.CarParams(carFingerprint="PAUSE_CAR"))
      assert got == (0.31, 4, 37)
      assert not paused.save_cache()

    assert retrieve_initial_lag(store, car.CarParams(carFingerprint="PAUSE_CAR")) == (0.31, 4, 37)

  def test_lagd_pause_flag_when_imu_missing(self):
    est = LateralLagEstimator(car.CarParams(carFingerprint="PAUSE_CAR", steerActuatorDelay=0.12), 0.05)
    est.handle_log(0.0, "deviceMotion", _device_motion(False))
    assert est.pose_valid is False, "missing IMU must pause, not fall back"

    est.handle_log(0.05, "deviceMotion", _device_motion(True, yaw_rate=0.1))
    assert est.pose_valid is True


class TestTorquedPersistence(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    LearnedParamsStore("LiveTorqueParameters").clear()

  def tearDown(self):
    LearnedParamsStore("LiveTorqueParameters").clear()
    super().tearDown()

  def test_cache_roundtrip_and_monotonicity(self):
    est = TorqueEstimator(_cp("TORQUE_CAR"))
    est.reset()
    key = list(est.filtered_points.buckets)[3]
    for i in range(120):
      est.filtered_points.add_point((key[0] + key[1]) / 2.0, 0.2 * i)
    assert est.save_cache()

    # restart: a fresh estimator must recover the points
    est2 = TorqueEstimator(_cp("TORQUE_CAR"))
    assert len(est2.filtered_points) == 120

    # an estimator that lost its state must not shrink the stored set
    est3 = TorqueEstimator(_cp("TORQUE_CAR"))
    est3.reset()
    assert not est3.save_cache()
    assert len(LearnedParamsStore("LiveTorqueParameters").load("TORQUE_CAR")["points"]) == 120

  def test_other_vehicle_does_not_inherit(self):
    est = TorqueEstimator(_cp("CAR_A"))
    est.reset()
    key = list(est.filtered_points.buckets)[0]
    for _ in range(50):
      est.filtered_points.add_point((key[0] + key[1]) / 2.0, 0.1)
    est.save_cache()

    est_b = TorqueEstimator(_cp("CAR_B"))
    assert len(est_b.filtered_points) == 0, "CAR_B must start clean, not inherit CAR_A's samples"


class TestCanImuIsNeverLearnedFrom(OpenpilotTestCase):
  """The CAN IMU may drive control, but it must never reach a learner."""

  def setUp(self):
    super().setUp()
    LearnedParamsStore("LiveTorqueParameters").clear()
    LearnedParamsStore("LiveDelay").clear()

  def tearDown(self):
    LearnedParamsStore("LiveTorqueParameters").clear()
    LearnedParamsStore("LiveDelay").clear()
    super().tearDown()

  def _torqued_with_pose(self, pose):
    est = TorqueEstimator(_cp("CAN_CAR"))
    est.reset()
    t = _fill_hist(est)
    est.handle_log(t + 0.01, "deviceMotion", pose)
    return est

  def test_torqued_refuses_can_only_pose(self):
    good = self._torqued_with_pose(_device_motion(True, yaw_rate=0.02))
    assert len(good.filtered_points) > 0, "sanity: a real IMU pose must still produce samples"

    can_only = self._torqued_with_pose(_device_motion(False, yaw_rate=0.02, can_imu_only=True))
    assert len(can_only.filtered_points) == 0, "a CAN-only pose must not feed the torque learner"

  def test_torqued_resumes_when_the_imu_comes_back(self):
    """The pause must not be sticky - a returning IMU has to start learning again."""
    est = TorqueEstimator(_cp("CAN_CAR"))
    est.reset()
    t = _fill_hist(est)

    est.handle_log(t + 0.01, "deviceMotion", _device_motion(False, yaw_rate=0.02, can_imu_only=True))
    assert len(est.filtered_points) == 0
    est.handle_log(t + 0.02, "deviceMotion", _device_motion(True, yaw_rate=0.02, can_imu_only=False))
    assert len(est.filtered_points) > 0, "learning must resume once a real IMU is back"

  def test_lagd_refuses_can_only_pose(self):
    est = LateralLagEstimator(car.CarParams(carFingerprint="CAN_CAR", steerActuatorDelay=0.12), 0.05)
    est.reset(0.3, 4, 50)
    est.handle_log(1.0, "deviceMotion", _device_motion(False, yaw_rate=0.02, can_imu_only=True))
    assert est.pose_valid is False, "lagd must treat a CAN-only pose as unusable"

    est.handle_log(1.05, "deviceMotion", _device_motion(True, yaw_rate=0.02, can_imu_only=False))
    assert est.pose_valid is True, "lagd must accept the pose again once a real IMU is back"


if __name__ == "__main__":
  unittest.main()
