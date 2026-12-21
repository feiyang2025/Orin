"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""

from openpilot.cereal import log, custom

from opendbc.car import structs
from opendbc.car.hyundai.values import HyundaiFlags
from openpilot.common.params import Params
from openpilot.sunnypilot.mads.helpers import MadsSteeringModeOnBrake, read_steering_mode_param, MADS_NO_ACC_MAIN_BUTTON
from openpilot.sunnypilot.mads.state import StateMachine, GEARS_ALLOW_PAUSED_SILENT

State = custom.ModularAssistiveDrivingSystem.ModularAssistiveDrivingSystemState
ButtonType = structs.CarState.ButtonEvent.Type
EventName = log.OnroadEvent.EventName
EventNameSP = custom.OnroadEventSP.EventName
GearShifter = structs.CarState.GearShifter
SafetyModel = structs.CarParams.SafetyModel

SET_SPEED_BUTTONS = (ButtonType.accelCruise, ButtonType.resumeCruise, ButtonType.decelCruise, ButtonType.setCruise)
IGNORED_SAFETY_MODES = (SafetyModel.silent, SafetyModel.noOutput)

# sunnypilot-pc: engage lateral control as soon as the vehicle starts rolling,
# so NOA/cruise never gets a window where it announces steering but doesn't steer
MADS_AUTO_ENGAGE_SPEED = 1.5  # m/s (~5.4 km/h)

# sunnypilot-pc: MAIN_ON (cruiseState.available) is trustworthy as a deliberate
# cruise-off only on its 1->0 EDGE (drive data: main drops only at boot init,
# braked stops and the final shutdown stretch). A steady 0 (boot init etc.) is
# NOT: it only counts as a REAL "cruise off" once the EPS itself stops applying
# torque (dash LTA blue out). Below that EPS torque, sustained this many control
# frames (~0.3s), lateral disengages.
MAIN_OFF_EPS_DEAD_TORQUE = 15
MAIN_OFF_EPS_DEAD_FRAMES = 30


