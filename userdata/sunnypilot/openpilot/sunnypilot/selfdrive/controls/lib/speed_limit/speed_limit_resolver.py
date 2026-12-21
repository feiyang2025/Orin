"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import time

import openpilot.cereal.messaging as messaging
from openpilot.cereal import custom
from openpilot.common.constants import CV
from openpilot.common.gps import get_gps_location_service
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.sunnypilot.common.params_memory import get_memory_params
from openpilot.common.realtime import DT_MDL
from openpilot.sunnypilot import PARAMS_UPDATE_PERIOD, get_sanitize_int_param
from openpilot.sunnypilot.selfdrive.controls.lib.speed_limit import (
  LIMIT_MAX_MAP_DATA_AGE, LIMIT_ADAPT_ACC, LIMIT_VISION_SUDDEN_DROP_RATIO,
  LIMIT_VISION_MATCH_RATIO, LIMIT_VISION_MATCH_MIN_KPH, LIMIT_VISION_AHEAD_MAX_DISTANCE,
  LIMIT_VISION_MAX_KPH, LIMIT_CARROT_NAV_DATA_AGE, LIMIT_MAP_HOLD_TIME,
  LIMIT_HD_NAV_DATA_AGE,
)
from openpilot.sunnypilot.selfdrive.controls.lib.speed_limit.common import Policy, OffsetType
from openpilot.sunnypilot.selfdrive.controls.lib.speed_limit.nav_limit_freshness import NavLimitFreshness
from openpilot.sunnypilot.selfdrive.controls.lib.speed_limit.offset import speed_limit_offset_kph

SpeedLimitSource = custom.LongitudinalPlanSP.SpeedLimit.Source

ALL_SOURCES = tuple(SpeedLimitSource.schema.enumerants.values())


