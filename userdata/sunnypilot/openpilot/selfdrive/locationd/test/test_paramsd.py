import json
import random
import numpy as np

from openpilot.common.test import OpenpilotTestCase
from openpilot.cereal import messaging
from openpilot.selfdrive.locationd.paramsd import retrieve_initial_vehicle_params
from openpilot.selfdrive.locationd.learned_params_store import LearnedParamsStore, live_parameters_entry
from openpilot.selfdrive.locationd.models.car_kf import CarKalman
from openpilot.common.params import Params
from opendbc.car.structs import car


def get_random_vehicle_parameters(CP):
  msg = messaging.new_message("vehicleParameters")
  msg.vehicleParameters.steerRatio = (random.random() + 0.5) * CP.steerRatio
  msg.vehicleParameters.stiffnessFactor = random.random()
  msg.vehicleParameters.angleOffsetAverageDeg = random.random()
  msg.vehicleParameters.debugFilterState.std = [random.random() for _ in range(CarKalman.P_initial.shape[0])]
  return msg


class TestParamsd(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    Params().remove("LiveParametersV2")
    Params().remove("CarParamsPrevRoute")

  def test_read_saved_params(self):
    params = Params()

    CP = car.CarParams(carFingerprint="HONDA_CIVIC", steerRatio=15.38)

    msg = get_random_vehicle_parameters(CP)
    params.put("LiveParametersV2", msg.to_bytes(), block=True)
    params.put("CarParamsPrevRoute", CP.to_bytes(), block=True)

    store = LearnedParamsStore("LiveParametersV2")
    sr, sf, offset, p_init = retrieve_initial_vehicle_params(params, CP, replay=True, debug=True, store=store)
    np.testing.assert_allclose(sr, msg.vehicleParameters.steerRatio)
    np.testing.assert_allclose(sf, msg.vehicleParameters.stiffnessFactor)
    np.testing.assert_allclose(offset, msg.vehicleParameters.angleOffsetAverageDeg)
    np.testing.assert_equal(p_init.shape, CarKalman.P_initial.shape)
    np.testing.assert_allclose(np.diagonal(p_init), msg.vehicleParameters.debugFilterState.std)

    # The flat blob is migrated under this car, not left global.
    doc = json.loads(params.get("LiveParametersV2").decode())
    assert list(doc) == [CP.carFingerprint]
    assert "blob" in doc[CP.carFingerprint]

  def test_switching_cars_keeps_each_learning_separate(self):
    params = Params()
    CP_A = car.CarParams(carFingerprint="TEST_CAR_A", steerRatio=15.0)
    CP_B = car.CarParams(carFingerprint="TEST_CAR_B", steerRatio=16.0)

    msg_a = get_random_vehicle_parameters(CP_A)
    msg_b = get_random_vehicle_parameters(CP_B)

    store = LearnedParamsStore("LiveParametersV2")
    assert store.save(CP_A.carFingerprint, live_parameters_entry(msg_a.to_bytes()), force=True)
    assert store.save(CP_B.carFingerprint, live_parameters_entry(msg_b.to_bytes()), force=True)

    sr_a, sf_a, off_a, _ = retrieve_initial_vehicle_params(params, CP_A, replay=True, debug=True, store=store)
    sr_b, sf_b, off_b, _ = retrieve_initial_vehicle_params(params, CP_B, replay=True, debug=True, store=store)
    np.testing.assert_allclose(sr_a, msg_a.vehicleParameters.steerRatio)
    np.testing.assert_allclose(sf_a, msg_a.vehicleParameters.stiffnessFactor)
    np.testing.assert_allclose(off_a, msg_a.vehicleParameters.angleOffsetAverageDeg)
    np.testing.assert_allclose(sr_b, msg_b.vehicleParameters.steerRatio)
    np.testing.assert_allclose(sf_b, msg_b.vehicleParameters.stiffnessFactor)
    np.testing.assert_allclose(off_b, msg_b.vehicleParameters.angleOffsetAverageDeg)

    store.clear(CP_A.carFingerprint)
    assert store.load(CP_A.carFingerprint) is None
    assert store.load(CP_B.carFingerprint) is not None

  def test_legacy_blob_stays_with_previous_car(self):
    params = Params()
    CP_A = car.CarParams(carFingerprint="TEST_CAR_A", steerRatio=15.0)
    CP_B = car.CarParams(carFingerprint="TEST_CAR_B", steerRatio=16.0)

    msg_a = get_random_vehicle_parameters(CP_A)
    msg_a.vehicleParameters.steerRatio = 0.9 * CP_A.steerRatio
    params.put("LiveParametersV2", msg_a.to_bytes(), block=True)
    params.put("CarParamsPrevRoute", CP_A.to_bytes(), block=True)

    store = LearnedParamsStore("LiveParametersV2")
    sr, sf, offset, p_init = retrieve_initial_vehicle_params(params, CP_B, replay=True, debug=False, store=store)
    np.testing.assert_allclose(sr, CP_B.steerRatio)
    np.testing.assert_allclose(sf, 1.0)
    np.testing.assert_allclose(offset, 0.0)
    assert p_init is None

    doc = json.loads(params.get("LiveParametersV2").decode())
    assert CP_A.carFingerprint in doc
    assert CP_B.carFingerprint not in doc

    sr_a, _, _, _ = retrieve_initial_vehicle_params(params, CP_A, replay=True, debug=True, store=store)
    np.testing.assert_allclose(sr_a, msg_a.vehicleParameters.steerRatio)