class ModularAssistiveDrivingSystem:
  def __init__(self, selfdrive):
    self.CP = selfdrive.CP
    self.CP_SP = selfdrive.CP_SP
    self.params = selfdrive.params

    self.enabled = False
    self.active = False
    self.available = False
    self.lateral_mismatch_counter = 0
    self.allow_always = False
    self.no_main_cruise = False
    self.selfdrive = selfdrive
    self.selfdrive.enabled_prev = False
    self.initialized_prev = False
    self.state_machine = StateMachine(self)
    self.events = self.selfdrive.events
    self.events_sp = self.selfdrive.events_sp
    self.disengage_on_accelerator = Params().get_bool("DisengageOnAccelerator")
    if self.CP.brand == "hyundai":
      if self.CP.flags & (HyundaiFlags.HAS_LDA_BUTTON | HyundaiFlags.CANFD):
        self.allow_always = True
    if self.CP.brand == "tesla":
      self.allow_always = True

    if self.CP.brand in MADS_NO_ACC_MAIN_BUTTON:
      self.no_main_cruise = True

    # read params on init
    self.enabled_toggle = self.params.get_bool("Mads")
    self.main_enabled_toggle = self.params.get_bool("MadsMainCruiseAllowed")
    self.auto_engage_lateral_toggle = self.params.get_bool("MadsAutoEngageLateral")
    self.steering_mode_on_brake = read_steering_mode_param(self.CP, self.CP_SP, self.params)
    self.unified_engagement_mode = self.params.get_bool("MadsUnifiedEngagementMode")

    # Edge-triggered gear/cruise state tracking for lateral auto-(re)engage
    self._gear_state = GearShifter.park
    self._cruise_was_available = False
    # The EPS-dead fallback only makes sense once cruise MAIN has actually been
    # available during this engagement. Auto-engage from a standstill starts
    # with cruise unavailable, and must not be cancelled just because the EPS
    # applies little torque while driving straight.
    self._main_seen_since_engage = False
    self._was_enabled = False
    self.eps_dead_frames = 0

  def read_params(self):
    self.main_enabled_toggle = self.params.get_bool("MadsMainCruiseAllowed")
    self.auto_engage_lateral_toggle = self.params.get_bool("MadsAutoEngageLateral")
    self.unified_engagement_mode = self.params.get_bool("MadsUnifiedEngagementMode")

  def pedal_pressed_non_gas_pressed(self, CS: structs.CarState) -> bool:
    # ignore `pedalPressed` events caused by gas presses
    if self.events.has(EventName.pedalPressed) and not (CS.gasPressed and not self.selfdrive.CS_prev.gasPressed and self.disengage_on_accelerator):
      return True

    return False

  def should_silent_lkas_enable(self, CS: structs.CarState) -> bool:
    if self.steering_mode_on_brake == MadsSteeringModeOnBrake.PAUSE and (CS.brakePressed or CS.regenBraking or self.pedal_pressed_non_gas_pressed(CS)):
      return False

    if self.events_sp.contains_in_list(GEARS_ALLOW_PAUSED_SILENT):
      return False

    return True

  def block_unified_engagement_mode(self) -> bool:
    # UEM disabled
    if not self.unified_engagement_mode:
      return True

    if self.enabled:
      return True

    if self.selfdrive.enabled and self.selfdrive.enabled_prev:
      return True

    return False

  def get_wrong_car_mode(self, alert_only: bool) -> None:
    if alert_only:
      if self.events.has(EventName.wrongCarMode):
        self.replace_event(EventName.wrongCarMode, EventNameSP.wrongCarModeAlertOnly)
    else:
      self.events.remove(EventName.wrongCarMode)

  def transition_paused_state(self):
    if self.state_machine.state != State.paused:
      self.events_sp.add(EventNameSP.silentLkasDisable)

  def replace_event(self, old_event: int, new_event: int):
    self.events.remove(old_event)
    self.events_sp.add(new_event)

  def data_sample(self):
    # When the safety and selfdrived do not agree on controls_allowed_lateral
    # we want to disengage sunnypilot. However the status from the panda goes through
    # another socket other than the CAN messages and one can arrive earlier than the other.
    # Therefore we allow a mismatch for two samples, then we trigger the disengagement.
    if not self.active or self.selfdrive.enabled:
      self.lateral_mismatch_counter = 0
    elif any(not ps.controlsAllowedLateral for ps in self.selfdrive.sm['pandaStates']
             if ps.safetyModel not in IGNORED_SAFETY_MODES):
      self.lateral_mismatch_counter += 1

  def update_events(self, CS: structs.CarState):
    if not self.selfdrive.enabled and self.enabled:
      if CS.standstill:
        if self.events.has(EventName.doorOpen):
          self.replace_event(EventName.doorOpen, EventNameSP.silentDoorOpen)
          self.transition_paused_state()
        if self.events.has(EventName.seatbeltNotLatched):
          self.replace_event(EventName.seatbeltNotLatched, EventNameSP.silentSeatbeltNotLatched)
          self.transition_paused_state()
      if self.events.has(EventName.wrongGear) and (CS.vEgo < 2.5 or CS.gearShifter == GearShifter.reverse):
        self.replace_event(EventName.wrongGear, EventNameSP.silentWrongGear)
        self.transition_paused_state()
      if self.events.has(EventName.reverseGear):
        self.replace_event(EventName.reverseGear, EventNameSP.silentReverseGear)
        self.transition_paused_state()
      if self.events.has(EventName.brakeHold):
        self.replace_event(EventName.brakeHold, EventNameSP.silentBrakeHold)
        self.transition_paused_state()
      if self.events.has(EventName.parkBrake):
        self.replace_event(EventName.parkBrake, EventNameSP.silentParkBrake)
        self.transition_paused_state()

      if self.steering_mode_on_brake == MadsSteeringModeOnBrake.PAUSE:
        if CS.brakePressed or CS.regenBraking or self.pedal_pressed_non_gas_pressed(CS):
          self.transition_paused_state()

      self.events.remove(EventName.preEnableStandstill)
      self.events.remove(EventName.belowEngageSpeed)
      self.events.remove(EventName.speedTooLow)
      self.events.remove(EventName.cruiseDisabled)
      self.events.remove(EventName.manualRestart)
      self.events.remove(EventName.espActive)

    selfdrive_enable_events = self.events.has(EventName.pcmEnable) or self.events.has(EventName.buttonEnable)
    set_speed_btns_enable = any(be.type in SET_SPEED_BUTTONS for be in CS.buttonEvents)

    # wrongCarMode alert only or actively block control
    self.get_wrong_car_mode(selfdrive_enable_events or set_speed_btns_enable)

    if selfdrive_enable_events:
      if self.pedal_pressed_non_gas_pressed(CS):
        self.events_sp.add(EventNameSP.pedalPressedAlertOnly)

      if self.block_unified_engagement_mode():
        self.events.remove(EventName.pcmEnable)
        self.events.remove(EventName.buttonEnable)
    else:
      # Edge-triggered gear/cruise state machine. Only act on a real state change,
      # never re-evaluate a steady state every frame. When MADS is on and the car is
      # in D (drive/sport), send a one-shot resume on a non-D->D edge or on a cruise
      # availability rising edge, so lateral control snaps back as soon as the car
      # returns to D after a park-out reverse/park manoeuvre. Decoupled from the ACC
      # main switch (MAIN_ON) which does not come up reliably on this car during
      # low-speed manoeuvring. When gear and cruise are unchanged, stay passive.
      gear_now = CS.gearShifter
      gear_drive = gear_now in (GearShifter.drive, GearShifter.sport)
      prev_drive = self._gear_state in (GearShifter.drive, GearShifter.sport)
      cruise_now = CS.cruiseState.available
      cruise_rose = cruise_now and not self._cruise_was_available

      self._gear_state = gear_now
      self._cruise_was_available = cruise_now

      if self.enabled_toggle and gear_drive and (not prev_drive or cruise_rose):
        self.events_sp.add(EventNameSP.silentLkasEnable)

      # sunnypilot-pc: engage lateral within moments of rolling instead of waiting
      # for the cruise MAIN gate (cruiseState.available) to come up. This closes
      # the boot-time gap where NOA announced a turn but nothing steered. The
      # engage trigger is the rising edge of motion, or the selfdrived becoming
      # initialized while the vehicle is already rolling (covers hot start).
      # Gated by the offroad toggle "MadsAutoEngageLateral" (Auto Engage Lateral): this
      # is an opt-in feature; without it the low-speed steer fix above still
      # resolves the return-to-center deadlock. The same toggle sets the
      # ALT_EXP_MADS_AUTO_ENGAGE_LATERAL bit so panda authorizes this lateral
      # request without an ACC MAIN / LKAS button edge (requires matching panda
      # firmware; without it the HUD lights but panda blocks steering).
      elif self.auto_engage_lateral_toggle and self.main_enabled_toggle and not self.enabled and CS.vEgo >= MADS_AUTO_ENGAGE_SPEED and \
           (self.selfdrive.CS_prev.vEgo < MADS_AUTO_ENGAGE_SPEED or
            (self.selfdrive.initialized and not self.initialized_prev)):
        self.events_sp.add(EventNameSP.silentLkasEnable)

    for be in CS.buttonEvents:
      if be.type == ButtonType.cancel:
        if not self.selfdrive.enabled and self.selfdrive.enabled_prev:
          self.events_sp.add(EventNameSP.manualLongitudinalRequired)
      if be.type == ButtonType.lkas and be.pressed and (CS.cruiseState.available or self.allow_always):
        if self.enabled:
          if self.selfdrive.enabled:
            self.events_sp.add(EventNameSP.manualSteeringRequired)
          else:
            self.events_sp.add(EventNameSP.lkasDisable)
        else:
          self.events_sp.add(EventNameSP.lkasEnable)

    if not CS.cruiseState.available and not self.no_main_cruise:
      # sunnypilot-pc: MAIN_ON can't tell "driver pressed cruise MAIN off" apart
      # from "PCM/available glitch" while the bit is STEADY, so a steady 0 must
      # be confirmed physically: EPS stops applying torque (= dash LTA blue out,
      # = EPS no longer steering). While EPS keeps applying we keep steering.
      # The 1->0 EDGE, however, is a deliberate cruise-off by the driver (drive
      # data proves main only ever drops at boot init, braked stops, and the
      # final shutdown stretch) -> exit lateral immediately.
      self.events.remove(EventName.buttonEnable)
      if self.enabled and self.selfdrive.CS_prev.cruiseState.available:
        self.events_sp.add(EventNameSP.lkasDisable)
        self.eps_dead_frames = 0
      else:
        eps_dead = abs(CS.steeringTorqueEps) < MAIN_OFF_EPS_DEAD_TORQUE
        # only judge "EPS has dropped us" while actually rolling: at a standstill
        # the EPS legitimately applies ~0 torque, so no disengage (would re-engage
        # on motion anyway, but it would churn).
        if self.enabled and self._main_seen_since_engage and eps_dead and CS.vEgo >= MADS_AUTO_ENGAGE_SPEED:
          self.eps_dead_frames += 1
          if self.eps_dead_frames >= MAIN_OFF_EPS_DEAD_FRAMES:
            self.events_sp.add(EventNameSP.lkasDisable)
        else:
          self.eps_dead_frames = 0

    if self.steering_mode_on_brake == MadsSteeringModeOnBrake.DISENGAGE:
      if self.pedal_pressed_non_gas_pressed(CS):
        if self.enabled:
          self.events_sp.add(EventNameSP.lkasDisable)
        else:
          # block lkasEnable if being sent, then send pedalPressedAlertOnly event
          if self.events_sp.contains(EventNameSP.lkasEnable):
            self.events_sp.remove(EventNameSP.lkasEnable)
            self.events_sp.add(EventNameSP.pedalPressedAlertOnly)

    if self.should_silent_lkas_enable(CS):
      if self.state_machine.state == State.paused:
        self.events_sp.add(EventNameSP.silentLkasEnable)

    if self.lateral_mismatch_counter >= 200:
      self.events_sp.add(EventNameSP.controlsMismatchLateral)

    self.events.remove(EventName.pcmDisable)
    self.events.remove(EventName.buttonCancel)
    self.events.remove(EventName.pedalPressed)
    self.events.remove(EventName.wrongCruiseMode)

  def update(self, CS: structs.CarState):
    if not self.enabled_toggle:
      return

    self.data_sample()

    self.update_events(CS)

    if not self.CP.passive and self.selfdrive.initialized:
      self.enabled, self.active = self.state_machine.update()

    # Latch whether cruise MAIN was ever available during this engagement. The
    # EPS-dead fallback must not be armed for an auto-engaged lateral that never
    # had cruise MAIN (Toyota from a standstill).
    if self.enabled and not self._was_enabled:
      self._main_seen_since_engage = CS.cruiseState.available
    elif self.enabled and CS.cruiseState.available:
      self._main_seen_since_engage = True
    self._was_enabled = self.enabled

    # Copy of previous SelfdriveD states for MADS events handling
    self.selfdrive.enabled_prev = self.selfdrive.enabled
    self.initialized_prev = self.selfdrive.initialized
