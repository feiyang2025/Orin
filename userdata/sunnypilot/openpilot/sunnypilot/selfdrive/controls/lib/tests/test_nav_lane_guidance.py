"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

Scenario tests for the BYD-TBT port of the NOA recommended-lane guidance.
The fakes below mirror the two wire inputs: ``bydNavInfo`` (2 Hz TBT summary)
and ``modelV2`` (4 lane lines, 2 road edges).  Every test drives ``update()``
with an explicit monotonic ``now`` so the time-based gates (debounce, window,
settle, cooldown) are exercised deterministically.
"""
import pytest

from openpilot.sunnypilot.selfdrive.controls.lib.nav_lane_guidance import (
  ABSTAIN_REASONS, DIR_BUS, DIR_LEFT, DIR_RIGHT, DIR_STRAIGHT, NavLaneGuidance, byd_lane_info,
  guide_action_dir_bits, lane_action_dir_bits)

# tbt GuideActionEnum values used by the scenarios
GO_STRAIGHT, TURN_LEFT, TURN_RIGHT, UTURN = 8, 1, 2, 7
# tbt LaneActionEnum values
AHEAD, LEFT, RIGHT, AHEAD_LEFT, BUS, NULL = 0, 1, 3, 2, 21, 255
# tbt RoadClassEnum values
FREEWAY, CITY_ROAD, ROAD_NULL = 0, 9, 255


class _Line:
  __slots__ = ("y",)

  def __init__(self, y: float):
    self.y = [y] * 4


class FakeModel:
  """modelV2 lane geometry: boundaries at +/- of the ego lane, far lines and
  road edges configurable per side (None -> invisible)."""

  def __init__(self, left_y=-1.8, right_y=1.8, far_left_y=-4.2, far_right_y=4.2,
               probs=(1.0, 1.0, 1.0, 1.0), edge_left_y=None, edge_right_y=None, edge_std=0.4):
    lines = [_Line(far_left_y), _Line(left_y), _Line(right_y), _Line(far_right_y)]
    edges = [_Line(edge_left_y if edge_left_y is not None else -10.0),
             _Line(edge_right_y if edge_right_y is not None else 10.0)]
    self.laneLines = lines
    self.laneLineProbs = list(probs)
    self.roadEdges = edges
    self.roadEdgeStds = [edge_std, edge_std]


class FakeNav:
  """bydNavInfo reader stand-in (plain attributes, same names as capnp)."""

  def __init__(self, numberOfLanes=0, laneActions=(), highlightLane=(), guideAction=GO_STRAIGHT,
               distanceToNextGuidance=200.0, roadClass=FREEWAY, valid=True):
    self.valid = valid
    self.guideAction = guideAction
    self.distanceToNextGuidance = distanceToNextGuidance
    self.roadClass = roadClass
    self.numberOfLanes = numberOfLanes
    self.laneActions = list(laneActions)
    self.highlightLane = list(highlightLane)



class TestEnumMaps:
  def test_lane_action_bits(self):
    assert lane_action_dir_bits(AHEAD) == DIR_STRAIGHT
    assert lane_action_dir_bits(AHEAD_LEFT) == (DIR_STRAIGHT | DIR_LEFT)
    assert lane_action_dir_bits(NULL) == 0          # unknown: never a veto
    assert lane_action_dir_bits(BUS) == DIR_BUS     # restricted, not a direction

  def test_guide_action_bits(self):
    assert guide_action_dir_bits(TURN_LEFT) == DIR_LEFT
    assert guide_action_dir_bits(TURN_RIGHT) == DIR_RIGHT
    assert guide_action_dir_bits(GO_STRAIGHT) == 0  # does not name a side
    assert guide_action_dir_bits(UTURN) == (DIR_LEFT | 8)

  def test_byd_lane_info_alignment(self):
    nav = FakeNav(numberOfLanes=3, laneActions=[AHEAD, LEFT, RIGHT], highlightLane=[False, True, False])
    lanes = byd_lane_info(nav)
    assert [l["index"] for l in lanes] == [0, 1, 2]
    assert lanes[1]["availDirs"] == DIR_LEFT
    assert lanes[1]["recommended"] is True


class TestBasicGating:
  def setup_method(self):
    self.g = NavLaneGuidance()

  def _update(self, nav, model, now, v=25.0, noa=True, age=0.5):
    return self.g.update(nav=nav, model_v2=model, noa_enabled=noa, v_ego=v, nav_age=age, now=now)

  def test_disabled_without_noa(self):
    st = self._update(FakeNav(), FakeModel(), now=1.0, noa=False)
    assert st.reason == "disabled" and not st.active

  def test_no_maneuver_without_distance(self):
    # a decided sideways intent but no junction ahead: a lane list on its own
    # is not a reason to move.
    nav = FakeNav(numberOfLanes=3, laneActions=[LEFT, AHEAD, AHEAD], highlightLane=[True, False, False],
                  guideAction=TURN_LEFT, distanceToNextGuidance=0.0)
    model = FakeModel(probs=(1.0, 1.0, 1.0, 0.0))  # 2 of 3 lanes visible -> window (1,2), prep left
    st = self._update(nav, model, now=1.0)
    assert not st.active and st.reason == "no_maneuver"

  def test_stale_list_still_preps_left(self):
    # list too old to anchor, left manoeuvre: preparation is allowed (a left
    # step can never be the 应急车道), the stale verdict only leaves the name.
    nav = FakeNav(numberOfLanes=3, laneActions=[LEFT, AHEAD, AHEAD], highlightLane=[True, False, False],
                  guideAction=TURN_LEFT, distanceToNextGuidance=100.0)
    model = FakeModel(probs=(1.0, 1.0, 1.0, 0.0))
    st = self._update(nav, model, now=1.0, age=30.0)
    assert not st.active and st.reason == "debounce"
    st = self._update(nav, model, now=1.6, age=30.0)
    assert st.active and st.direction == -1 and st.reason == "prep"

  def test_no_list_is_reported_stale(self):
    st = self._update(FakeNav(guideAction=GO_STRAIGHT), FakeModel(), now=1.0)
    assert st.reason == "stale"

  def test_in_lane(self):
    # 2 lanes, recommendation on the right one, ego anchored right by the road edge.
    nav = FakeNav(numberOfLanes=2, laneActions=[AHEAD, RIGHT], highlightLane=[False, True],
                  guideAction=TURN_RIGHT, distanceToNextGuidance=100.0)
    model = FakeModel(edge_right_y=2.0)
    st = self._update(nav, model, now=1.0)
    assert st.reason == "in_lane"
    assert not st.active and st.current_lane == 1

  def test_debounce_then_active(self):
    nav = FakeNav(numberOfLanes=2, laneActions=[LEFT, AHEAD], highlightLane=[True, False],
                  guideAction=TURN_LEFT, distanceToNextGuidance=100.0)
    model = FakeModel()  # ego index ambiguous; prep path (left side open) decides
    t0 = 1.0
    st = self._update(nav, model, now=t0)
    assert not st.active
    st = self._update(nav, model, now=t0 + 0.2)
    assert not st.active and st.reason == "debounce"
    st = self._update(nav, model, now=t0 + 0.5)
    assert st.active and st.direction == -1

  def test_too_far_outside_window(self):
    # 25 m/s, one crossing on a highway: budget = 25*6 + 20 = 170 m.
    nav = FakeNav(numberOfLanes=2, laneActions=[LEFT, AHEAD], highlightLane=[True, False],
                  guideAction=TURN_LEFT, distanceToNextGuidance=500.0)
    st = self._update(nav, FakeModel(), now=1.0)
    assert st.reason == "too_far"

  def test_too_close(self):
    nav = FakeNav(numberOfLanes=2, laneActions=[LEFT, AHEAD], highlightLane=[True, False],
                  guideAction=TURN_LEFT, distanceToNextGuidance=5.0)
    st = self._update(nav, FakeModel(), now=1.0)
    assert st.reason == "too_close"


class TestOneLaneAtATime:
  """变道预备/沉降: commit shifts the fix, then nothing is requested for the
  settle window, and a reversal additionally waits for the cooldown."""

  def setup_method(self):
    self.g = NavLaneGuidance()

  def _nav(self, guide=TURN_RIGHT, dist=100.0):
    return FakeNav(numberOfLanes=3, laneActions=[AHEAD, AHEAD, RIGHT], highlightLane=[False, False, True],
                   guideAction=guide, distanceToNextGuidance=dist)

  def test_three_lane_pull_still_requests_one(self):
    # ego anchored leftmost, target is index 2 -> two lanes to cross, but the
    # request carries direction only; lanes is the display/budget number.
    g = self.g
    nav = self._nav()
    model = FakeModel(edge_left_y=-2.0)  # edge at ego lane -> ego index 0
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert not st.active  # first frame debounces
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=2.0)
    assert st.active and st.direction == 1 and st.lanes == 2
    g.commit_lane_change(1, now=2.01)
    # settle hold: nothing requested for 2 s
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=3.0)
    assert not st.active and st.reason == "settle"
    # after settle the estimator has moved to index 1, a single new crossing
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=4.2)
    assert not st.active and st.reason == "debounce"
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=5.0)
    assert st.active and st.direction == 1 and st.lanes == 1

  def test_reversal_held_after_a_change(self):
    # After a commanded change the guide holds *everything* for the settle
    # window, so an immediate reversal cannot happen whichever gate names it;
    # once the pause is over the opposite side is allowed again.
    g = self.g
    nav_r = self._nav(guide=TURN_RIGHT)
    model = FakeModel(edge_left_y=-2.0)  # anchors ego to index 0 for the right pull
    g.update(nav=nav_r, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    st = g.update(nav=nav_r, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=2.0)
    assert st.active and st.direction == 1
    g.commit_lane_change(1, now=2.0)
    # after the change there is no kerb beside us any more (we moved away from
    # the edge), otherwise the honest left answer would be "edge", not a hold
    model2 = FakeModel()
    nav_l = FakeNav(numberOfLanes=3, laneActions=[LEFT, AHEAD, AHEAD], highlightLane=[True, False, False],
                    guideAction=TURN_LEFT, distanceToNextGuidance=100.0)
    for t in (2.4, 3.0, 3.6):
      st = g.update(nav=nav_l, model_v2=model2, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=t)
      assert not st.active and st.direction == 0, f"reversal at +{t - 2.0:.1f}s was not held"
      assert st.reason in ("settle", "cooldown")
    st = g.update(nav=nav_l, model_v2=model2, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=4.1)
    assert not st.active and st.reason == "debounce"
    st = g.update(nav=nav_l, model_v2=model2, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=4.7)
    assert st.active and st.direction == -1


class TestCameraVetoes:
  def setup_method(self):
    self.g = NavLaneGuidance()

  def test_unseen_lane_blocks_step(self):
    # ego provably leftmost (edge at our left boundary), the route wants the
    # right lane, but the camera has never shown a lane on the right -> the
    # map may name a lane that is not there yet: wait, do not step.
    nav = FakeNav(numberOfLanes=2, laneActions=[AHEAD, RIGHT], highlightLane=[False, True],
                  guideAction=TURN_RIGHT, distanceToNextGuidance=100.0)
    model = FakeModel(edge_left_y=-2.0, probs=(0.0, 1.0, 1.0, 0.0))  # no far-right line
    st = self.g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert not st.active and st.reason == "debounce"
    st = self.g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.6)
    assert not st.active and st.reason == "no_lane"

  def test_side_gates_read_the_camera(self):
    # The two camera gates the requests are checked against, verified directly:
    # an open lane is seen and not blocked, a kerb at our own boundary is
    # blocked and unseen, a strip narrower than a lane is neither a lane nor
    # unknown.
    open_right = FakeModel()
    assert NavLaneGuidance._side_open(open_right, 1) and not NavLaneGuidance._side_blocked(open_right, 1)
    kerb = FakeModel(edge_right_y=2.0)
    assert NavLaneGuidance._side_blocked(kerb, 1) and not NavLaneGuidance._side_open(kerb, 1)
    narrow = FakeModel(far_right_y=2.8)  # 1.0 m strip, MIN_LANE_GAP is 2.4
    assert NavLaneGuidance._side_blocked(narrow, 1) and not NavLaneGuidance._side_open(narrow, 1)
    open_left = FakeModel()
    assert NavLaneGuidance._side_open(open_left, -1) and not NavLaneGuidance._side_blocked(open_left, -1)
    kerb_left = FakeModel(edge_left_y=-2.0)
    assert NavLaneGuidance._side_blocked(kerb_left, -1)

  def test_edge_veto_survives_one_flicker_frame(self):
    # Positive wall evidence is latched (EDGE_VETO_HOLD_S): a single frame that
    # happens to read the outer line as open must not re-arm the step.
    g = NavLaneGuidance()
    kerb = FakeModel(edge_right_y=2.0)
    assert g.side_blocked(1, kerb)
    open_right = FakeModel()
    assert g.side_blocked(1, open_right)  # still latched
    # and the guide refuses the frame that only lost the lane for a moment
    nav = FakeNav(numberOfLanes=2, laneActions=[AHEAD, RIGHT], highlightLane=[False, True],
                  guideAction=TURN_RIGHT, distanceToNextGuidance=100.0)
    st = g.update(nav=nav, model_v2=open_right, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert not st.active and st.reason in ("edge", "debounce", "in_lane")

  def test_need_proof_right_step_without_list_on_highway(self):
    # no lane list, highway, guide says right: the side is shown, never executed
    g = self.g
    nav = FakeNav(numberOfLanes=0, laneActions=[], highlightLane=[],
                  guideAction=TURN_RIGHT, distanceToNextGuidance=100.0, roadClass=FREEWAY)
    model = FakeModel(probs=(1.0, 1.0, 1.0, 1.0))
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert not st.active and st.reason == "need_proof" and st.direction == 1
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.6)
    assert not st.active and st.reason == "need_proof"
    # the switch off restores taking the step on the camera's word alone
    g2 = NavLaneGuidance()
    st = g2.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5,
                   proof_prompt=False, now=1.0)
    assert not st.active and st.reason == "debounce"
    st = g2.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5,
                   proof_prompt=False, now=1.6)
    assert st.active and st.direction == 1

  def test_city_road_needs_no_proof(self):
    # same frame on an ordinary city road: the strip beside us is a lane the
    # route can want, so the step is executed, not shown
    g = NavLaneGuidance()
    # city budget for one crossing at 20 m/s: 20*3 + 8 = 68 m, so the window
    # only opens this close to the junction (the highway branch would be 140)
    nav = FakeNav(numberOfLanes=0, laneActions=[], highlightLane=[],
                  guideAction=TURN_RIGHT, distanceToNextGuidance=60.0, roadClass=CITY_ROAD)
    model = FakeModel(probs=(1.0, 1.0, 1.0, 1.0))
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=20.0, nav_age=0.5, now=1.0)
    assert not st.active and st.reason == "debounce"
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=20.0, nav_age=0.5, now=1.6)
    assert st.active and st.direction == 1


class TestContradictions:
  def test_against_maneuver_is_abstained(self):
    # manoeuvre right, ego provably rightmost, only lane 0 recommended
    g = NavLaneGuidance()
    nav = FakeNav(numberOfLanes=3, laneActions=[RIGHT, AHEAD, AHEAD], highlightLane=[True, False, False],
                  guideAction=TURN_RIGHT, distanceToNextGuidance=100.0)
    model = FakeModel(edge_right_y=2.0, far_right_y=None, probs=(0.0, 1.0, 1.0, 0.0))
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert st.reason in ABSTAIN_REASONS

  def test_bus_lane_never_target(self):
    g = NavLaneGuidance()
    # the only recommended lane is a bus lane -> no target, nothing asked
    nav = FakeNav(numberOfLanes=2, laneActions=[AHEAD, BUS], highlightLane=[False, True],
                  guideAction=TURN_RIGHT, distanceToNextGuidance=100.0)
    model = FakeModel(edge_right_y=2.0, far_right_y=None, probs=(0.0, 1.0, 1.0, 0.0))
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert st.reason == "no_target"

  def test_prep_skips_when_target_inside_window(self):
    # The recommended lane lies *inside* the block of lanes the car could be
    # in: it cannot be proved that the car is not already in it, and stepping
    # that way is how a car already in the target lane walked into the
    # kerb-side strip -> wait for the camera to place the car.
    g = NavLaneGuidance()
    nav = FakeNav(numberOfLanes=3, laneActions=[AHEAD, LEFT, AHEAD], highlightLane=[False, True, False],
                  guideAction=TURN_LEFT, distanceToNextGuidance=100.0)
    model = FakeModel(probs=(1.0, 1.0, 1.0, 0.0))  # 2 of 3 lanes visible -> window (1, 2)
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert not st.active and st.reason == "no_position"


class TestHugManeuverSide:
  def test_edge_of_recommendation_is_the_target(self):
    # 推荐左1左2 + left manoeuvre, ego provably in 左2(index1) -> creep one left
    g = NavLaneGuidance()
    nav = FakeNav(numberOfLanes=2, laneActions=[LEFT, AHEAD], highlightLane=[True, True],
                  guideAction=TURN_LEFT, distanceToNextGuidance=100.0)
    # ego anchored right (edge at boundary), far-left line invisible -> index 1
    model = FakeModel(edge_right_y=2.0, far_right_y=None, probs=(1.0, 1.0, 1.0, 0.0))
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert not st.active  # debounce
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.6)
    assert st.active and st.direction == -1 and st.lanes == 1


class TestApproachWindow:
  def test_more_crossings_open_the_window_earlier(self):
    g = NavLaneGuidance()
    # 4 lanes listed, recommendation far left, ego rightmost: 3 crossings.
    nav = FakeNav(numberOfLanes=4, laneActions=[LEFT, AHEAD, AHEAD, AHEAD],
                  highlightLane=[True, False, False, False],
                  guideAction=TURN_LEFT, distanceToNextGuidance=300.0)
    model = FakeModel(edge_right_y=2.0, far_right_y=None, probs=(1.0, 1.0, 1.0, 0.0))
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert not st.active and st.reason == "debounce"  # window for 3 crossings: 25*(6+2*4)+20=370
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.6)
    assert st.active and st.lanes == 3
    # the same list at a city road has a much shorter budget -> too_far
    g2 = NavLaneGuidance()
    nav2 = FakeNav(numberOfLanes=4, laneActions=[LEFT, AHEAD, AHEAD, AHEAD],
                   highlightLane=[True, False, False, False],
                   guideAction=TURN_LEFT, distanceToNextGuidance=300.0, roadClass=CITY_ROAD)
    st = g2.update(nav=nav2, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5, now=1.0)
    assert not st.active and st.reason == "too_far"

  def test_base_prep_dist_caps_window(self):
    g = NavLaneGuidance()
    nav = FakeNav(numberOfLanes=4, laneActions=[LEFT, AHEAD, AHEAD, AHEAD],
                  highlightLane=[True, False, False, False],
                  guideAction=TURN_LEFT, distanceToNextGuidance=300.0)
    model = FakeModel(edge_right_y=2.0, far_right_y=None, probs=(1.0, 1.0, 1.0, 0.0))
    st = g.update(nav=nav, model_v2=model, noa_enabled=True, v_ego=25.0, nav_age=0.5,
                  base_prep_dist=200.0, now=1.0)
    assert not st.active and st.reason == "too_far"


@pytest.mark.parametrize("road,expect_ok", [(FREEWAY, True), (6, True), (CITY_ROAD, False), (ROAD_NULL, False)])
def test_road_class_window_selection(road, expect_ok):
  # v=30 m/s, one crossing: highway budget 30*6+20=200 m, city 30*3+8=98 m.
  # 150 m to the junction therefore only fits the highway branch (255/NULL is
  # treated as unknown road -> the lenient *city* branch, see HIGHWAY_ROAD_CLASSES).
  g = NavLaneGuidance()
  nav = FakeNav(numberOfLanes=2, laneActions=[LEFT, AHEAD], highlightLane=[True, False],
                guideAction=TURN_LEFT, distanceToNextGuidance=150.0, roadClass=road)
  g.update(nav=nav, model_v2=FakeModel(), noa_enabled=True, v_ego=30.0, nav_age=0.5, now=1.0)
  st = g.update(nav=nav, model_v2=FakeModel(), noa_enabled=True, v_ego=30.0, nav_age=0.5, now=1.6)
  assert (st.reason != "too_far") == expect_ok
