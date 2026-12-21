"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import random
import time

from openpilot.common.parameterized import parameterized

from openpilot.cereal import custom
from openpilot.common.constants import CV
from openpilot.common.params import Params
from openpilot.sunnypilot.selfdrive.controls.lib.speed_limit import LIMIT_MAX_MAP_DATA_AGE

from openpilot.sunnypilot.selfdrive.controls.lib.speed_limit.speed_limit_resolver import SpeedLimitResolver, ALL_SOURCES
from openpilot.sunnypilot.selfdrive.controls.lib.speed_limit.common import Policy
from openpilot.common.test import OpenpilotTestCase

SpeedLimitSource = custom.LongitudinalPlanSP.SpeedLimit.Source


def create_mock(properties, mocker):
  mock = mocker.MagicMock()
  for _property, value in properties.items():
    setattr(mock, _property, value)
  return mock


def setup_sm_mock(mocker):
  cruise_speed_limit = random.uniform(0, 120)
  live_map_data_limit = random.uniform(0, 120)

  car_state = create_mock({
    'gasPressed': False,
    'brakePressed': False,
    'standstill': False,
  }, mocker)
  car_state_sp = create_mock({
    'speedLimit': cruise_speed_limit,
  }, mocker)
  live_map_data = create_mock({
    'speedLimit': live_map_data_limit,
    'speedLimitValid': True,
    'speedLimitAhead': 0.,
    'speedLimitAheadValid': 0.,
    'speedLimitAheadDistance': 0.,
  }, mocker)
  gps_data = create_mock({
    'unixTimestampMillis': time.monotonic() * 1e3,
  }, mocker)
  sm_mock = mocker.MagicMock()
  sm_mock.__getitem__.side_effect = lambda key: {
    'carState': car_state,
    'liveMapDataSP': live_map_data,
    'carStateSP': car_state_sp,
    'gpsLocation': gps_data,
  }[key]
  return sm_mock


parametrized_policies = parameterized.expand(
  [
    (Policy.car_state_only, 'carStateSP', SpeedLimitSource.car),
    (Policy.car_state_priority, 'carStateSP', SpeedLimitSource.car),
    (Policy.map_data_only, 'liveMapDataSP', SpeedLimitSource.map),
    (Policy.map_data_priority, 'liveMapDataSP', SpeedLimitSource.map),
  ],
  names=["policy", "sm_key", "function_key"]
)


def resolver_class():
  return SpeedLimitResolver


class TestSpeedLimitResolverValidation(OpenpilotTestCase):

  @parameterized.expand(list(Policy), names=["policy"])
  def test_initial_state(self, resolver_class, policy):
    resolver = resolver_class()
    resolver.policy = policy
    for source in ALL_SOURCES:
      if source in resolver.limit_solutions:
        assert resolver.limit_solutions[source] == 0.
        assert resolver.distance_solutions[source] == 0.

  @parametrized_policies
  def test_resolver(self, resolver_class, policy, sm_key, function_key, mocker):
    resolver = resolver_class()
    resolver.policy = policy
    sm_mock = setup_sm_mock(mocker)
    source_speed_limit = sm_mock[sm_key].speedLimit

    # Assert the resolver
    resolver.update(source_speed_limit, sm_mock)
    assert resolver.speed_limit == source_speed_limit
    assert resolver.source == ALL_SOURCES[function_key]

  def test_resolver_combined(self, resolver_class, mocker):
    resolver = resolver_class()
    resolver.policy = Policy.combined
    sm_mock = setup_sm_mock(mocker)
    socket_to_source = {'carStateSP': SpeedLimitSource.car, 'liveMapDataSP': SpeedLimitSource.map}
    minimum_key, minimum_speed_limit = min(
      ((key, sm_mock[key].speedLimit) for key in
       socket_to_source.keys()), key=lambda x: x[1])

    # Assert the resolver
    resolver.update(minimum_speed_limit, sm_mock)
    assert resolver.speed_limit == minimum_speed_limit
    assert resolver.source == socket_to_source[minimum_key]

  @parametrized_policies
  def test_parser(self, resolver_class, policy, sm_key, function_key, mocker):
    resolver = resolver_class()
    resolver.policy = policy
    sm_mock = setup_sm_mock(mocker)
    source_speed_limit = sm_mock[sm_key].speedLimit

    # Assert the parsing
    resolver.update(source_speed_limit, sm_mock)
    assert resolver.limit_solutions[ALL_SOURCES[function_key]] == source_speed_limit
    assert resolver.distance_solutions[ALL_SOURCES[function_key]] == 0.

  @parameterized.expand(list(Policy), names=["policy"])
  def test_resolve_interaction_in_update(self, resolver_class, policy, mocker):
    v_ego = 50
    resolver = resolver_class()
    resolver.policy = policy

    sm_mock = setup_sm_mock(mocker)
    resolver.update(v_ego, sm_mock)

    # After resolution
    assert resolver.speed_limit is not None
    assert resolver.distance is not None
    assert resolver.source is not None

  @parameterized.expand(list(Policy), names=["policy"])
  def test_old_map_data_ignored(self, resolver_class, policy, mocker):
    resolver = resolver_class()
    resolver.policy = policy
    sm_mock = mocker.MagicMock()
    sm_mock['gpsLocation'].unixTimestampMillis = (time.monotonic() - 2 * LIMIT_MAX_MAP_DATA_AGE) * 1e3
    resolver._get_from_map_data(sm_mock)
    assert resolver.limit_solutions[SpeedLimitSource.map] == 0.
    assert resolver.distance_solutions[SpeedLimitSource.map] == 0.


