"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

DesireHelper integration tests for the NOA lane guidance: a map request has
to travel the whole pipeline (guidance -> virtual blinker -> ALC state machine
-> desire), obey the staged notice, commit its lane index exactly once, and
stay under the driver's thumb at every gate.  The guidance module's wall clock
is swapped for a fake one so the debounce/settle windows advance per frame.
"""
import pytest

from openpilot.cereal import custom
from openpilot.common.realtime import DT_MDL
from openpilot.common.test import OpenpilotTestCase
from openpilot.cereal import log
from openpilot.selfdrive.controls.lib.desire_helper import DesireHelper, LaneChangeState, LaneChangeDirection
import openpilot.sunnypilot.selfdrive.controls.lib.nav_lane_guidance as nlg
from openpilot.sunnypilot.selfdrive.controls.lib.tests.test_nav_lane_guidance import (
  FakeModel, FakeNav, TURN_RIGHT, CITY_ROAD)


class FakeTime:
  """Stand-in for the ``time`` module inside nav_lane_guidance."""

  def __init__(self, start: float = 1000.0):
    self.t = start

  def monotonic(self) -> float:
    return self.t


class FakeCarState:
  __slots__ = ("vEgo", "leftBlinker", "rightBlinker", "steeringPressed", "steeringTorque",
               "brakePressed", "leftBlindspot", "rightBlindspot")

  def __init__(self, **kw):
    self.vEgo = 20.0
    self.leftBlinker = False
    self.rightBlinker = False
    self.steeringPressed = False
    self.steeringTorque = 0
    self.brakePressed = False
    self.leftBlindspot = False
    self.rightBlindspot = False
    for k, v in kw.items():
      setattr(self, k, v)


def city_right_nav():
  # no lane list, ordinary city road, guide says right: the guidance executes
  # on the camera's word after its debounce (see the guidance unit tests)
  return FakeNav(numberOfLanes=0, laneActions=[], highlightLane=[],
                 guideAction=TURN_RIGHT, distanceToNextGuidance=60.0, roadClass=CITY_ROAD)


class NavPipelineBase(OpenpilotTestCase):
  def setup_method(self):
    self.clock = FakeTime()
    self._mp = pytest.MonkeyPatch()
    self._mp.setattr(nlg, "time", self.clock)
    self.DH = DesireHelper()
    self.cs = FakeCarState()
    self.nav = city_right_nav()
    self.model = FakeModel()

  def teardown_method(self):
    self._mp.undo()

  def step(self, n=1, lateral=True, prob=0.0, nav=None, model=None):
    for _ in range(n):
      self.clock.t += DT_MDL
      self.DH.update(self.cs, lateral, prob, False, False,
                     byd_nav=self.nav if nav is None else nav, nav_age=0.1,
                     model_v2=self.model if model is None else model)


class TestNavRequestPipeline(NavPipelineBase):
  def run_until(self, predicate, frames=40, **kw):
    for _ in range(frames):
      self.step(1, **kw)
      if predicate(self.DH):
        return True
    return False

  def test_blinker_before_move_then_starting(self):
    DH = self.DH
    first_active = first_start = None
    blinker_held = True
    for k in range(1, 80):
      self.step(1)
      if first_active is None and DH.nav_lane_active:
        first_active = k
      if first_active is not None and first_start is None:
        # from the request onwards the blinker must stay lit until the move
        blinker_held &= DH.nav_virtual_blinker == 2
      if first_start is None and DH.lane_change_state == LaneChangeState.laneChangeStarting:
        first_start = k
        break
    assert first_active is not None and first_start is not None
    assert blinker_held, "virtual blinker must be lit for the whole approach"
    # the staged notice: blinker leads the move by at least NAV_BLINKER_LEAD_S
    assert (first_start - first_active) * DT_MDL >= 0.95
    assert DH.lane_change_direction == LaneChangeDirection.right
    assert DH.desire == log.Desire.laneChangeRight

  def test_no_lateral_no_blinker(self):
    self.step(40, lateral=False)
    assert self.DH.nav_virtual_blinker == 0
    assert self.DH.lane_change_state == LaneChangeState.off

  def test_blindspot_holds_and_reports(self):
    self.cs.rightBlindspot = True
    self.step(40)  # past debounce and blinker lead
    assert self.DH.nav_virtual_blinker == 2
    assert self.DH.lane_change_state == LaneChangeState.preLaneChange, "BSM failed to hold"
    assert self.DH.nav_blocked and self.DH.nav_block_reason == "bsm"
    self.cs.rightBlindspot = False
    self.step(2)
    assert self.DH.lane_change_state == LaneChangeState.laneChangeStarting

  def test_anti_torque_and_stalk_veto_latch(self):
    self.step(10)  # active request, blinking
    assert self.DH.nav_virtual_blinker == 2
    self.cs.steeringPressed = True
    self.cs.steeringTorque = 5.0  # driver fights the right change (left torque)
    self.step(2)
    assert self.DH.nav_virtual_blinker == 0
    assert self.DH.nav_lane_reason == "driver_veto"
    assert self.DH.lane_change_state != LaneChangeState.laneChangeStarting
    # letting go must not resurrect the request for this manoeuvre
    self.cs.steeringPressed = False
    self.cs.steeringTorque = 0
    self.step(30)
    assert self.DH.nav_virtual_blinker == 0 and self.DH.nav_lane_reason == "driver_veto"
    # a new manoeuvre (guideAction changes) earns a fresh decision
    self.nav = FakeNav(numberOfLanes=0, guideAction=8, distanceToNextGuidance=60.0, roadClass=CITY_ROAD)
    self.step(10)
    assert self.DH.nav_lane_reason != "driver_veto"

  def test_stalk_same_side_is_not_a_veto(self):
    # the driver indicating the same way agrees with the map: no veto, and the
    # manual blinker alone drives the state machine (no stacking)
    self.cs.rightBlinker = True
    self.step(10)
    assert self.DH.nav_lane_reason != "driver_veto"
    assert self.DH.nav_virtual_blinker == 0, "virtual blinker must not stack on the driver's"
    assert self.DH.lane_change_state in (LaneChangeState.preLaneChange, LaneChangeState.laneChangeStarting)

  def test_commit_once_then_settle(self):
    DH = self.DH
    commits = []
    orig = DH.nav_lane_guidance.commit_lane_change
    DH.nav_lane_guidance.commit_lane_change = lambda d, now=None: (commits.append(d), orig(d, now=now))
    assert self.run_until(lambda d: d.lane_change_state == LaneChangeState.laneChangeStarting, frames=80)
    self.step(14, prob=1.0)  # past the 0.5 s commit grace, model keeps accepting
    assert commits == [1], f"expected exactly one right commit, got {commits}"
    # the settle hold suppresses the request -> virtual blinker off -> ending
    self.step(4, prob=1.0)
    assert DH.nav_lane_reason == "settle"
    assert DH.nav_virtual_blinker == 0
    self.step(20, prob=0.0)
    assert DH.lane_change_state == LaneChangeState.off
    # and nothing restarts while the settle window is open
    self.step(10, prob=0.0)
    assert DH.nav_lane_reason == "settle" and not DH.nav_lane_active

  def test_fill_noa_lane_status(self):
    assert self.run_until(lambda d: d.nav_lane_active and d.nav_virtual_blinker != 0, frames=30)
    msg = custom.NoaLaneStatus.new_message()
    self.DH.fill_noa_lane_status(msg)
    assert msg.active is True
    assert msg.direction == 1
    assert msg.virtualBlinker == 2
    assert msg.reason != ""
    assert msg.blocked is False
    assert msg.routeSide == 1


class TestGuidanceDisabled(NavPipelineBase):
  def test_master_switch_off_stops_everything(self):
    self.DH.noa_guidance_enabled = False
    self.step(50)
    assert self.DH.nav_lane_reason == "disabled"
    assert self.DH.nav_virtual_blinker == 0
    assert self.DH.lane_change_state == LaneChangeState.off
