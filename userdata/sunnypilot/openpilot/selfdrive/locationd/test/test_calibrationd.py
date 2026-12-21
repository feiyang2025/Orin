import random

import numpy as np

from openpilot.common.test import OpenpilotTestCase
import openpilot.cereal.messaging as messaging
from openpilot.cereal import log
from openpilot.common.params import Params
from openpilot.selfdrive.locationd.calibrationd import Calibrator, INPUTS_NEEDED, INPUTS_WANTED, BLOCK_SIZE, MIN_SPEED_FILTER, \
                                                         MAX_YAW_RATE_FILTER, SMOOTH_CYCLES, HEIGHT_INIT, MAX_ALLOWED_PITCH_SPREAD, MAX_ALLOWED_YAW_SPREAD, \
                                                         RPY_INIT
from openpilot.selfdrive.locationd.learned_params_store import LearnedParamsStore


def process_messages(c, cam_odo_calib, cycles,
                     cam_odo_speed=MIN_SPEED_FILTER + 1,
                     carstate_speed=MIN_SPEED_FILTER + 1,
                     cam_odo_yr=0.0,
                     cam_odo_speed_std=1e-3,
                     cam_odo_height_std=1e-3):
  old_rpy_weight_prev = 0.0
  for _ in range(cycles):
    assert (old_rpy_weight_prev - c.old_rpy_weight < 1/SMOOTH_CYCLES + 1e-3)
    old_rpy_weight_prev = c.old_rpy_weight
    c.handle_v_ego(carstate_speed)
    c.handle_cam_odom([cam_odo_speed,
                       np.sin(cam_odo_calib[2]) * cam_odo_speed,
                       -np.sin(cam_odo_calib[1]) * cam_odo_speed],
                        [0.0, 0.0, cam_odo_yr],
                        [0.0, 0.0, 0.0],
                        [cam_odo_speed_std, cam_odo_speed_std, cam_odo_speed_std],
                        [0.0, 0.0, HEIGHT_INIT.item()],
                        [cam_odo_height_std, cam_odo_height_std, cam_odo_height_std])