def setup_hd_sm_mock(mocker, hd_kph=100., valid=True, limit_valid=True, alive=True,
                     road_class=0, road_form=15, main_side=1,
                     map_limit_ms=0., map_valid=False):
  """SubMaster stand-in for the BYD HD feed path; OSM map defaults to absent."""
  byd_nav = create_mock({
    'valid': valid,
    'speedLimitValid': limit_valid,
    'speedLimitKph': hd_kph,
    'roadClass': road_class,
    'roadForm': road_form,
    'mainSideRoad': main_side,
  }, mocker)
  live_map_data = create_mock({
    'speedLimit': map_limit_ms,
    'speedLimitValid': map_valid,
    'speedLimitAhead': 0.,
    'speedLimitAheadValid': False,
    'speedLimitAheadDistance': 0.,
    'roadName': '',
  }, mocker)
  gps_data = create_mock({
    'unixTimestampMillis': time.monotonic() * 1e3,
  }, mocker)
  sm_mock = mocker.MagicMock()
  sm_mock.__getitem__.side_effect = lambda key: {
    'bydNavInfo': byd_nav,
    'liveMapDataSP': live_map_data,
    'carStateSP': create_mock({'speedLimit': 0.}, mocker),
    'gpsLocation': gps_data,
    'gpsLocationExternal': gps_data,
  }[key]
  sm_mock.alive = {'bydNavInfo': alive, 'liveMapDataSP': True}
  return sm_mock


class TestHdNavSpeedLimit(OpenpilotTestCase):

  def test_hd_nav_supplies_map_solution(self, resolver_class, mocker):
    resolver = resolver_class()
    resolver.hd_nav_enabled = True
    sm_mock = setup_hd_sm_mock(mocker)
    resolver._get_from_map_data(sm_mock)
    assert resolver.limit_solutions[SpeedLimitSource.map] == 100. * CV.KPH_TO_MS

  def test_hd_nav_preferred_over_osm(self, resolver_class, mocker):
    resolver = resolver_class()
    resolver.hd_nav_enabled = True
    sm_mock = setup_hd_sm_mock(mocker, hd_kph=120., map_limit_ms=16.6, map_valid=True)
    resolver._get_from_map_data(sm_mock)
    assert resolver.limit_solutions[SpeedLimitSource.map] == 120. * CV.KPH_TO_MS

  def test_hd_nav_disabled_falls_back_to_osm(self, resolver_class, mocker):
    resolver = resolver_class()
    resolver.hd_nav_enabled = False
    resolver.v_ego = 0.  # _process_map_data normally gets this via update()
    sm_mock = setup_hd_sm_mock(mocker, hd_kph=120., map_limit_ms=16.6, map_valid=True)
    resolver._get_from_map_data(sm_mock)
    assert abs(resolver.limit_solutions[SpeedLimitSource.map] - 16.6) < 1e-6

  def test_hd_nav_stale_or_invalid_ignored(self, resolver_class, mocker):
    for kwargs in ({'alive': False}, {'valid': False}, {'limit_valid': False}, {'hd_kph': 0.}):
      resolver = resolver_class()
      resolver.hd_nav_enabled = True
      sm_mock = setup_hd_sm_mock(mocker, **kwargs)
      assert resolver._hd_nav_limit_kph(sm_mock) == 0.

  def test_hd_nav_road_change_retires_repeated_limit(self, resolver_class, mocker):
    resolver = resolver_class()
    resolver.hd_nav_enabled = True
    sm_mock = setup_hd_sm_mock(mocker, hd_kph=120., road_class=0)
    assert resolver._hd_nav_limit_kph(sm_mock) == 120.
    # make the 120 look long-stable so the road-change grace period is over
    resolver._hd_nav_freshness.value_changed_at = time.monotonic() - 10.
    # same value, road becomes non-highway: the repeated 120 belongs to the old road
    sm_mock2 = setup_hd_sm_mock(mocker, hd_kph=120., road_class=1)
    assert resolver._hd_nav_limit_kph(sm_mock2) == 0.
    # a genuinely new value on the new road is accepted
    sm_mock3 = setup_hd_sm_mock(mocker, hd_kph=80., road_class=1)
    assert resolver._hd_nav_limit_kph(sm_mock3) == 80.

  def test_hd_nav_in_vision_cross_check(self, resolver_class, mocker):
    resolver = resolver_class()
    resolver.hd_nav_enabled = True
    sm_mock = setup_hd_sm_mock(mocker, hd_kph=100.)
    refs = dict(resolver._reference_limits_kph(sm_mock))
    assert refs.get('hd_nav') == 100.

  def test_hd_nav_param_gate(self, resolver_class):
    # Params.put is queued (takes ~1 s to land); poll for the read-back.
    def put_and_wait(params, value):
      params.put("BydHdMapEnable", value)
      deadline = time.monotonic() + 5.
      while time.monotonic() < deadline:
        if params.get("BydHdMapEnable") == value:
          return True
        time.sleep(0.1)
      return False

    params = Params()
    try:
      assert put_and_wait(params, 0)
      resolver = resolver_class()
      assert resolver.hd_nav_enabled is False
      assert put_and_wait(params, 1)
      assert resolver._read_hd_nav_enabled() is True
    finally:
      put_and_wait(params, 1)
