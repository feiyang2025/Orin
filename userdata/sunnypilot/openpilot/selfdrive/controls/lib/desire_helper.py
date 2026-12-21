from openpilot.cereal import log, custom
from openpilot.common.constants import CV
from openpilot.common.params import Params
from openpilot.common.realtime import DT_MDL
from openpilot.sunnypilot.common.params_memory import get_memory_params
from openpilot.sunnypilot.common.blindspot_gate import combined_blindspot, lane_change_blocked
from openpilot.sunnypilot.selfdrive.controls.lib.auto_lane_change import AutoLaneChangeController, AutoLaneChangeMode
from openpilot.sunnypilot.selfdrive.controls.lib.lane_turn_desire import LaneTurnController
from openpilot.sunnypilot.selfdrive.controls.lib.nav_lane_guidance import ABSTAIN_REASONS, NavLaneGuidance

LaneChangeState = log.LaneChangeState
LaneChangeDirection = log.LaneChangeDirection
TurnDirection = custom.ModelDataV2SP.TurnDirection

LANE_CHANGE_SPEED_MIN = 20 * CV.MPH_TO_MS
LANE_CHANGE_TIME_MAX = 10.
LANE_CHANGE_START_TIME = 0.5

# Staged notice: a live map request lights the virtual blinker at once, and
# the move only starts after the blinker has been on this long, so the driver
# always sees the intent with a visible head start before the wheel moves.
NAV_BLINKER_LEAD_S = 1.0
# Below this speed the map request neither blinks nor moves (the guidance
# module itself has a lower gate; this is the ALC-facing one).
NAV_LANE_MIN_SPEED = 2.0  # m/s
# A commanded change is committed to the lane tracker after the ALC's own
# acceptance grace (laneChangeStarting survived this long -> the model took it).
NAV_LANE_CHANGE_COMMIT_S = LANE_CHANGE_START_TIME

TURN_DESIRES = {
  TurnDirection.none: log.Desire.none,
  TurnDirection.turnLeft: log.Desire.turnLeft,
  TurnDirection.turnRight: log.Desire.turnRight,
}


def _int_param(params, key: str, default: int) -> int:
  """INT params read as python ints once registered (params_keys.h); be
  defensive against missing/corrupt values like the bridge does."""
  try:
    raw = params.get(key, return_default=True)
    return int(raw) if raw is not None else default
  except (TypeError, ValueError):
    return default


class _BlinkerOverride:
  """Wrap a carState reader with overridden left/rightBlinker.

  The navigation's virtual blinker enters the existing ALC state machine
  through exactly the same input a driver's stalk produces -- the stalk stays
  authoritative everywhere else because only these two fields are shadowed
  (capnp readers are immutable, so a wrapper beats message surgery).
  """

  __slots__ = ("_cs", "leftBlinker", "rightBlinker")

  def __init__(self, cs, left: bool, right: bool):
    self._cs = cs
    self.leftBlinker = left
    self.rightBlinker = right

  def __getattr__(self, name):
    return getattr(self._cs, name)