class TestCalibrationd(OpenpilotTestCase):

  def test_read_saved_params(self):
    """A cache written before extrinsics were keyed by vehicle is adopted by the car present now."""
    msg = messaging.new_message('extrinsicsCalibration')
    msg.extrinsicsCalibration.validBlocks = random.randint(1, 10)
    msg.extrinsicsCalibration.rpyCalib = [random.random() for _ in range(3)]
    msg.extrinsicsCalibration.height = [random.random() for _ in range(1)]
    Params().put("CalibrationParams", msg.to_bytes(), block=True)
    c = Calibrator(param_put=True, fingerprint="CAR_A")

    np.testing.assert_allclose(msg.extrinsicsCalibration.rpyCalib, c.rpy)
    np.testing.assert_allclose(msg.extrinsicsCalibration.height, c.height)
    assert msg.extrinsicsCalibration.validBlocks == c.valid_blocks

  def test_saved_params_are_per_vehicle(self):
    """Car B must never drive on car A's extrinsics."""
    c_a = Calibrator(param_put=True, fingerprint="CAR_A")
    process_messages(c_a, [0.0, 0.02, 0.01], BLOCK_SIZE * (INPUTS_NEEDED + 1))
    c_a.save_cache()
    blocks_a = c_a.valid_blocks
    assert blocks_a >= INPUTS_NEEDED

    c_b = Calibrator(param_put=True, fingerprint="CAR_B")
    assert c_b.valid_blocks == 0
    assert c_b.cal_status == log.ExtrinsicsCalibration.Status.uncalibrated
    np.testing.assert_allclose(c_b.rpy, RPY_INIT)

    # ...while car A's own entry survives the switch and is restored next time.
    c_a_again = Calibrator(param_put=True, fingerprint="CAR_A")
    assert c_a_again.valid_blocks == blocks_a
    np.testing.assert_allclose(c_a_again.rpy, c_a.rpy, atol=1e-6)

  def test_no_fingerprint_restores_nothing(self):
    """Without a vehicle to key on there is no honest answer, so start uncalibrated."""
    LearnedParamsStore("CalibrationParams").save(
      "CAR_A", {"rpy": [0.0, 0.02, 0.01], "validBlocks": 40, "wideFromDeviceEuler": [0.0, 0.0, 0.0], "height": [1.2]})

    c = Calibrator(param_put=True, fingerprint=None)
    assert c.valid_blocks == 0
    assert c.cal_status == log.ExtrinsicsCalibration.Status.uncalibrated
    assert not c.save_cache(), "nowhere to write without a fingerprint"

  def test_save_never_lowers_progress(self):
    """calibrationd writes on a timer whether or not this car is producing good blocks."""
    c = Calibrator(param_put=True, fingerprint="CAR_A")
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * (INPUTS_NEEDED + 2))
    c.save_cache()
    blocks = c.valid_blocks
    assert blocks >= INPUTS_NEEDED

    c.valid_blocks = 0
    assert not c.save_cache()
    assert LearnedParamsStore("CalibrationParams").load("CAR_A")["validBlocks"] == blocks

  def test_mount_change_reset_is_persisted(self):
    """When calibrationd decides the mount moved, that decision has to survive a power cycle."""
    c = Calibrator(param_put=True, fingerprint="CAR_A")
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * (INPUTS_NEEDED + 1))
    c.save_cache()
    assert LearnedParamsStore("CalibrationParams").load("CAR_A")["validBlocks"] == INPUTS_NEEDED

    process_messages(c, [0.0, MAX_ALLOWED_PITCH_SPREAD * 1.1, 0.0], BLOCK_SIZE + 10)
    assert c.valid_blocks == 1
    assert c.cal_status == log.ExtrinsicsCalibration.Status.recalibrating
    assert LearnedParamsStore("CalibrationParams").load("CAR_A")["validBlocks"] == 1

  def test_cache_entry_is_readable_json(self):
    """Entries stay greppable with `strings` on a device that is not booting."""
    c = Calibrator(param_put=True, fingerprint="CAR_A")
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * (INPUTS_NEEDED + 1))
    c.save_cache()

    entry = LearnedParamsStore("CalibrationParams").load("CAR_A")
    assert entry["calStatus"] in ("uncalibrated", "calibrated", "invalid", "recalibrating")
    assert len(entry["rpy"]) == 3 and len(entry["height"]) == 1 and len(entry["wideFromDeviceEuler"]) == 3
    assert entry["validBlocks"] == INPUTS_NEEDED


  def test_calibration_basics(self):
    c = Calibrator(param_put=False)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * (INPUTS_WANTED + 1))
    assert c.valid_blocks == INPUTS_WANTED
    np.testing.assert_allclose(c.rpy, np.zeros(3))
    np.testing.assert_allclose(c.height, HEIGHT_INIT)
    c.reset()


  def test_calibration_low_speed_reject(self):
    c = Calibrator(param_put=False)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * INPUTS_WANTED, cam_odo_speed=MIN_SPEED_FILTER - 1)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * INPUTS_WANTED, carstate_speed=MIN_SPEED_FILTER - 1)
    assert c.valid_blocks == 0
    np.testing.assert_allclose(c.rpy, np.zeros(3))
    np.testing.assert_allclose(c.height, HEIGHT_INIT)


  def test_calibration_yaw_rate_reject(self):
    c = Calibrator(param_put=False)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * INPUTS_WANTED, cam_odo_yr=MAX_YAW_RATE_FILTER)
    assert c.valid_blocks == 0
    np.testing.assert_allclose(c.rpy, np.zeros(3))
    np.testing.assert_allclose(c.height, HEIGHT_INIT)


  def test_calibration_speed_std_reject(self):
    c = Calibrator(param_put=False)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * INPUTS_WANTED, cam_odo_speed_std=1e3)
    assert c.valid_blocks == INPUTS_NEEDED
    np.testing.assert_allclose(c.rpy, np.zeros(3))


  def test_calibration_speed_std_height_reject(self):
    c = Calibrator(param_put=False)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * INPUTS_WANTED, cam_odo_height_std=1e3)
    assert c.valid_blocks == INPUTS_NEEDED
    np.testing.assert_allclose(c.rpy, np.zeros(3))


  def test_calibration_auto_reset(self):
    c = Calibrator(param_put=False)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * (INPUTS_NEEDED + 1))
    assert c.valid_blocks == INPUTS_NEEDED
    np.testing.assert_allclose(c.rpy, [0.0, 0.0, 0.0], atol=1e-3)
    process_messages(c, [0.0, MAX_ALLOWED_PITCH_SPREAD*0.9, MAX_ALLOWED_YAW_SPREAD*0.9], BLOCK_SIZE + 10)
    assert c.valid_blocks == INPUTS_NEEDED + 1
    assert c.cal_status == log.ExtrinsicsCalibration.Status.calibrated

    c = Calibrator(param_put=False)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * (INPUTS_NEEDED + 1))
    assert c.valid_blocks == INPUTS_NEEDED
    np.testing.assert_allclose(c.rpy, [0.0, 0.0, 0.0])
    process_messages(c, [0.0, MAX_ALLOWED_PITCH_SPREAD*1.1, 0.0], BLOCK_SIZE + 10)
    assert c.valid_blocks == 1
    assert c.cal_status == log.ExtrinsicsCalibration.Status.recalibrating
    np.testing.assert_allclose(c.rpy, [0.0, MAX_ALLOWED_PITCH_SPREAD*1.1, 0.0], atol=1e-2)

    c = Calibrator(param_put=False)
    process_messages(c, [0.0, 0.0, 0.0], BLOCK_SIZE * (INPUTS_NEEDED + 1))
    assert c.valid_blocks == INPUTS_NEEDED
    np.testing.assert_allclose(c.rpy, [0.0, 0.0, 0.0])
    process_messages(c, [0.0, 0.0, MAX_ALLOWED_YAW_SPREAD*1.1], BLOCK_SIZE + 10)
    assert c.valid_blocks == 1
    assert c.cal_status == log.ExtrinsicsCalibration.Status.recalibrating
    np.testing.assert_allclose(c.rpy, [0.0, 0.0, MAX_ALLOWED_YAW_SPREAD*1.1], atol=1e-2)