class SpeedLimitResolver:
  limit_solutions: dict[custom.LongitudinalPlanSP.SpeedLimit.Source, float]
  distance_solutions: dict[custom.LongitudinalPlanSP.SpeedLimit.Source, float]
  v_ego: float
  speed_limit: float
  speed_limit_last: float
  speed_limit_final: float
  speed_limit_final_last: float
  distance: float
  source: custom.LongitudinalPlanSP.SpeedLimit.Source
  speed_limit_offset: float

  def __init__(self):
    self.params = Params()
    self.params_memory = get_memory_params()
    self.frame = -1

    self._gps_location_service = get_gps_location_service(self.params)
    self.limit_solutions = {}  # Store for speed limit solutions from different sources
    self.distance_solutions = {}  # Store for distance to current speed limit start for different sources

    self.policy = self.params.get("SpeedLimitPolicy", return_default=True)
    self.policy = get_sanitize_int_param(
      "SpeedLimitPolicy",
      Policy.min().value,
      Policy.max().value,
      self.params
    )
    self._policy_to_sources_map = {
      Policy.car_state_only: [SpeedLimitSource.car],
      Policy.map_data_only: [SpeedLimitSource.map],
      Policy.car_state_priority: [SpeedLimitSource.car, SpeedLimitSource.vision, SpeedLimitSource.map],
      Policy.map_data_priority: [SpeedLimitSource.map, SpeedLimitSource.vision, SpeedLimitSource.car],
      Policy.combined: [SpeedLimitSource.car, SpeedLimitSource.map, SpeedLimitSource.vision],
      Policy.vision_priority: [SpeedLimitSource.vision, SpeedLimitSource.map, SpeedLimitSource.car],
      Policy.vision_only: [SpeedLimitSource.vision],
    }
    self.source = SpeedLimitSource.none
    for source in ALL_SOURCES:
      self._reset_limit_sources(source)

    self.is_metric = self.params.get_bool("IsMetric")
    self.offset_type = get_sanitize_int_param(
      "SpeedLimitOffsetType",
      OffsetType.min().value,
      OffsetType.max().value,
      self.params
    )
    self.offset_value = self.params.get("SpeedLimitValueOffset", return_default=True) or 0

    self.speed_limit = 0.
    self.speed_limit_last = 0.
    self.speed_limit_final = 0.
    self.speed_limit_final_last = 0.
    self.speed_limit_offset = 0.
    self.vision_end_of_limit = False
    # Last vision value that passed the map/nav cross-check. A suspicious
    # reading holds this value instead of dropping the target speed.
    self._vision_solution_last = 0.
    self.vision_drop_guarded = False
    self._vision_guard_note = ""

    # Map-priority hold. Navigation can briefly stop refreshing (stale packet,
    # GPS gap); do not hand control to vision during that window.
    self._map_limit_last = 0.
    self._map_limit_last_time = 0.
    self._map_road_name = ""

    # BYD HD navigation feed (`bydNavInfo`, byd_map_bridge). Authoritative local
    # map on this platform: while fresh it supplies the map solution ahead of the
    # OSM fetcher, and it always participates in the vision cross-check.
    self._hd_nav_freshness = NavLimitFreshness()
    self.hd_nav_enabled = self._read_hd_nav_enabled()

  def update_speed_limit_states(self) -> None:
    self.speed_limit_final = self.speed_limit + self.speed_limit_offset

    if self.speed_limit > 0.:
      self.speed_limit_last = self.speed_limit
      self.speed_limit_final_last = self.speed_limit_final
    elif self.vision_end_of_limit:
      # A slashed end-of-limit sign clears the previous vision value rather
      # than holding it for the rest of the drive. Only clear the cached last
      # value when no other source currently supplies a limit.
      self.speed_limit_last = 0.
      self.speed_limit_final_last = 0.

  @property
  def speed_limit_valid(self) -> bool:
    return self.speed_limit > 0.

  @property
  def speed_limit_last_valid(self) -> bool:
    return self.speed_limit_last > 0.

  @property
  def _map_priority(self) -> bool:
    return Policy(self.policy) in (Policy.map_data_only, Policy.map_data_priority)

  def update_params(self):
    if self.frame % int(PARAMS_UPDATE_PERIOD / DT_MDL) == 0:
      self.policy = self.params.get("SpeedLimitPolicy", return_default=True)
      self.is_metric = self.params.get_bool("IsMetric")
      self.hd_nav_enabled = self._read_hd_nav_enabled()
      self.offset_type = get_sanitize_int_param(
        "SpeedLimitOffsetType",
        OffsetType.min().value,
        OffsetType.max().value,
        self.params
      )
      self.offset_value = self.params.get("SpeedLimitValueOffset", return_default=True) or 0

  def _read_hd_nav_enabled(self) -> bool:
    # BydHdMapEnable is an INT param (params_keys.h); unset / corrupt reads as on.
    # Note: `0` is a legitimate value here, so it must not go through `or`.
    raw = self.params.get("BydHdMapEnable", return_default=True)
    try:
      return int(raw) != 0 if raw is not None else True
    except (TypeError, ValueError):
      return True

  def _get_speed_limit_offset(self) -> float:
    # Divide rather than multiply by MS_TO_KPH: the two constants are not exact
    # reciprocals, and a limit of exactly 30/60 km/h must stay on the strict /
    # boundary instead of falling into the next tolerance bucket.
    limit_kph = self.speed_limit / CV.KPH_TO_MS
    offset_kph = speed_limit_offset_kph(limit_kph, self.offset_type, self.offset_value, self.is_metric)
    return float(offset_kph * CV.KPH_TO_MS)

  def _reset_limit_sources(self, source: custom.LongitudinalPlanSP.SpeedLimit.Source) -> None:
    self.limit_solutions[source] = 0.
    self.distance_solutions[source] = 0.

  def _get_from_car_state(self, sm: messaging.SubMaster) -> None:
    self._reset_limit_sources(SpeedLimitSource.car)
    self.limit_solutions[SpeedLimitSource.car] = sm['carStateSP'].speedLimit
    self.distance_solutions[SpeedLimitSource.car] = 0.

  def _get_from_map_data(self, sm: messaging.SubMaster) -> None:
    self._reset_limit_sources(SpeedLimitSource.map)
    # BYD HD navigation feed first: on this platform the OEM TBT limit is the
    # authoritative local map and refreshes with the route, ahead of the
    # network-bound OSM fetcher. Disabled or stale falls through unchanged.
    if self.hd_nav_enabled:
      hd_limit_kph = self._hd_nav_limit_kph(sm)
      if hd_limit_kph > 0.:
        self.limit_solutions[SpeedLimitSource.map] = hd_limit_kph * CV.KPH_TO_MS
        self.distance_solutions[SpeedLimitSource.map] = 0.

    if self.limit_solutions[SpeedLimitSource.map] <= 0.:
      self._process_map_data(sm)
    if self.limit_solutions[SpeedLimitSource.map] <= 0.:
      # mapd / web_mapd has nothing for this road. Fall back to the limit the
      # navigation app reported (phone navigation / KISA / web JSON), still
      # gated on freshness so an ended route cannot keep pinning the speed.
      nav_limit_kph = self._carrot_nav_limit_kph(sm)
      if nav_limit_kph > 0.:
        self.limit_solutions[SpeedLimitSource.map] = nav_limit_kph * CV.KPH_TO_MS
        self.distance_solutions[SpeedLimitSource.map] = 0.

    road_name = self._live_map_road_name(sm)
    if self.limit_solutions[SpeedLimitSource.map] > 0.:
      self._map_limit_last = self.limit_solutions[SpeedLimitSource.map]
      self._map_limit_last_time = time.monotonic()
      self._map_road_name = road_name
    elif self._map_priority and self._map_limit_last > 0.:
      # Map-priority mode: a short gap in map/nav data must not hand control
      # to a camera that may be reading a bus or ramp sign. Hold the last map
      # limit, but drop it when the map already names a different road.
      road_changed = bool(road_name) and bool(self._map_road_name) and road_name != self._map_road_name
      fresh_enough = time.monotonic() - self._map_limit_last_time <= LIMIT_MAP_HOLD_TIME
      if not road_changed and fresh_enough:
        self.limit_solutions[SpeedLimitSource.map] = self._map_limit_last
        self.distance_solutions[SpeedLimitSource.map] = 0.
      else:
        self._map_limit_last = 0.

  @staticmethod
  def _live_map_road_name(sm: messaging.SubMaster | None) -> str:
    if sm is None:
      return ""
    try:
      return str(sm['liveMapDataSP'].roadName)
    except (KeyError, TypeError, ValueError, AttributeError):
      return ""

  @staticmethod
  def _carrot_nav_limit_kph(sm: messaging.SubMaster | None) -> float:
    """Speed limit reported by the navigation app, 0 when missing or stale.

    `carrotMan.nRoadLimitSpeed` is deliberately not used here: it also stores
    the car's own TSR readings and falls back to a 30 km/h placeholder, so it
    cannot be trusted to represent the road. `navSpdLimit` only ever carries a
    value an actual navigation source reported, together with its age.
    """
    if sm is None:
      return 0.
    try:
      if not sm.alive.get('carrotMan', True):
        return 0.
      carrot_man = sm['carrotMan']
      value = carrot_man.navSpdLimit
      age = carrot_man.navSpdLimitAge
    except (KeyError, TypeError, ValueError, AttributeError):
      return 0.
    if not isinstance(value, (int, float)) or not isinstance(age, (int, float)):
      return 0.
    value_kph = float(value)
    if 0. < value_kph <= LIMIT_VISION_MAX_KPH and float(age) <= LIMIT_CARROT_NAV_DATA_AGE:
      return value_kph
    return 0.

  def _hd_nav_limit_kph(self, sm: messaging.SubMaster | None) -> float:
    """Speed limit from the BYD HD navigation feed, 0 when missing or stale.

    `bydNavInfo.speedLimitKph` is the OEM TBT limit of the road being driven,
    published by byd_map_bridge while the OEM nav is active. SubMaster liveness
    retires it when the bridge stops; `NavLimitFreshness` retires a repeated
    value when the TBT road attributes show the car moved to a different road
    (highway -> city, main -> side road) without a new limit packet yet.
    """
    if sm is None or not self.hd_nav_enabled:
      return 0.
    try:
      if not sm.alive.get('bydNavInfo', True):
        return 0.
      nav = sm['bydNavInfo']
      if not (nav.valid and nav.speedLimitValid):
        return 0.
      value = nav.speedLimitKph
      road_key = f"{nav.roadClass}|{nav.roadForm}|{nav.mainSideRoad}"
    except (KeyError, TypeError, ValueError, AttributeError):
      return 0.
    if not isinstance(value, (int, float)):
      return 0.
    value_kph = float(value)
    if not 0. < value_kph <= LIMIT_VISION_MAX_KPH:
      return 0.
    now = time.monotonic()
    self._hd_nav_freshness.update(value_kph, road_key, now)
    return float(self._hd_nav_freshness.get(now, LIMIT_HD_NAV_DATA_AGE))

  def _get_from_vision(self, sm: messaging.SubMaster | None = None) -> None:
    self._reset_limit_sources(SpeedLimitSource.vision)
    self.vision_end_of_limit = False
    self.vision_drop_guarded = False
    if self.params.get("VisionSpeedLimitDetection", return_default=True) is False:
      return

    self.vision_end_of_limit = bool(self.params_memory.get_bool("VisionSpeedLimitEndOfLimit"))
    if self.vision_end_of_limit:
      # A real end-of-limit sign retires the value the guard would otherwise
      # keep holding.
      self._vision_solution_last = 0.
    try:
      speed_limit = float(self.params_memory.get("VisionSpeedLimit", return_default=True) or 0.)
    except (TypeError, ValueError):
      speed_limit = 0.
    if speed_limit <= 0.:
      return

    # The daemon only publishes after temporal confirmation, and records how
    # many independent reads backed that speed. A single weak read is not
    # enough to move the car's target speed on its own.
    try:
      support_count = int(self.params_memory.get("VisionSpeedLimitSupportCount", return_default=True) or 0)
    except (TypeError, ValueError):
      support_count = 0
    if support_count < 2:
      return

    # Cross-check the camera against the map / carrot-man navigation data. A
    # ramp or side-road sign read by mistake is exactly what a sudden, unconfirmed
    # drop looks like; keep the last confirmed value (or let another source win
    # when there is none) instead of braking for the wrong carriageway.
    if self._vision_drop_is_suspicious(speed_limit, sm):
      self.vision_drop_guarded = True
      if self._vision_solution_last > 0.:
        self.limit_solutions[SpeedLimitSource.vision] = self._vision_solution_last
        self.distance_solutions[SpeedLimitSource.vision] = 0.
      return

    self._vision_solution_last = speed_limit
    self.limit_solutions[SpeedLimitSource.vision] = speed_limit
    self.distance_solutions[SpeedLimitSource.vision] = 0.

  def _reference_limits_kph(self, sm: messaging.SubMaster | None) -> list[tuple[str, float]]:
    """Valid map / navigation speed limits in km/h, for the vision cross-check.

    `liveMapDataSP` values are m/s and are only trusted while the GPS fix is
    fresh. The navigation-app limit (`carrotMan.navSpdLimit`) is km/h and is
    trusted while its reported age is fresh; `nRoadLimitSpeed` is not used
    because it defaults to 30 and would corroborate almost any misread.
    """
    if sm is None:
      return []

    refs: list[tuple[str, float]] = []
    try:
      # `alive` already encodes freshness for this service's publish rate.
      gps_data = sm[self._gps_location_service]
      gps_age = time.monotonic() - float(gps_data.unixTimestampMillis) * 1e-3
      if gps_age <= LIMIT_MAX_MAP_DATA_AGE and sm.alive.get('liveMapDataSP', True):
        map_data = sm['liveMapDataSP']
        if map_data.speedLimitValid:
          value_kph = float(map_data.speedLimit) * CV.MS_TO_KPH
          if 0. < value_kph <= LIMIT_VISION_MAX_KPH:
            refs.append(('map', value_kph))
        if map_data.speedLimitAheadValid and 0. < float(map_data.speedLimitAheadDistance) <= LIMIT_VISION_AHEAD_MAX_DISTANCE:
          value_kph = float(map_data.speedLimitAhead) * CV.MS_TO_KPH
          if 0. < value_kph <= LIMIT_VISION_MAX_KPH:
            refs.append(('map_ahead', value_kph))
    except (KeyError, TypeError, ValueError, AttributeError):
      pass

    hd_limit_kph = self._hd_nav_limit_kph(sm)
    if hd_limit_kph > 0.:
      refs.append(('hd_nav', hd_limit_kph))

    nav_limit_kph = self._carrot_nav_limit_kph(sm)
    if nav_limit_kph > 0.:
      refs.append(('nav', nav_limit_kph))

    return refs

  @staticmethod
  def _reference_corroborates(value_kph: float, refs: list[tuple[str, float]]) -> bool:
    tolerance = max(LIMIT_VISION_MATCH_MIN_KPH, value_kph * LIMIT_VISION_MATCH_RATIO)
    return any(abs(value_kph - ref) <= tolerance for _source, ref in refs)

  def _vision_drop_is_suspicious(self, speed_limit: float, sm: messaging.SubMaster | None) -> bool:
    """True when vision disagrees with a valid map/nav reference.

    In map-priority mode any uncorroborated camera reading is ignored while a
    map/nav reference exists. Other policies only hold a reading that asks for
    a >20% drop, so a genuine new lower limit can still come from vision.
    """
    refs = self._reference_limits_kph(sm)
    if not refs:
      return False
    value_kph = speed_limit * CV.MS_TO_KPH
    if self._reference_corroborates(value_kph, refs):
      return False
    highest_kph = max(ref for _source, ref in refs)
    if not self._map_priority and value_kph >= highest_kph * (1. - LIMIT_VISION_SUDDEN_DROP_RATIO):
      return False
    note = f"vision {value_kph:.0f} vs map/nav {highest_kph:.0f} km/h"
    if self._map_priority:
      note += " (map priority)"
    if note != self._vision_guard_note:
      self._vision_guard_note = note
      cloudlog.warning(f"Speed limit cross-check: holding previous limit, {note}")
    return True

  def _process_map_data(self, sm: messaging.SubMaster) -> None:
    gps_data = sm[self._gps_location_service]
    map_data = sm['liveMapDataSP']

    gps_fix_age = time.monotonic() - gps_data.unixTimestampMillis * 1e-3
    if gps_fix_age > LIMIT_MAX_MAP_DATA_AGE:
      return

    speed_limit = map_data.speedLimit if map_data.speedLimitValid else 0.
    next_speed_limit = map_data.speedLimitAhead if map_data.speedLimitAheadValid else 0.

    self._calculate_map_data_limits(sm, speed_limit, next_speed_limit)

  def _calculate_map_data_limits(self, sm: messaging.SubMaster, speed_limit: float, next_speed_limit: float) -> None:
    gps_data = sm[self._gps_location_service]
    map_data = sm['liveMapDataSP']

    distance_since_fix = self.v_ego * (time.monotonic() - gps_data.unixTimestampMillis * 1e-3)
    distance_to_speed_limit_ahead = max(0., map_data.speedLimitAheadDistance - distance_since_fix)

    self.limit_solutions[SpeedLimitSource.map] = speed_limit
    self.distance_solutions[SpeedLimitSource.map] = 0.

    # FIXME-SP: this is not working as expected
    if 0. < next_speed_limit < self.v_ego:
      adapt_time = (next_speed_limit - self.v_ego) / LIMIT_ADAPT_ACC
      adapt_distance = self.v_ego * adapt_time + 0.5 * LIMIT_ADAPT_ACC * adapt_time ** 2

      if distance_to_speed_limit_ahead <= adapt_distance:
        self.limit_solutions[SpeedLimitSource.map] = next_speed_limit
        self.distance_solutions[SpeedLimitSource.map] = distance_to_speed_limit_ahead

  def _get_source_solution_according_to_policy(self) -> custom.LongitudinalPlanSP.SpeedLimit.Source:
    sources_for_policy = self._policy_to_sources_map[Policy(self.policy)]

    if Policy(self.policy) != Policy.combined:
      # They are ordered in the order of preference, so we pick the first that's non-zero
      for source in sources_for_policy:
        if self.limit_solutions[source] > 0.:
          return source
      return SpeedLimitSource.none

    sources_with_limits = [(s, limit) for s, limit in [(s, self.limit_solutions[s]) for s in sources_for_policy] if limit > 0.]
    if sources_with_limits:
      return min(sources_with_limits, key=lambda x: x[1])[0]

    return SpeedLimitSource.none

  def _resolve_limit_sources(self, sm: messaging.SubMaster) -> tuple[float, float, custom.LongitudinalPlanSP.SpeedLimit.Source]:
    """Get limit solutions from each data source"""
    self._get_from_car_state(sm)
    self._get_from_map_data(sm)
    self._get_from_vision(sm)

    source = self._get_source_solution_according_to_policy()
    speed_limit = self.limit_solutions[source] if source else 0.
    distance = self.distance_solutions[source] if source else 0.

    return speed_limit, distance, source

  def update(self, v_ego: float, sm: messaging.SubMaster) -> None:
    self.v_ego = v_ego
    self.update_params()

    self.speed_limit, self.distance, self.source = self._resolve_limit_sources(sm)
    self.speed_limit_offset = self._get_speed_limit_offset()

    self.update_speed_limit_states()

    self.frame += 1