class DesireHelper:
  def __init__(self):
    self.params = Params()
    self.params_memory = get_memory_params()
    self.vasm_enabled = self.params.get_bool("VASMEnabled")
    self._params_check_counter = 0
    self.lane_change_state = LaneChangeState.off
    self.lane_change_direction = LaneChangeDirection.none
    self.lane_change_timer = 0.0
    self.prev_one_blinker = False
    self.desire = log.Desire.none
    self.alc = AutoLaneChangeController(self)
    self.lane_turn_controller = LaneTurnController(self)
    self.lane_turn_direction = TurnDirection.none
    self.turn_frames = 0
    self.turn_repulse = 98

    # --- navigation lane guidance (BYD TBT via bydNavInfo) --------------------
    self.nav_lane_guidance = NavLaneGuidance()
    self.nav_lane_state = self.nav_lane_guidance.state
    self.nav_lane_active = False
    self.nav_lane_direction = 0   # -1 left, 0 none, +1 right
    self.nav_lane_cross = 0
    self.nav_lane_reason = "none"
    self.nav_virtual_blinker = 0  # 0 none, 1 left, 2 right
    self.nav_blocked = False
    self.nav_block_reason = ""
    self._nav_vetoed = False
    self._nav_veto_action = -1
    self._nav_dir_last = 0
    self._nav_blinker_age = 0.0
    # A commanded change commits its lane-index shift once, after the ALC has
    # kept laneChangeStarting long enough for the model to accept it; a change
    # that ends without the guidance owning it invalidates the fix instead.
    self._nav_commit_done = False
    self._lc_nav_owned = False
    # BydNoa* INT params, re-read about once a second (see counter below).
    self.noa_guidance_enabled = True
    self.noa_prep_enabled = True
    self.noa_proof_prompt = True
    self.noa_base_prep_dist = 0
    self.noa_lane_scale_per_lane = 50

  @staticmethod
  def get_lane_change_direction(CS):
    return LaneChangeDirection.left if CS.leftBlinker else LaneChangeDirection.right

  def update(self, carstate, lateral_active, lane_change_prob, left_edge_detected=False, right_edge_detected=False,
             byd_nav=None, nav_age=float("inf"), model_v2=None):
    self.alc.update_params()
    self.lane_turn_controller.update_params()
    v_ego = carstate.vEgo
    below_lane_change_speed = v_ego < LANE_CHANGE_SPEED_MIN
    prev_lc_state = self.lane_change_state

    # Re-read the toggles about once a second at 100 Hz rather than every frame.
    self._params_check_counter += 1
    if self._params_check_counter % 100 == 0:
      self.vasm_enabled = self.params.get_bool("VASMEnabled")
      self.noa_guidance_enabled = _int_param(self.params, "BydNoaLaneGuidance", 1) != 0
      self.noa_prep_enabled = _int_param(self.params, "BydNoaLanePrep", 1) != 0
      self.noa_proof_prompt = _int_param(self.params, "BydNoaLaneProofPrompt", 1) != 0
      self.noa_base_prep_dist = _int_param(self.params, "BydNoaBasePrepDist", 0)
      self.noa_lane_scale_per_lane = _int_param(self.params, "BydNoaLaneScalePerLane", 50)

    # --- map recommended lane (BYD TBT bydNavInfo) ----------------------------
    # Only navigation on autopilot uses the map's lane guidance.  The guide
    # returns one debounced direction at a time; all the usual gates below
    # (blind spot, road edge, manual override) still decide whether the change
    # may start.
    noa_enabled = bool(self.noa_guidance_enabled) and lateral_active
    self.nav_lane_state = self.nav_lane_guidance.update(
      nav=byd_nav,
      model_v2=model_v2,
      noa_enabled=noa_enabled,
      v_ego=v_ego,
      nav_age=nav_age,
      base_prep_dist=float(self.noa_base_prep_dist),
      lane_scale_per_lane=float(self.noa_lane_scale_per_lane),
      prep_enabled=self.noa_prep_enabled,
      proof_prompt=self.noa_proof_prompt,
    )
    self.nav_lane_active = self.nav_lane_state.active
    self.nav_lane_direction = self.nav_lane_state.direction
    self.nav_lane_cross = self.nav_lane_state.lanes
    self.nav_lane_reason = self.nav_lane_state.reason

    # A driver indicating the other way outranks the map: never steer against
    # the stalk, and never leave a map request blinking on the wrong side.
    # The veto is latched for the whole manoeuvre (cleared when guideAction
    # changes or NOA is re-enabled): a waiting request would otherwise blink
    # the same side back on as soon as the stalk returns off, arguing with the
    # driver instead of taking the hint.
    manual_left = carstate.leftBlinker and not carstate.rightBlinker
    manual_right = carstate.rightBlinker and not carstate.leftBlinker
    if not noa_enabled:
      self._nav_vetoed = False
    nav_action_now = int(getattr(byd_nav, "guideAction", -1)) if byd_nav is not None else -1
    if self._nav_vetoed and byd_nav is not None and nav_action_now != self._nav_veto_action:
      self._nav_vetoed = False  # a new manoeuvre, a new decision
    if (self.nav_lane_direction > 0 and manual_left) or (self.nav_lane_direction < 0 and manual_right):
      self._nav_vetoed = True
      self._nav_veto_action = nav_action_now
    # The veto outranks the request pipeline's own stage (settle, debounce,
    # waiting for the lane to appear, ...): for this manoeuvre nothing is asked
    # for because the driver said no.  Facts about the road or the car itself
    # stay the reported explanation -- including the guide's own abstain
    # verdicts, renaming those "driver_veto" would hide why nothing moves.
    if self._nav_vetoed and self.nav_lane_reason not in ("disabled", "no_maneuver", "slow",
                                                         "too_close", *ABSTAIN_REASONS):
      self.nav_lane_active = False
      self.nav_lane_direction = 0
      self.nav_lane_reason = "driver_veto"

    # Staged notice bookkeeping (see NAV_BLINKER_LEAD_S): the virtual blinker
    # lights as soon as the request is live, and the *move* additionally waits
    # for the blinker to have been on this long, so the driver always sees the
    # intent with a head start before the wheel moves.
    if self._nav_dir_last != self.nav_lane_direction:
      self._nav_blinker_age = 0.0
      self._nav_dir_last = self.nav_lane_direction

    # The request becomes a virtual blinker only with lateral control active
    # (blinking on a car the driver is steering would be an unexplained
    # signal), and not when the driver already has the stalk on the same side
    # -- that manual blinker IS the signal, adding the virtual one on top makes
    # the state machine see one continuous request and stacks a second change
    # onto the driver's.
    self.nav_virtual_blinker = 0
    nav_request = self.nav_lane_active and self.nav_lane_direction != 0
    if (nav_request and lateral_active and v_ego >= NAV_LANE_MIN_SPEED and
            not ((self.nav_lane_direction < 0 and manual_left) or
                 (self.nav_lane_direction > 0 and manual_right))):
      self.nav_virtual_blinker = 2 if self.nav_lane_direction > 0 else 1
      self._nav_blinker_age += DT_MDL
    else:
      self._nav_blinker_age = 0.0

    blinker_left = manual_left or self.nav_virtual_blinker == 1
    blinker_right = manual_right or self.nav_virtual_blinker == 2
    one_blinker = blinker_left != blinker_right
    effective_carstate = _BlinkerOverride(carstate, blinker_left, blinker_right) if (
      blinker_left != manual_left or blinker_right != manual_right) else carstate

    # OEM blindspot sensors and the vision V-ASM are unioned: either one
    # reporting occupancy holds the lane change off.
    left_blindspot, right_blindspot = combined_blindspot(
      carstate, vasm_enabled=self.vasm_enabled, params_memory=self.params_memory)

    # Lane turn controller update
    self.lane_turn_controller.update_lane_turn(blindspot_left=left_blindspot, blindspot_right=right_blindspot,
                                               left_blinker=blinker_left, right_blinker=blinker_right, v_ego=v_ego)
    self.lane_turn_direction = self.lane_turn_controller.get_turn_direction()

    if not lateral_active or self.lane_change_timer > LANE_CHANGE_TIME_MAX or self.alc.lane_change_set_timer == AutoLaneChangeMode.OFF:
      self.lane_change_state = LaneChangeState.off
      self.lane_change_direction = LaneChangeDirection.none
      self.lane_change_timer = 0.0
    else:
      if self.lane_change_state == LaneChangeState.off and one_blinker and not self.prev_one_blinker and not below_lane_change_speed:
        self.lane_change_state = LaneChangeState.preLaneChange
        self.lane_change_timer = 0.0
        # Initialize lane change direction to prevent UI alert flicker
        self.lane_change_direction = self.get_lane_change_direction(effective_carstate)

      elif self.lane_change_state == LaneChangeState.preLaneChange:
        # Update lane change direction
        self.lane_change_direction = self.get_lane_change_direction(effective_carstate)

        torque_applied = effective_carstate.steeringPressed and \
                         ((effective_carstate.steeringTorque > 0 and self.lane_change_direction == LaneChangeDirection.left) or
                          (effective_carstate.steeringTorque < 0 and self.lane_change_direction == LaneChangeDirection.right))
        # Torque *against* a map request is the driver disagreeing, not
        # assisting: latch the same veto a contrary stalk would produce.
        anti_torque = effective_carstate.steeringPressed and \
                      ((effective_carstate.steeringTorque < 0 and self.lane_change_direction == LaneChangeDirection.left) or
                       (effective_carstate.steeringTorque > 0 and self.lane_change_direction == LaneChangeDirection.right))
        if anti_torque and nav_request:
          self._nav_vetoed = True
          self._nav_veto_action = nav_action_now

        blindspot_detected = lane_change_blocked(self.lane_change_direction, left_blindspot, right_blindspot)

        edge_detected = ((left_edge_detected and self.lane_change_direction == LaneChangeDirection.left) or
                         (right_edge_detected and self.lane_change_direction == LaneChangeDirection.right))

        self.alc.update_lane_change(blindspot_detected, edge_detected, effective_carstate.brakePressed, torque_applied)

        # A map request behaves like a driver nudge: it does not have to wait
        # out the ALC start timer (that gate exists for stalk taps), but it
        # does wait for its own virtual blinker to have been on for
        # NAV_BLINKER_LEAD_S, and every blocking condition (blind spot, edge,
        # brake latch, timer OFF) still applies.  An explicit "OFF" setting
        # above disables everything including nav requests.
        nav_bypass = nav_request and self._nav_blinker_age >= NAV_BLINKER_LEAD_S and \
            self.alc.lane_change_set_timer == AutoLaneChangeMode.NUDGE and \
            not self.alc.prev_brake_pressed
        if not one_blinker or below_lane_change_speed:
          self.lane_change_state = LaneChangeState.off
          self.lane_change_direction = LaneChangeDirection.none
          self.lane_change_timer = 0.0
          self._nav_commit_done = False
        elif (torque_applied or nav_bypass or self.alc.auto_lane_change_allowed) and not self.alc.lane_change_blocked:
          self.lane_change_state = LaneChangeState.laneChangeStarting
          self.lane_change_timer = 0.0
          self._nav_commit_done = False
          self._lc_nav_owned = nav_request

      elif self.lane_change_state == LaneChangeState.laneChangeStarting:
        self.lane_change_timer += DT_MDL

        # A change we commanded counts as executed once it survives the same
        # acceptance grace the ALC itself waits for: the model has taken the
        # lane change by then, so shift the tracked lane index *once*.  Waiting
        # in laneChangeStarting must not shift every frame.
        if not self._nav_commit_done and self.lane_change_timer >= NAV_LANE_CHANGE_COMMIT_S:
          direction = (-1 if self.lane_change_direction == LaneChangeDirection.left else
                       1 if self.lane_change_direction == LaneChangeDirection.right else 0)
          if direction != 0:
            self.nav_lane_guidance.commit_lane_change(direction)
          self._nav_commit_done = True

        if lane_change_prob < 0.02 and self.lane_change_timer >= LANE_CHANGE_START_TIME:
          self.lane_change_timer = 0.0
          if one_blinker:
            self.lane_change_state = LaneChangeState.preLaneChange
            self.lane_change_direction = self.get_lane_change_direction(effective_carstate)
          else:
            self.lane_change_state = LaneChangeState.off
            self.lane_change_direction = LaneChangeDirection.none

    # Every finished change ends the manoeuvre for the guide: the settle hold
    # (one lane at a time, then re-read camera and gates before the next ask)
    # is armed here, and a change the guidance did *not* command -- driver
    # stalk, lateral dropped mid-change -- also loses the absolute lane fix,
    # because incrementing the index through an unobserved merge is how the
    # next request gets aimed at a wrong lane.
    if prev_lc_state != LaneChangeState.off and self.lane_change_state == LaneChangeState.off:
      self.nav_lane_guidance.lane_change_settled()
      if not self._lc_nav_owned:
        self.nav_lane_guidance.invalidate_position()
      self._lc_nav_owned = False

    # Which gate held a live map request off this frame (published for the UI /
    # debugging; the guidance already refused before the ALC saw a request).
    if self.nav_lane_active and self.alc.lane_change_blocked:
      self.nav_blocked = True
      direction_left = self.nav_lane_direction < 0
      side_blindspot = left_blindspot if direction_left else right_blindspot
      self.nav_block_reason = "bsm" if side_blindspot else "edge"
    else:
      self.nav_blocked = False
      self.nav_block_reason = ""

    self.prev_one_blinker = one_blinker and lateral_active

    if self.lane_turn_direction != TurnDirection.none:
      self.turn_frames += 1
      self.desire = TURN_DESIRES[self.lane_turn_direction] if self.turn_frames % self.turn_repulse else log.Desire.none
    else:
      self.turn_frames = 0
      self.desire = log.Desire.none
      if self.lane_change_state == LaneChangeState.laneChangeStarting:
        if self.lane_change_direction == LaneChangeDirection.left:
          self.desire = log.Desire.laneChangeLeft
        elif self.lane_change_direction == LaneChangeDirection.right:
          self.desire = log.Desire.laneChangeRight

    self.alc.update_state()

  def fill_noa_lane_status(self, msg) -> None:
    """Project the guidance decision state onto a NoaLaneStatus builder."""
    st = self.nav_lane_state
    msg.active = bool(self.nav_lane_active)
    msg.direction = int(self.nav_lane_direction)
    msg.lanesToCross = int(self.nav_lane_cross)
    msg.egoLane = int(st.current_lane)
    msg.targetLane = int(st.target_lane)
    pos = self.nav_lane_guidance.position
    msg.laneCount = int(pos.count) if pos is not None else 0
    msg.confidence = float(st.confidence)
    msg.reason = str(self.nav_lane_reason)
    msg.virtualBlinker = int(self.nav_virtual_blinker)
    msg.atcType = ""  # phone-ATC concept, unused with the in-vehicle TBT source
    msg.blocked = bool(self.nav_blocked)
    msg.blockReason = str(self.nav_block_reason)
    msg.routeSide = int(self.nav_lane_guidance.route_side)
