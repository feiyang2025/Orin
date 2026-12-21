"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""

from unittest.mock import MagicMock

from openpilot.cereal import custom, log
from openpilot.sunnypilot.mads.helpers import MadsSteeringModeOnBrake, set_alternative_experience
from openpilot.sunnypilot.mads.mads import ModularAssistiveDrivingSystem, MADS_AUTO_ENGAGE_SPEED, MAIN_OFF_EPS_DEAD_FRAMES
from openpilot.sunnypilot.mads.state import StateMachine
from openpilot.selfdrive.selfdrived.events import Events
from openpilot.sunnypilot.selfdrive.selfdrived.events import EventsSP

from opendbc.car import structs
from opendbc.safety import ALTERNATIVE_EXPERIENCE

State = custom.ModularAssistiveDrivingSystem.ModularAssistiveDrivingSystemState
EventName = log.OnroadEvent.EventName
EventNameSP = custom.OnroadEventSP.EventName
GearShifter = structs.CarState.GearShifter


def make_mads() -> ModularAssistiveDrivingSystem:
  """Build the MADS object without running __init__ (no Params / selfdrived)."""
  mads = object.__new__(ModularAssistiveDrivingSystem)

  mads.enabled = True
  mads.active = True
  mads.available = True
  mads.enabled_toggle = True
  mads.main_enabled_toggle = True
  mads.auto_engage_lateral_toggle = True
  mads.unified_engagement_mode = True
  mads.steering_mode_on_brake = MadsSteeringModeOnBrake.REMAIN_ACTIVE
  mads.no_main_cruise = False
  mads.allow_always = False
  mads.disengage_on_accelerator = False
  mads.eps_dead_frames = 0
  mads._main_seen_since_engage = False
  mads._was_enabled = True
  mads._gear_state = GearShifter.drive
  mads._cruise_was_available = False
  mads.lateral_mismatch_counter = 0

  mads.selfdrive = MagicMock()
  mads.selfdrive.enabled = False
  mads.selfdrive.enabled_prev = False
  mads.selfdrive.initialized = True
  mads.selfdrive.CS_prev = structs.CarState.new_message()
  mads.selfdrive.CS_prev.vEgo = MADS_AUTO_ENGAGE_SPEED
  mads.selfdrive.CS_prev.cruiseState.available = False

  mads.events = Events()
  mads.events_sp = EventsSP()
  mads.state_machine = MagicMock(spec=StateMachine)
  mads.state_machine.state = State.enabled

  return mads


def make_cs(cruise_available: bool, eps_torque: float = 0.0) -> structs.CarState:
  cs = structs.CarState.new_message()
  cs.vEgo = MADS_AUTO_ENGAGE_SPEED
  cs.steeringTorqueEps = eps_torque
  cs.gearShifter = GearShifter.drive
  cs.cruiseState.available = cruise_available
  cs.buttonEvents = []
  return cs


def test_eps_dead_fallback_ignored_without_cruise_main():
  """Auto-engaged lateral starting without cruise must not be dropped by the EPS heuristic."""
  mads = make_mads()
  cs = make_cs(cruise_available=False, eps_torque=0.0)

  for _ in range(MAIN_OFF_EPS_DEAD_FRAMES + 5):
    mads.update_events(cs)

  assert not mads.events_sp.has(EventNameSP.lkasDisable)


def test_eps_dead_fallback_armed_after_cruise_main_seen():
  """Once cruise MAIN has been available during the engagement, the heuristic still works."""
  mads = make_mads()
  mads._main_seen_since_engage = True
  cs = make_cs(cruise_available=False, eps_torque=0.0)

  for _ in range(MAIN_OFF_EPS_DEAD_FRAMES + 5):
    mads.update_events(cs)

  assert mads.events_sp.has(EventNameSP.lkasDisable)


def test_eps_dead_fallback_not_armed_while_eps_active():
  mads = make_mads()
  mads._main_seen_since_engage = True
  cs = make_cs(cruise_available=False, eps_torque=100.0)

  for _ in range(MAIN_OFF_EPS_DEAD_FRAMES + 5):
    mads.update_events(cs)

  assert not mads.events_sp.has(EventNameSP.lkasDisable)


def test_main_seen_latch_set_on_update():
  mads = make_mads()
  mads.enabled = False
  mads._was_enabled = False
  mads._main_seen_since_engage = False
  mads.update_events = MagicMock()
  mads.data_sample = MagicMock()
  mads.state_machine.update.return_value = (True, True)
  mads.selfdrive.enabled = False
  mads.CP = MagicMock()
  mads.CP.passive = False

  # Engaged while cruise MAIN is unavailable -> fallback stays disarmed
  cs = make_cs(cruise_available=False)
  mads.update(cs)
  assert mads.enabled
  assert not mads._main_seen_since_engage

  # Cruise MAIN shows up during the engagement -> latch arms
  cs = make_cs(cruise_available=True)
  mads.update(cs)
  assert mads._main_seen_since_engage


def test_auto_engage_alt_exp_bit_matches_toggle():
  cp = structs.CarParams()
  cp_sp = structs.CarParamsSP()

  params = MagicMock()
  params.get.return_value = MadsSteeringModeOnBrake.REMAIN_ACTIVE
  params.get_bool.side_effect = lambda key: key in ("Mads", "MadsAutoEngageLateral")

  set_alternative_experience(cp, cp_sp, params)
  assert cp.alternativeExperience & ALTERNATIVE_EXPERIENCE.ENABLE_MADS
  assert cp.alternativeExperience & ALTERNATIVE_EXPERIENCE.MADS_AUTO_ENGAGE_LATERAL

  cp.alternativeExperience = 0
  params.get_bool.side_effect = lambda key: key == "Mads"
  set_alternative_experience(cp, cp_sp, params)
  assert cp.alternativeExperience & ALTERNATIVE_EXPERIENCE.ENABLE_MADS
  assert not cp.alternativeExperience & ALTERNATIVE_EXPERIENCE.MADS_AUTO_ENGAGE_LATERAL
