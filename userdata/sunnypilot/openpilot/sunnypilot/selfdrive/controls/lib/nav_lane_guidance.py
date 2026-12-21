"""
Recommended-lane guidance for navigation on autopilot (NOA).

Data source on this car is the BYD (Momenta) in-vehicle navigation, bridged
onto cereal by ``sunnypilot/mapd/byd/bridge.py`` as ``bydNavInfo`` at 2 Hz:

  * numberOfLanes / laneActions[] / highlightLane[] -- the lanes at the next
    junction in left-to-right order, each with its road-arrow
    (tbt LaneActionEnum) and the map's recommendation flag for the route.
  * guideAction / distanceToNextGuidance -- the next manoeuvre and how far
    away it is (tbt GuideActionEnum).
  * roadClass / roadForm / mainSideRoad -- what kind of road we are on.

This is the same information the reference CarrotPilot build received from the
phone (laneInfo / xTurnInfo), so the decision logic is a faithful port of that
NOA implementation (reference commit 75ca42e545): the map recommendation
becomes a stable, *one-lane-at-a-time* request with a time budget, a settle
hold after every crossing, and camera-side confirmation before any step.

The current lane is perceived locally in ``LanePositionEstimator`` from the
model's lane lines and road edges, and compared with the map lane list.  When
the visual estimate is ambiguous (for example the middle of a five-lane
highway) the guide bounds the possible lane indices instead of guessing, and
falls back to creeping one lane at a time toward the manoeuvre side
(``prep``) -- and as a last resort, does nothing.

The module only decides *where* to go.  The normal DesireHelper gates
(lateral active, blind spot, road edge, manual override) still decide whether
the lane change may start.

What this module cannot see, and what covers it instead
------------------------------------------------------
The model gives four lane lines, two road edges and their probabilities -- no
line type.  Nothing in this code base can tell a solid line from a dashed one,
so "the shoulder is delimited by a solid line" is not observable from the
camera.  What is observable, and used:
  * the map lane list -- a lane the route never lists (the usual case for
    应急车道/路肩 at an exit) is not a target and not a preparation step;
  * the camera's geometry -- a strip narrower than the narrowest legal lane
    (MIN_LANE_GAP) or much wider than our own lane (MAX_LANE_WIDTH_MULT) is not
    a lane, and a low-variance road edge at our own boundary is a kerb;
  * the road-arrow per lane (tbt LaneActionEnum): a 公交道 arrow is never a
    navigation target, and arrows that contradict the manoeuvre side abstain
    instead of walking the car sideways.
The tbt stream carries no solid/dashed line type; wiring one (e.g. from a
future lane-line classifier into ``left_solid`` / ``right_solid`` below) needs
no change to the decision logic.
Where even those cannot decide -- highway or city expressway, no lane list,
step to the right -- the request is not made at all.  The side is still shown
to the driver (``reason="need_proof"``) and only their own blinker starts the
move, because the alternative is silently steering into the 应急车道.
"""
from __future__ import annotations

from dataclasses import dataclass
import time

# The bridge republishes bydNavInfo at 2 Hz while the OEM nav is alive.  Drop
# older data instead of keeping the car in a lane the route no longer wants.
LANE_INFO_STALE_S = 5.0

# Visual lane-line gates.  The near point of the model lines is used, so a
# line must be at least this far from the ego centre to count as a boundary.
LANE_LINE_MIN_PROB = 0.25
LANE_LINE_MIN_ABS_Y = 1.0

# The "lane" one line further out is only a lane if there is a lane's worth of
# room in it. The camera happily draws a shoulder line, a gore sliver or the
# far side of a chevron as laneLines[3], and prep used to step toward those --
# a car already against the kerb asking for one more lane right (reference
# real log, 07:54 after a fork). 2.4 m is the narrowest legal lane; anything
# tighter is road furniture, not road.
MIN_LANE_GAP = 2.4

# ...and no wider than a lane either.  The strip between our right boundary and
# the guardrail reads exactly like "one more lane" when the model draws the
# outer edge line as laneLines[3]: shoulder (应急车道 ~3 m) plus fog line plus a
# parking bay routinely measure wider than a driving lane.  Our own lane width
# is measurable, so a strip much wider than that is not a lane to drive in.
MAX_LANE_WIDTH_MULT = 1.6

# A road edge is "at our lane boundary" (i.e. we are in the outermost lane)
# when it is roughly one lane away from the car.  Farther edges belong to a
# neighbouring lane and cannot be used as an absolute lane anchor.
ROAD_EDGE_STD_MAX = 0.9
ROAD_EDGE_NEAR_MIN = 0.8
ROAD_EDGE_NEAR_MAX = 4.5

# A recommendation has to be stable for this long before it is acted on.
# This rejects single-frame map glitches at junctions and lane splits.
NAV_LANE_DEBOUNCE_S = 0.4
# Do not immediately reverse direction after a completed/aborted request.
# Re-arming the *same* direction is allowed right away: a blocked request is
# meant to wait for a gap, not to start over.
NAV_LANE_COOLDOWN_S = 2.0
# A live request that momentarily loses its lane fix or map data keeps the
# blinker and ribbon waiting this long before it is retracted (the blocked car
# should keep signalling an opportunity it is waiting for).
NAV_REQUEST_HOLD_S = 3.0
# How long a locally tracked lane index stays usable when the camera cannot
# see enough lines to re-anchor it.
LANE_TRACK_HOLD_S = 4.0
# Positive "this side is a wall/shoulder" evidence keeps the step vetoed this
# long.  The camera estimate of the outer line is noisy at kerbs: without the
# hold a 0.3 s flicker is enough to re-arm a right request into the wall.
EDGE_VETO_HOLD_S = 1.5

# Lane changes below this speed are not useful/safe for map guidance.  Turn
# lanes at urban junctions often have to be selected in slow traffic, so this
# is deliberately lower than the manual LANE_CHANGE_SPEED_MIN (20 mph).
NAV_LANE_MIN_SPEED = 2.0  # m/s

# Never start a map lane change this close to the manoeuvre point.
NAV_LANE_MIN_DIST = 10.0  # m

# Approach window.  Not a distance base: what matters is how many seconds
# remain before the junction, because the lateral move has to finish in time.
# A fixed 600 m base asked for a three-lane change 1.2 km before an exit, long
# before the exit lane even exists (real complaint: "400 m 就规划出匝道"); a flat
# window with no per-lane term then leaves the car 20 m from the junction with
# four lanes still to cross (the opposite real complaint: "不事先准备好，最后差
# 20 米来跨三四个车道").  So the budget is one base look-ahead plus a separate
# allowance for every extra crossing.  The camera gates below decide *whether*
# a lane exists at all; this only bounds how early that gate may be answered.
NAV_WINDOW_HIGHWAY_S = 6.0
NAV_WINDOW_HIGHWAY_MARGIN = 20.0
NAV_WINDOW_CITY_S = 3.0
NAV_WINDOW_CITY_MARGIN = 8.0

# Only ever one lane at a time, and every crossing costs its own allowance:
# the lateral move plus the settle hold during which the camera re-fixes the
# position and the safety gates are re-read before the next step is allowed.
NAV_CROSS_HIGHWAY_S = 4.0
NAV_CROSS_CITY_S = 3.0

# After a lane change completes, nothing may be requested for this long.  The
# car has to be re-placed in the lane it just reached and the side re-checked;
# chaining straight into the next crossing is how a guided car ends up crossing
# three lanes in one go ("不得一次变多条或者连续变").
NAV_CHANGE_SETTLE_S = 2.0

# Upper bound on the window so a wide map lane list cannot justify a pull
# started half a kilometre out on a multi-lane approach.
NAV_WINDOW_MAX = 900.0

# tbt RoadClassEnum values that behave like a controlled-access road: the right
# strip may be the 应急车道, and the 6 s / 4 s approach-time budget applies.
# 0 = RoadClassFreeway, 6 = RoadClassCitySpeedway.  255 (NULL/invalid) is
# treated as unknown road, i.e. the *lenient* city branch: refusing every
# right step because the road class is unreported would mute guidance entirely.
HIGHWAY_ROAD_CLASSES = frozenset({0, 6})

# A new lane has to have been *seen* this recently before the guide may move
# towards it.  Highway exit lanes open ~100-200 m before the gore, city turn
# lanes ~10-20 m; acting before the lane exists is guessing at the road.  The
# short hold keeps one dropped frame from stalling an otherwise confirmed lane.
LANE_SEEN_HOLD_S = 1.0

# Minimum confidence for using the local visual estimate instead of giving up.
NAV_VISUAL_MIN_CONFIDENCE = 0.5

# Exact-path verdicts that mean "the map has no sideways job for us here":
# already on the manoeuvre-side edge of what it recommends, a recommendation
# that contradicts the manoeuvre, or nothing to aim at.  Preparation must not
# invent a step that the exact path has just refused for one of these reasons.
ABSTAIN_REASONS = ("in_lane", "no_target", "maneuver_edge", "against_maneuver")

# Lane direction bits used by the internal lane model (port-compatible with
# the reference module's ``availDirs``).
DIR_STRAIGHT = 1
DIR_LEFT = 2
DIR_RIGHT = 4
DIR_UTURN = 8
DIR_BUS = 16  # tbt LaneActionBus: physically a lane, never a nav target


def _field(obj, name, default=0):
  if isinstance(obj, dict):
    return obj.get(name, default)
  return getattr(obj, name, default)


def _as_bool(value) -> bool:
  return bool(value)


def _as_int(value, default=0) -> int:
  try:
    return int(value)
  except (TypeError, ValueError):
    return default


def _as_float(value, default=0.0) -> float:
  try:
    return float(value)
  except (TypeError, ValueError):
    return default


def _line_y(line, pos: int = 0, default: float = 0.0) -> float:
  try:
    ys = line.y
    if len(ys) <= pos:
      return default
    return float(ys[pos])
  except (AttributeError, TypeError, ValueError):
    return default


def lane_action_dir_bits(action: int) -> int:
  """Direction bits of a tbt LaneActionEnum road arrow.

  The BYD/Momenta TBT lane arrows follow the 高德 lane marking vocabulary:
  0=直行 1=左转 2=直行+左转 3=右转 4=直行+右转 5=左转掉头 6=左右转
  7=直左右 8=右转掉头 9=左掉头 10=直左掉头 11=左掉头+左... 12=右掉头+右...
  13=左转弯(直行进入) 14=左掉头+出口 15=直左右(Reserved) 16=直行+左掉头
  17=右转+左掉头 18=左右转+左掉头 19=直右+左掉头 20=左掉头(右侧道路)
  21=公交道 22=空车道 23=可变车道 255=NULL(无箭头).
  ``0`` (no bits) means "unknown arrow", handled as *do not discard* by
  ``lane_supports`` -- an unreported arrow must not silence the map's own
  recommendation. 公交道 maps to DIR_BUS, never to a drivable-direction bit.
  """
  return {
    0: DIR_STRAIGHT,
    1: DIR_LEFT,
    2: DIR_STRAIGHT | DIR_LEFT,
    3: DIR_RIGHT,
    4: DIR_STRAIGHT | DIR_RIGHT,
    5: DIR_LEFT | DIR_UTURN,
    6: DIR_LEFT | DIR_RIGHT,
    7: DIR_STRAIGHT | DIR_LEFT | DIR_RIGHT,
    8: DIR_RIGHT | DIR_UTURN,
    9: DIR_LEFT | DIR_UTURN,
    10: DIR_STRAIGHT | DIR_LEFT | DIR_UTURN,
    11: DIR_LEFT | DIR_UTURN,
    12: DIR_RIGHT | DIR_UTURN,
    13: DIR_LEFT,
    14: DIR_LEFT | DIR_UTURN,
    15: DIR_STRAIGHT | DIR_LEFT | DIR_RIGHT,
    16: DIR_STRAIGHT | DIR_LEFT | DIR_UTURN,
    17: DIR_RIGHT | DIR_UTURN,
    18: DIR_LEFT | DIR_RIGHT | DIR_UTURN,
    19: DIR_STRAIGHT | DIR_RIGHT | DIR_UTURN,
    20: DIR_LEFT | DIR_UTURN,
    21: DIR_BUS,
    # 22 (empty marking) and 23 (variable lane) carry no trustworthy direction:
    # a variable lane's validity depends on the hour, keep them unknown.
    22: 0,
    23: 0,
  }.get(action, 0)  # 255 / unknown -> no bits claimed


def guide_action_dir_bits(guide_action: int) -> int:
  """Direction bits the next manoeuvre (tbt GuideActionEnum) pulls toward.

  0 means "do not filter": 环岛/沿主路/三岔中间/目的地 do not name a side, and
  discarding the map's own recommendation on a guess would be worse than
  keeping it.
  """
  return {
    1: DIR_LEFT,                    # TURN_LEFT
    2: DIR_RIGHT,                   # TURN_RIGHT
    3: DIR_LEFT,                    # DRIVE_LEFT_FRONT (靠左)
    4: DIR_RIGHT,                   # DRIVE_RIGHT_FRONT (靠右)
    5: DIR_LEFT,                    # DRIVE_LEFT_REAR (左后方)
    6: DIR_RIGHT,                   # DRIVE_RIGHT_REAR (右后方)
    7: DIR_LEFT | DIR_UTURN,        # TURN_LEFT_TURN_AROUND (掉头)
    # 8 = GO_STRAIGHT, 9/10 = 沿左/右前方主路 (no lane verdict), 11-13 三岔
    # 分合流含中间分支, 14-18 直行分流, 19 进环岛, 20 到达目的地.
  }.get(guide_action, 0)


def lane_supports(lane, required_bits: int) -> bool:
  if required_bits == 0:
    return True
  avail = _as_int(_field(lane, "availDirs", 0), 0)
  if avail == -1:  # closed / destroyed lane
    return False
  if avail > 0:
    return bool(avail & required_bits)
  return True  # unknown arrow: do not discard a map recommendation


def lane_restricted(lane) -> bool:
  """True for a lane no navigation target should ever be.

  A 公交道 arrow (and an explicitly closed lane) physically exists but must not
  be entered for the manoeuvre, while route matching can still flag it
  ``recommended`` because the arrow direction fits.  Driving into a restricted
  lane is the manoeuvre no recommendation can license, so eligibility is
  decided here, before recommendation matters.
  """
  if _as_int(_field(lane, "availDirs", 0), 0) == -1:
    return True
  avail = _as_int(_field(lane, "availDirs", 0), 0)
  return bool(avail & DIR_BUS)


def lane_outside_list(direction: int, window: tuple[int, int] | None, lane_count: int) -> bool:
  """True when no lane the map lists lies in ``direction``.

  The map lane list is the route's own definition of what is drivable here.  At
  its left end (index 0) or right end (index lane_count-1) there is no listed
  lane left in that direction; on a highway or a ramp the strip that way is the
  应急车道/路肩, which the camera can draw exactly like one more lane -- four
  lines and two edges cannot tell a shoulder from a travel lane, only the
  solid/dashed line type can, and the model does not output that.  What it can
  do is refuse the step the route never asked for.
  """
  if window is None or lane_count <= 0:
    return False
  lo, hi = window
  # Only a bound that leaves no room is enough to refuse: "we could be at the
  # edge" is not, or the uncertain windows that preparation exists for would
  # never be allowed to move at all.
  return bool((direction < 0 and hi <= 0) or (direction > 0 and lo >= lane_count - 1))


def byd_lane_info(nav) -> list[dict]:
  """bydNavInfo.laneActions/highlightLane -> internal lane list.

  Same shape as the reference CarrotMan laneInfo (index / availDirs /
  recommended) so the ported decision logic reads unchanged.  A list longer
  than numberOfLanes is trusted to numberOfLanes; a missing count falls back
  to the list length.
  """
  actions = list(_field(nav, "laneActions", []))
  highlights = list(_field(nav, "highlightLane", []))
  count = _as_int(_field(nav, "numberOfLanes", 0), 0)
  if count <= 0:
    count = len(actions)
  lanes = []
  for i in range(min(count, len(actions))):
    lanes.append({
      "index": i,
      "availDirs": lane_action_dir_bits(_as_int(actions[i], 255)),
      "recommended": _as_bool(highlights[i]) if i < len(highlights) else False,
    })
  return lanes


@dataclass(frozen=True)
class LanePosition:
  index: int            # 0 = leftmost lane in the map lane list
  count: int
  confidence: float
  source: str


@dataclass(frozen=True)
class NavLaneState:
  active: bool = False
  direction: int = 0    # -1 left, 0 none, +1 right
  lanes: int = 0        # lanes left to cross (0 = already in target lane)
  current_lane: int = -1
  target_lane: int = -1
  confidence: float = 0.0
  reason: str = "none"


class LanePositionEstimator:
  """Estimate the ego lane index from model lane lines/road edges.

  The model gives four lane boundaries: far-left, left, right, far-right.
  That is enough to know the current lane plus at most one adjacent lane on
  each side.  When the map reports the same number of lanes we can anchor the
  index absolutely; otherwise a nearby road edge anchors the car to the
  leftmost/rightmost lane.  Once anchored, a confirmed lane change keeps the
  index in sync while the camera view is ambiguous.
  """

  def __init__(self):
    self.index = -1
    self.count = 0
    self.confidence = 0.0
    self.source = "none"
    self._last_anchor = 0.0
    self._commit_time = -1e9

  def reset(self) -> None:
    self.index = -1
    self.count = 0
    self.confidence = 0.0
    self.source = "none"
    self._last_anchor = 0.0
    self._commit_time = -1e9

  def commit_lane_change(self, direction: int, now: float | None = None) -> None:
    """Update the tracked index after a lane change the model accepted."""
    if direction == 0 or self.index < 0 or self.count <= 0:
      return
    target = self.index + (1 if direction > 0 else -1)
    if 0 <= target < self.count:
      self.index = target
      self.confidence = max(self.confidence, 0.6)
      self.source = "tracked"
      now = time.monotonic() if now is None else now
      self._last_anchor = now
      self._commit_time = now

  def invalidate(self) -> None:
    """Drop the absolute fix; the camera has to place the car again."""
    self.index = -1
    self.confidence = 0.0
    self.source = "none"
    self._commit_time = -1e9
    self._last_anchor = 0.0

  def update(self, model_v2, map_count: int, now: float | None = None,
             route_side: int = 0) -> LanePosition | None:
    now = time.monotonic() if now is None else now
    if map_count <= 0:
      self.reset()
      return None

    if map_count != self.count:
      # The map changed its lane list (junction, merge/split); all previous
      # absolute information is invalid.
      self.count = map_count
      self.index = -1
      self.confidence = 0.0
      self.source = "none"

    visual = self._visual_estimate(model_v2, map_count)
    if visual is None:
      visual = self._side_anchor(model_v2, map_count, route_side)
    if visual is not None:
      if self.source == "tracked" and now - self._commit_time < LANE_TRACK_HOLD_S:
        # A change was just confirmed.  The camera still shows the lane we are
        # leaving for a moment, so let it settle before it may overwrite the
        # tracked index; otherwise the guide would immediately ask to change
        # back to the lane it just left.
        self._last_anchor = now
        return LanePosition(self.index, self.count, self.confidence, self.source)
      self.index = visual.index
      self.confidence = visual.confidence
      self.source = visual.source
      self._last_anchor = now
      return visual

    if self.index >= 0 and now - self._last_anchor <= LANE_TRACK_HOLD_S:
      return LanePosition(self.index, self.count, self.confidence, self.source)

    self.index = -1
    self.confidence = 0.0
    self.source = "none"
    return None

  def _visual_estimate(self, model_v2, map_count: int) -> LanePosition | None:
    if model_v2 is None:
      return None
    try:
      lines = model_v2.laneLines
      probs = model_v2.laneLineProbs
    except AttributeError:
      return None
    if len(lines) < 4 or len(probs) < 4:
      return None

    # A one-lane map is unambiguous: whatever the camera sees beside the car
    # (the crossing lanes of a junction, a bus lane, a wide gore) there is only
    # one lane to be in.
    if map_count == 1:
      return LanePosition(0, 1, 0.6, "single")

    # Current lane boundaries must be visible; otherwise we cannot even say
    # which lane centre the car is in.
    if float(probs[1]) < LANE_LINE_MIN_PROB or float(probs[2]) < LANE_LINE_MIN_PROB:
      return None
    left_y = _line_y(lines[1])
    right_y = _line_y(lines[2])
    if left_y > -0.3 or right_y < 0.3:
      return None

    far_left_valid = float(probs[0]) >= LANE_LINE_MIN_PROB and _line_y(lines[0]) < -LANE_LINE_MIN_ABS_Y
    far_right_valid = float(probs[3]) >= LANE_LINE_MIN_PROB and _line_y(lines[3]) > LANE_LINE_MIN_ABS_Y

    # Road edges: an edge next to the ego lane boundary means the ego lane is
    # the outermost one on that side.  Map-frame note: while the TBT has
    # already switched to the junction layout the road has not grown into yet,
    # "map index 0 == physical outermost lane" can be off by the lanes the map
    # prepends.  The direction sign of a request survives that shift (a target
    # right of ego stays right of ego); the cross count is display and
    # window-scaling only, and each executed step is re-anchored and gated
    # physically.
    edge_left = self._edge_at_ego_lane(model_v2, 0, left_side=True)
    edge_right = self._edge_at_ego_lane(model_v2, 1, left_side=False)

    if edge_left and not edge_right:
      return LanePosition(0, map_count, 0.95, "edge")
    if edge_right and not edge_left:
      return LanePosition(map_count - 1, map_count, 0.95, "edge")

    visible_lanes = 1 + int(far_left_valid) + int(far_right_valid)
    if visible_lanes == map_count:
      # All map lanes are visible.  far-left visible means one lane exists to
      # our left; both sides visible means we are the middle of three lanes.
      if far_left_valid and far_right_valid:
        index = 1
      elif far_left_valid:
        index = visible_lanes - 1
      else:
        index = 0
      return LanePosition(index, map_count, 0.85, "visual")

    # Map has more lanes than the camera can see.  If a previous anchor is
    # still valid, use it; otherwise the absolute position is ambiguous.
    return None

  @staticmethod
  def _block_complete(model_v2, side: int) -> int | None:
    """Visible lanes to ``side`` when a road edge closes the view that side.

    Returns 0 or 1 (four camera lines can never span more than one lane beyond
    our own), or None when the drivable area runs on past what the camera can
    resolve.  "Closes the view" means a low-variance road edge sits no further
    out than one lane width beyond the outermost line we can see, so no lane is
    hiding outside the frame on that side.
    """
    try:
      lines = model_v2.laneLines
      probs = model_v2.laneLineProbs
      edges = model_v2.roadEdges
      stds = model_v2.roadEdgeStds
    except AttributeError:
      return None
    if len(lines) < 4 or len(probs) < 4 or len(edges) < 2 or len(stds) < 2:
      return None
    if float(probs[1]) < LANE_LINE_MIN_PROB or float(probs[2]) < LANE_LINE_MIN_PROB:
      return None
    left_y = _line_y(lines[1])
    right_y = _line_y(lines[2])
    if left_y > -0.3 or right_y < 0.3:
      return None
    idx = 0 if side < 0 else 1
    try:
      if float(stds[idx]) > ROAD_EDGE_STD_MAX:
        return None
      edge_y = _line_y(edges[idx])
    except (TypeError, ValueError):
      return None
    if side < 0:
      if edge_y > -ROAD_EDGE_NEAR_MIN:
        return None
      far = (float(probs[0]) >= LANE_LINE_MIN_PROB and
             _line_y(lines[0]) < -LANE_LINE_MIN_ABS_Y and
             left_y - _line_y(lines[0]) >= MIN_LANE_GAP)
      outer = _line_y(lines[0]) if far else left_y
      # Nothing drivable may remain outside the frame on that side.
      return (1 if far else 0) if outer - edge_y < MIN_LANE_GAP else None
    if edge_y < ROAD_EDGE_NEAR_MIN:
      return None
    far = (float(probs[3]) >= LANE_LINE_MIN_PROB and
           _line_y(lines[3]) > LANE_LINE_MIN_ABS_Y and
           _line_y(lines[3]) - right_y >= MIN_LANE_GAP)
    outer = _line_y(lines[3]) if far else right_y
    return (1 if far else 0) if edge_y - outer < MIN_LANE_GAP else None

  def _side_anchor(self, model_v2, map_count: int, route_side: int) -> LanePosition | None:
    """Count lanes in from a visible road edge (靠左从左数、靠右从右数).

    When the map lists more lanes than four camera lines can span, an absolute
    index is normally unreachable.  One side of the carriageway is often fully
    resolved though: a visible road edge closes the view that way, so the
    lanes between us and that edge can be counted from the edge inward without
    the whole carriageway matching the map list.  Map lane lists grow on the
    manoeuvre side (turn bays, exit and entry lanes), so the route's own side
    is the preferred reference.  When both sides close the view and disagree,
    nothing is claimed.
    """
    options = []
    left = self._block_complete(model_v2, -1)
    if left is not None:
      options.append((-1, LanePosition(left, map_count, 0.7, "edge_span_left")))
    right = self._block_complete(model_v2, 1)
    if right is not None:
      options.append((1, LanePosition(map_count - 1 - right, map_count, 0.7, "edge_span_right")))
    if not options:
      return None
    if len(options) == 2 and options[0][1].index != options[1][1].index:
      return None
    if route_side in (-1, 1):
      for side, pos in options:
        if side == route_side:
          return pos
    return options[0][1]

  @staticmethod
  def _edge_at_ego_lane(model_v2, idx: int, left_side: bool) -> bool:
    try:
      edges = model_v2.roadEdges
      stds = model_v2.roadEdgeStds
    except AttributeError:
      return False
    if len(edges) <= idx or len(stds) <= idx:
      return False
    try:
      if float(stds[idx]) > ROAD_EDGE_STD_MAX:
        return False
      y = _line_y(edges[idx])
    except (TypeError, ValueError):
      return False
    if left_side:
      return -ROAD_EDGE_NEAR_MAX < y < -ROAD_EDGE_NEAR_MIN
    return ROAD_EDGE_NEAR_MIN < y < ROAD_EDGE_NEAR_MAX


class NavLaneGuidance:
  """Convert map recommended lanes into a debounced lane-change request."""

  def __init__(self):
    self.estimator = LanePositionEstimator()
    self.state = NavLaneState()
    self.position: LanePosition | None = None
    # Side the current manoeuvre pulls to (-1/0/+1), kept published so a log
    # can tell "the guide refused the step" apart from "the guide never knew
    # which side the manoeuvre wanted" -- the two look identical in reason.
    self.route_side = 0
    self._pending_dir = 0
    self._pending_since = 0.0
    self._cooldown_until = 0.0
    self._last_active_dir = 0
    self._last_request_time = 0.0
    self._edge_blocked_until = {-1: 0.0, 1: 0.0}
    self._lane_seen_until = {-1: 0.0, 1: 0.0}
    self._settle_until = 0.0

  def reset(self) -> None:
    self.estimator.reset()
    self.state = NavLaneState()
    self.position = None
    self.route_side = 0
    self._pending_dir = 0
    self._pending_since = 0.0
    self._cooldown_until = 0.0
    self._last_active_dir = 0
    self._last_request_time = 0.0
    self._edge_blocked_until = {-1: 0.0, 1: 0.0}
    self._lane_seen_until = {-1: 0.0, 1: 0.0}
    self._settle_until = 0.0

  def commit_lane_change(self, direction: int, now: float | None = None) -> None:
    """A lane change the model accepted: shift the fix, then stop.

    Committing is also the start of the mandatory pause, counted from the moment
    the crossing began: the request that produced it is over, and the next one
    has to re-win the position fix, the debounce and every gate.  Without this
    the guide keeps a live request up and the ALC state machine walks straight
    into the next lane (rule: "不得一次变多条或者连续变").
    """
    self.estimator.commit_lane_change(direction, now)
    self.lane_change_settled(now)

  def lane_change_settled(self, now: float | None = None) -> None:
    """A lane change ended: nothing may be requested for NAV_CHANGE_SETTLE_S.

    One crossing per manoeuvre, then a hard stop: the camera has to place the
    car in the lane it just reached, the side has to be re-confirmed as open,
    and the safety gates start over.  The pending direction is dropped as well,
    so the next step has to earn the debounce again instead of continuing the
    previous request.
    """
    now = time.monotonic() if now is None else now
    self._settle_until = now + NAV_CHANGE_SETTLE_S
    self._pending_dir = 0
    self._pending_since = now
    # _last_active_dir deliberately survives: it is what exempts continuing in
    # the same direction from the reversal cooldown, and the settle gate above
    # is what keeps the old request from being held across the pause.
    if self.state.active:
      # A live request ended at the change: reversing straight back is held off
      # for the normal cooldown on top of the settle pause.
      self._cooldown_until = now + NAV_LANE_COOLDOWN_S
    self.state = NavLaneState(False, 0, 0, self.state.current_lane, self.state.target_lane,
                              self.state.confidence, "settle")

  def invalidate_position(self) -> None:
    """Forget the absolute lane index after a change we did not command.

    A stalk-initiated change can be one lane, two, or a merge; incrementing the
    tracked index is then a guess, and the next request would be built on a
    lane the car is not in.  Dropping the index makes the camera re-fix the
    position before another sideways step is requested.
    """
    self.estimator.invalidate()

  def side_seen(self, direction: int, model_v2=None) -> bool:
    """True when the camera has shown a drivable lane on that side recently.

    This is the "a new lane actually appeared" test: the map can recommend a
    lane that does not exist yet (an exit lane opens 100-200 m before a highway
    gore, 10-20 m at city speeds), and moving before the camera sees it means
    steering at a stretch of road that is not there.  The sighting is held
    briefly so a single frame of lost line does not cancel the step.
    """
    if direction == 0:
      return False
    if model_v2 is not None and self._side_open(model_v2, direction):
      self._lane_seen_until[direction] = time.monotonic() + LANE_SEEN_HOLD_S
    return time.monotonic() < self._lane_seen_until[direction]

  def side_blocked(self, direction: int, model_v2=None) -> bool:
    """True while the camera says there is no lane on ``direction``'s side.

    Shares one latched piece of evidence with the guidance veto so a blinker
    prompt cannot point into the same wall the map path refuses (real log:
    right request on a two-lane ramp with the road edge at our own boundary).
    """
    if direction == 0:
      return False
    if model_v2 is not None and self._side_blocked(model_v2, direction):
      self._edge_blocked_until[direction] = time.monotonic() + EDGE_VETO_HOLD_S
    return time.monotonic() < self._edge_blocked_until[direction]

  def update(self, nav, model_v2, noa_enabled: bool, v_ego: float,
             nav_age: float = float("inf"), base_prep_dist: float = 0.0,
             lane_scale_per_lane: float = 50.0, prep_enabled: bool = True,
             left_solid: bool = False, right_solid: bool = False,
             proof_prompt: bool = True, now: float | None = None) -> NavLaneState:
    """One guidance frame.  ``nav`` is a ``bydNavInfo`` reader (or None),
    ``nav_age`` its age in seconds (from SubMaster receive time)."""
    now_m = time.monotonic() if now is None else now

    if not noa_enabled or nav is None:
      self.estimator.reset()
      self.route_side = 0
      return self._inactive(now_m, "disabled", reset_pending=True)

    self.route_side = self._route_side(nav)
    lane_info = byd_lane_info(nav)
    lane_count = _as_int(_field(nav, "numberOfLanes", 0), 0) or len(lane_info)
    lane_ok = bool(lane_info) and 0.0 <= nav_age <= LANE_INFO_STALE_S and _as_bool(_field(nav, "valid", False))
    road_class = _as_int(_field(nav, "roadClass", 255), 255)
    is_highway = road_class in HIGHWAY_ROAD_CLASSES
    x_dist = _as_float(_field(nav, "distanceToNextGuidance", 0.0), 0.0)

    # The TBT announces the junction lane layout noticeably earlier than the
    # camera can confirm it: the list can even describe more (or fewer) lanes
    # than the road under the wheels carries right now.  Preparation therefore
    # cannot wait for a visually resolvable recommendation: while the list is
    # missing, unmarked or unresolvable we fall back to pulling one lane at a
    # time toward the side of the manoeuvre (``prep`` below), which needs no
    # map-frame index at all.
    direction, lanes = 0, 0
    current_lane, target_lane, confidence = -1, -1, 0.0
    window = None
    if lane_ok:
      position = self.estimator.update(model_v2, lane_count, now_m, self.route_side)
      self.position = position
      # Which map-frame indices the car could be in: a confident fix pins it to
      # one index, otherwise the four camera lines only bound the block of
      # lanes they span.  Both decision paths need that bound -- "are we
      # already on a recommended lane", and "is there a listed lane left on
      # that side at all", because beyond the ends of the map list there is
      # only shoulder (应急车道) or a kerb.
      if position is not None and position.confidence >= NAV_VISUAL_MIN_CONFIDENCE:
        window = (position.index, position.index)
      else:
        window = self._index_window(model_v2, lane_count)
      direction, lanes, current_lane, target_lane, confidence, exact_reason = self._relative_target(
        nav, lane_info, lane_count, position, window)
    else:
      self.estimator.reset()
      self.position = None
      exact_reason = "stale"

    # Record the camera facts on every frame, before any early return: a
    # debounce, window or settle frame must not starve the latches (a kerb seen
    # while the direction is still settling has to count).
    if direction != 0:
      self.side_blocked(direction, model_v2)
      self.side_seen(direction, model_v2)

    # A change has just finished: hold off completely so the position fix, the
    # side opening and every safety gate are re-read before the next single
    # crossing is even considered.
    if now_m < self._settle_until:
      return self._inactive(now_m, "settle")

    if direction == 0 or lanes <= 0:
      prep_dir, prep_reason = 0, ""
      # "in_lane"/"maneuver_edge": the map already has us on the manoeuvre-side
      # edge of what it recommends, so preparing would only walk us off it;
      # "no_target"/"against_maneuver" means the recommended lanes contradict
      # the manoeuvre side, where the only safe reading is to leave the car
      # alone.
      if prep_enabled and exact_reason not in ABSTAIN_REASONS:
        prep_dir, prep_reason = self._prep_direction(nav, model_v2, lane_info,
                                                     lane_count, lane_ok, window)
      if prep_dir == 0:
        # Hold a live request through brief lane-fix / map dropouts: the
        # blinker and ribbon keep signalling the intent while the car waits
        # for a gap (or the driver takes over), instead of retracting and
        # restarting the whole lead sequence.  A hold must never walk the
        # request through the junction it was supposed to reach in time.
        hold_veto = ("in_lane", "no_maneuver", "maneuver_edge", "against_maneuver")
        if (self.state.active and self._last_active_dir != 0 and
                exact_reason not in hold_veto and
                x_dist >= NAV_LANE_MIN_DIST and
                (now_m - self._last_request_time) <= NAV_REQUEST_HOLD_S):
          if self._solid_on_side(self._last_active_dir, left_solid, right_solid):
            return self._inactive(now_m, "solid", reset_pending=True)
          if self._needs_proof(self._last_active_dir, lane_ok, is_highway, proof_prompt):
            # The lane list went away while the request was live: the strip to
            # the right is unnamed road again -- travel lane or 应急车道, the
            # camera cannot tell -- so the hold becomes a prompt.
            return self._prompt_only(now_m, self._last_active_dir, self.state.lanes,
                                     self.state.current_lane, self.state.target_lane,
                                     self.state.confidence)
          self.state = NavLaneState(True, self._last_active_dir, self.state.lanes,
                                    self.state.current_lane, self.state.target_lane,
                                    self.state.confidence, f"hold:{exact_reason}")
          return self.state
        # Preparation is refused by the camera far more often than by the map:
        # name the gate that refused it, otherwise the monitor shows
        # "no_position" while the real answer is "that lane is not there yet".
        if prep_reason and not lane_ok:
          headline = f"{exact_reason}+{prep_reason}"
        else:
          headline = prep_reason or exact_reason
        # An abstain verdict is a statement about the lane the car is in, so
        # publish the pair the exact path just worked out; inheriting the last
        # request's pair is what made reference logs show "in_lane ego=-1 tgt=-1".
        pos = (current_lane, target_lane, confidence) if exact_reason in ABSTAIN_REASONS else None
        return self._inactive(now_m, headline, reset_pending=True, position=pos)
      direction, lanes, source = prep_dir, 1, "prep"
      current_lane, target_lane, confidence = -1, -1, 0.0
    else:
      source = exact_reason

    # Track stability before the speed/distance gates: a recommendation that
    # has been stable while we approach is ready to act on when we enter the
    # window.
    if direction != self._pending_dir:
      self._pending_dir = direction
      self._pending_since = now_m

    if v_ego < NAV_LANE_MIN_SPEED:
      return self._inactive(now_m, "slow")

    if x_dist <= 0:
      # No manoeuvre ahead: a lane list on its own (often still present right
      # after a junction) is not a reason to move sideways.
      return self._inactive(now_m, "no_maneuver")

    if x_dist < NAV_LANE_MIN_DIST:
      return self._inactive(now_m, "too_close")
    crossings = self._crossings_needed(lane_info, lane_count, lane_ok, lanes, source)
    limit = self._approach_distance(v_ego, crossings, is_highway,
                                    base_prep_dist, lane_scale_per_lane)
    if x_dist > limit:
      # The window itself can shrink from under a live request: at an exit the
      # TBT re-scales numberOfLanes, the window scales with it, and the
      # manoeuvre falls out of range on the very frame the request would
      # otherwise vanish.  A request that was live moments ago keeps signalling.
      if (self._last_active_dir != 0 and x_dist >= NAV_LANE_MIN_DIST and
              now_m - self._last_request_time <= NAV_REQUEST_HOLD_S):
        self.state = NavLaneState(True, self._last_active_dir, self.state.lanes,
                                  self.state.current_lane, self.state.target_lane,
                                  self.state.confidence, "hold:too_far")
        return self.state
      return self._inactive(now_m, "too_far")

    # The ask comes before the execution gates (debounce, cooldown, the lane
    # having been seen) because it is not an execution: it is the driver being
    # told "the route wants us right and nothing here proves the strip is a
    # lane".  It is reached only with a decided direction inside the
    # preparation window.
    if self._needs_proof(direction, lane_ok, is_highway, proof_prompt):
      return self._prompt_only(now_m, direction, lanes, current_lane, target_lane, confidence)

    # Debounce: a direction has to be stable before the lane change starts.
    # The cooldown only prevents an immediate reversal; re-arming the same
    # direction after a dropout must be instant so the blinker can keep
    # waiting for an opportunity.
    if now_m < self._cooldown_until and direction != self._last_active_dir:
      return self._inactive(now_m, "cooldown")
    if now_m - self._pending_since < NAV_LANE_DEBOUNCE_S:
      return self._inactive(now_m, "debounce")

    # The map can name a lane that is not there yet, or that is not a lane at
    # all.  Two independent checks, both camera-driven:
    #   * positive wall evidence (kerb/shoulder/narrow strip) vetoes the step
    #     and is latched, because the outer-line estimate flickers at a kerb;
    #   * otherwise the lane on that side must have been *seen* recently.
    if direction != 0 and source != "prep":
      if self.side_blocked(direction):
        return self._inactive(now_m, "edge")
      if not self.side_seen(direction):
        return self._inactive(now_m, "no_lane")

    # And the map's own legal verdict: a solid line (实线) on the step side is
    # not crossable at all, so there is no point asking, blinking or blocking
    # forever.  On a highway or ramp that solid line is exactly what delimits
    # the 应急车道.  (No tbt line-type source today; the gate stays wired for a
    # future classifier -- see module docstring.)
    if self._solid_on_side(direction, left_solid, right_solid):
      return self._inactive(now_m, "solid", reset_pending=True)

    # Exactly one crossing is commanded here.  ``lanes`` is how many still
    # remain to the recommended lane (UI and the time budget), not a licence to
    # cross them in one move: the ALC state machine performs one lane per
    # blinker, and lane_change_settled() then holds this guide off so the next
    # crossing has to re-win the position fix, the debounce and every gate.
    self._last_active_dir = direction
    self._last_request_time = now_m
    self.state = NavLaneState(
      active=True,
      direction=direction,
      lanes=lanes,
      current_lane=current_lane,
      target_lane=target_lane,
      confidence=confidence,
      reason=source,
    )
    return self.state

  def _inactive(self, now: float, reason: str, reset_pending: bool = False,
                position: tuple[int, int, float] | None = None) -> NavLaneState:
    """Report a frame where nothing is asked for.

    ``position`` carries the ego/target pair the exact path just worked out;
    without it the previous frame's pair is inherited, which is right for a
    dropout frame (the request is still the news) and useless for an abstain
    verdict, where the whole point is *where* the guide thinks the car is.
    """
    was_active = self.state.active
    cur, tgt, conf = (position if position is not None else
                      (self.state.current_lane, self.state.target_lane, self.state.confidence))
    self.state = NavLaneState(False, 0, 0, cur, tgt, conf, reason)
    if reset_pending:
      self._pending_dir = 0
      self._pending_since = now
    if was_active:
      self._cooldown_until = now + NAV_LANE_COOLDOWN_S
    return self.state

  @staticmethod
  def _relative_target(nav, lane_info, lane_count: int, position: LanePosition | None,
                       window: tuple[int, int] | None = None):
    # One filtering implementation for both decision paths (see
    # _recommended_indices): restricted lanes are never a target, and the
    # manoeuvre-direction filter only bites when the arrows actually name the
    # manoeuvre.  Preparation and the exact path must agree about which lanes
    # the route wants, or one of them walks the car off the recommended set.
    targets, reason = NavLaneGuidance._recommended_indices(nav, lane_info, lane_count)
    if not targets:
      return 0, 0, -1, -1, 0.0, reason

    if position is not None and position.confidence >= NAV_VISUAL_MIN_CONFIDENCE:
      current = position.index
      side = NavLaneGuidance._route_side(nav)
      target = NavLaneGuidance._maneuver_edge_target(targets, current, side)
      lanes = abs(target - current)
      if lanes <= 0:
        return 0, 0, current, target, position.confidence, "in_lane"
      direction = 1 if target > current else -1
      if side != 0 and direction == -side:
        # A target on the far side of our own lane is not a manoeuvre request,
        # it is two frames disagreeing.  The map list and the road are separate
        # frames, and at a junction the slip road the car has already entered
        # is routinely not the lane the list calls the manoeuvre-side one.
        # Read naively that becomes "one lane back the other way" -- the one
        # thing a manoeuvre can never ask for.  So the contradiction is
        # reported, never driven: standing on the manoeuvre-side edge of the
        # list means the preparation is finished (``maneuver_edge``, mirrors
        # ``in_lane``), and a recommendation that simply contradicts the
        # manoeuvre is left to the driver (``against_maneuver``, mirrors
        # ``no_target``).
        edge_index = lane_count - 1 if side > 0 else 0
        reason = "maneuver_edge" if current == edge_index else "against_maneuver"
        return 0, 0, current, target, position.confidence, reason
      return direction, lanes, current, target, position.confidence, "visual"

    # Camera cannot anchor the ego lane absolutely.  The BYD TBT stream has no
    # phone-side relative advice to fall back to, so an unanchored frame simply
    # reports "no_position" and preparation (manoeuvre-side creep) takes over.
    return 0, 0, -1, -1, 0.0, "no_position"

  @staticmethod
  def _crossings_needed(lane_info, lane_count: int, lane_ok: bool,
                        lanes: int, source: str) -> int:
    """How many lanes the pull is expected to take, for the time budget only.

    The exact path knows this from a visually anchored index.  While
    preparation creeps one lane at a time it does not, so the estimate is the
    worst case the map's lane list allows (the recommendation at the far side
    of the listed carriageway).  Underestimating is what leaves the car short
    of the junction with several lanes still to cross, so the estimate errs
    wide.  It never makes the car move more than one lane per request.
    """
    if source != "prep":
      return max(1, lanes)
    if lane_ok and lane_count > 0:
      return max(1, lane_count - 1)
    return max(1, len(lane_info) - 1) if lane_info else 1

  def _prompt_only(self, now: float, direction: int, lanes: int, current_lane: int,
                   target_lane: int, confidence: float) -> NavLaneState:
    """Show the side to the driver without requesting anything.

    Used where the intent is clear but the ground under it is not (see
    ``_needs_proof``): the UI still says which way the route wants to go and
    why the car is not doing it, and the driver's own blinker remains the only
    thing that can start the move.  The debounce is left armed on purpose --
    the direction has been stable, it was the map semantics that were missing.
    """
    was_active = self.state.active
    self.state = NavLaneState(False, direction, lanes, current_lane, target_lane,
                              confidence, "need_proof")
    if was_active:
      self._cooldown_until = now + NAV_LANE_COOLDOWN_S
    return self.state

  @staticmethod
  def _solid_on_side(direction: int, left_solid: bool, right_solid: bool) -> bool:
    """The map says the line we would have to cross is solid (实线).

    Crossing a solid line is illegal in itself, and on a highway or ramp the
    solid line on the right is what delimits the 应急车道.  DesireHelper refuses
    to *start* a change on this evidence; without vetoing the request here too,
    the guide would hold a request and a blinking virtual light up at a line
    that can never be crossed.
    """
    return bool((direction < 0 and left_solid) or (direction > 0 and right_solid))

  @staticmethod
  def _needs_proof(direction: int, lane_ok: bool, is_highway: bool, enabled: bool = True) -> bool:
    """A right step the map cannot vouch for is the driver's call, not ours.

    With a fresh lane list the map defines what is drivable here, and
    ``lane_outside_list`` already refuses the side where the list ends.  Without
    one, nothing says whether the strip to the right is a travel lane or the
    应急车道 -- and the camera cannot settle it either: four lane lines and two
    road edges describe both cases as "one more lane", with widths half a metre
    apart.  So until a line-type or shoulder semantics source arrives, a right
    step on a highway or city expressway is *shown* to the driver
    (``reason="need_proof"``) instead of executed.  Left steps stay
    unrestricted: an emergency lane is never on the left.

    ``enabled`` is the BydNoaLaneProofPrompt switch: off restores taking the
    right step on the camera's word alone.
    """
    return bool(enabled and direction > 0 and not lane_ok and is_highway)

  @staticmethod
  def _maneuver_edge_target(targets: list[int], current: int, side: int) -> int:
    """The recommended lane to line up with: the one furthest toward the manoeuvre.

    Standing on *a* recommended lane used to end the job, and that was the
    single largest source of silence on the reference trip: ``in_lane`` was the
    headline in most frames that had a lane list at all.  A recommendation for
    a left off-ramp is routinely two or three lanes wide, the lane that
    actually makes the ramp is the manoeuvre-side edge of that set, and
    stopping at the first recommended lane the car happened to be in is what
    the driver sees as the car doing nothing at the junction.

    This only moves the target, not the number of crossings: the caller still
    commands one lane, then re-anchors and re-arms, so "hug the manoeuvre side"
    is a sequence of verified single steps rather than a diagonal across the
    carriageway.  A manoeuvre that names no side gives no reason to hug
    anything, so the nearest recommended lane stays the target.
    """
    if side > 0:
      return max(targets)
    if side < 0:
      return min(targets)
    return min(targets, key=lambda t: (abs(t - current), t))

  @staticmethod
  def _route_side(nav) -> int:
    """Side the manoeuvre pulls towards: -1 left, +1 right, 0 both/neither."""
    required = guide_action_dir_bits(_as_int(_field(nav, "guideAction", 0), 0))
    left = bool(required & DIR_LEFT)
    right = bool(required & DIR_RIGHT)
    if left and not right:
      return -1
    if right and not left:
      return 1
    return 0

  @staticmethod
  def _recommended_indices(nav, lane_info, lane_count: int) -> tuple[list[int], str]:
    """Recommended lanes as 0-based indices in the map's left-to-right frame.

    Exactly the filtering ``_relative_target`` uses, so preparation and the
    exact path can never disagree about whether the car is already where the
    route wants it: restricted lanes (公交道 / closed) are never a target, and
    the manoeuvre-direction filter is only applied when the arrows actually
    name the manoeuvre.  Returns ``(targets, reason)``; an empty list carries
    the abstain reason ("no_recommendation"/"no_target").
    """
    required = guide_action_dir_bits(_as_int(_field(nav, "guideAction", 0), 0))
    recommended = [lane for lane in lane_info
                   if _as_bool(_field(lane, "recommended", False)) and not lane_restricted(lane)]
    if not recommended:
      return [], "no_recommendation"

    matching = [lane for lane in recommended if lane_supports(lane, required)]
    if required != 0:
      if not matching:
        # Arrow markings can be stale or meaningless: lane-drop off ramps are
        # often still drawn as all-straight arrows.  When no lane anywhere on
        # the carriageway serves the manoeuvre either, the arrows contradict
        # the route itself; keep trusting the route recommendation.  Only
        # abstain when a lane *could* serve the manoeuvre but none of the
        # recommended ones does.
        if any(lane_supports(lane, required) for lane in lane_info):
          return [], "no_target"
        else:
          recommended = matching
    elif matching:
      recommended = matching

    targets = [_as_int(_field(l, "index", 0), 0) for l in recommended]
    targets = [t for t in targets if 0 <= t < lane_count]
    if not targets:
      return [], "no_target"
    return targets, ""

  @staticmethod
  def _index_window(model_v2, map_count: int) -> tuple[int, int] | None:
    """Map-frame indices the car could be in, from the camera alone.

    The camera shows the ego lane plus at most one lane either side, so against
    a wider map list the visible block can only slide across it: the ego index
    is then bounded, not known.  A bound is still enough to answer "is the car
    already on a recommended lane" -- answer yes only when the whole window
    says yes.
    """
    if model_v2 is None or map_count <= 0:
      return None
    try:
      lines = model_v2.laneLines
      probs = model_v2.laneLineProbs
    except AttributeError:
      return None
    if len(lines) < 4 or len(probs) < 4:
      return None
    if float(probs[1]) < LANE_LINE_MIN_PROB or float(probs[2]) < LANE_LINE_MIN_PROB:
      return None
    if _line_y(lines[1]) > -0.3 or _line_y(lines[2]) < 0.3:
      return None
    far_left = (float(probs[0]) >= LANE_LINE_MIN_PROB and
                _line_y(lines[0]) < -LANE_LINE_MIN_ABS_Y)
    far_right = (float(probs[3]) >= LANE_LINE_MIN_PROB and
                 _line_y(lines[3]) > LANE_LINE_MIN_ABS_Y)
    # A road edge at our own boundary means no drivable lane that side, whatever
    # the outer line estimate says, so the visible block cannot extend there.
    if LanePositionEstimator._edge_at_ego_lane(model_v2, 0, left_side=True):
      far_left = False
    if LanePositionEstimator._edge_at_ego_lane(model_v2, 1, left_side=False):
      far_right = False
    left_of_ego = 1 if far_left else 0
    visible = 1 + int(far_left) + int(far_right)
    if visible > map_count:
      # The camera sees more than the list describes (stale or shortened list):
      # the block cannot be placed inside it at all, so no bound is claimed.
      return None
    lo = left_of_ego
    hi = map_count - visible + left_of_ego
    return (lo, hi) if hi >= lo else None

  def _prep_direction(self, nav, model_v2, lane_info, lane_count: int,
                      lane_ok: bool, window: tuple[int, int] | None = None) -> tuple[int, str]:
    """Sideways preparation step while no recommendation is visually
    resolvable (the map list is missing, unmarked, or still describes a
    junction layout the road has not grown into yet).

    Returns ``(side, reason)``: side 0 with an empty reason means the map
    itself says no step is needed; side 0 with a reason means the camera
    refused the step ("edge" = a kerb is latched that side, "no_lane" = no lane
    has been seen there yet).

    The route gives the side, the camera has to show that the side is open and
    is not the road edge, so the car creeps one lane at a time toward the
    exit/turn and stops at the outer lane until the precise target becomes
    known.  "Already on a recommended lane" does not end the preparation: the
    target is the manoeuvre-side edge of the recommendation.  When the lane
    list can be lined up with what the camera sees, that check and the
    direction come from the recommendation itself; the manoeuvre side is only
    the fallback for when the list is missing or cannot be compared at all.
    """
    required = guide_action_dir_bits(_as_int(_field(nav, "guideAction", 0), 0))
    if required & DIR_LEFT:
      turn_side = -1
    elif required & DIR_RIGHT:
      turn_side = 1
    else:
      turn_side = 0

    side = turn_side
    if lane_ok and lane_info and lane_count > 0:
      targets, _ = NavLaneGuidance._recommended_indices(nav, lane_info, lane_count)
      if targets and window is not None:
        lo, hi = window
        here = (lo + hi) // 2
        # Same goal as the exact path: the manoeuvre-side edge of the
        # recommendation, not the first recommended lane we happen to touch.
        target = NavLaneGuidance._maneuver_edge_target(targets, here, turn_side)
        if target > hi:
          side = 1
        elif target < lo:
          side = -1
        else:
          # The target lies inside the block of lanes we could be in, so it
          # cannot be proved that we are not already in it -- and stepping that
          # way is exactly how a car already in the target lane walked into the
          # kerb-side strip.  Waiting for the camera to place us is the honest
          # answer.
          return 0, ""
        if turn_side != 0 and side != turn_side:
          # The recommendation wants the other way than the manoeuvre: that is
          # the same contradiction the exact path answers with "no_target", and
          # creeping sideways is not the answer to it.
          return 0, ""
    if side != 0 and lane_outside_list(side, window, lane_count):
      # Nothing the map lists lies that way -- that is the 应急车道/kerb side,
      # not a lane the route wants.
      return 0, "no_target"
    if side == 0:
      return 0, ""
    # Same two camera gates as an exact request: the lane has to be there, and
    # a kerb seen a moment ago must not be unlocked by one flickering frame.
    if self.side_blocked(side, model_v2):
      return 0, "edge"
    if not self.side_seen(side, model_v2):
      return 0, "no_lane"
    return side, ""

  @staticmethod
  def _side_open(model_v2, side: int) -> bool:
    if model_v2 is None:
      return False
    try:
      lines = model_v2.laneLines
      probs = model_v2.laneLineProbs
    except AttributeError:
      return False
    if len(lines) < 4 or len(probs) < 4:
      return False
    # Both immediate boundaries must be visible; otherwise we are straddling
    # or mid-change and any step direction would be a guess.
    if float(probs[1]) < LANE_LINE_MIN_PROB or float(probs[2]) < LANE_LINE_MIN_PROB:
      return False
    if _line_y(lines[1]) > -0.3 or _line_y(lines[2]) < 0.3:
      return False
    ego_width = _line_y(lines[2]) - _line_y(lines[1])
    if side < 0:
      if LanePositionEstimator._edge_at_ego_lane(model_v2, 0, left_side=True):
        return False  # ego lane already is the leftmost drivable lane
      gap = _line_y(lines[1]) - _line_y(lines[0])
      return (float(probs[0]) >= LANE_LINE_MIN_PROB and _line_y(lines[0]) < -LANE_LINE_MIN_ABS_Y and
              MIN_LANE_GAP <= gap <= MAX_LANE_WIDTH_MULT * ego_width)
    if LanePositionEstimator._edge_at_ego_lane(model_v2, 1, left_side=False):
      return False
    gap = _line_y(lines[3]) - _line_y(lines[2])
    return (float(probs[3]) >= LANE_LINE_MIN_PROB and _line_y(lines[3]) > LANE_LINE_MIN_ABS_Y and
            MIN_LANE_GAP <= gap <= MAX_LANE_WIDTH_MULT * ego_width)

  @staticmethod
  def _side_blocked(model_v2, side: int) -> bool:
    """Positive evidence that there is *no* lane on ``side``.

    Same geometry as ``_side_open`` but inverted and strictly evidence-based:
    it answers True only when the camera shows a road edge at our own lane
    boundary, or a strip too narrow to drive in.  Missing or low-probability
    lines mean "unknown", never "blocked", so an unmarked road cannot silence
    map guidance.
    """
    if model_v2 is None:
      return False
    try:
      lines = model_v2.laneLines
      probs = model_v2.laneLineProbs
    except AttributeError:
      return False
    if len(lines) < 4 or len(probs) < 4:
      return False
    # Both boundaries of our own lane must be seen, otherwise we cannot say
    # what lies beyond them.
    if float(probs[1]) < LANE_LINE_MIN_PROB or float(probs[2]) < LANE_LINE_MIN_PROB:
      return False
    if side < 0:
      if LanePositionEstimator._edge_at_ego_lane(model_v2, 0, left_side=True):
        return True
      if float(probs[0]) < LANE_LINE_MIN_PROB:
        return False
      return _line_y(lines[1]) - _line_y(lines[0]) < MIN_LANE_GAP
    if LanePositionEstimator._edge_at_ego_lane(model_v2, 1, left_side=False):
      return True
    if float(probs[3]) < LANE_LINE_MIN_PROB:
      return False
    return _line_y(lines[3]) - _line_y(lines[2]) < MIN_LANE_GAP

  @staticmethod
  def _approach_distance(v_ego: float, lanes: int, is_highway: bool,
                         base_prep_dist: float, lane_scale_per_lane: float) -> float:
    """Seconds-to-junction budget for a pull of ``lanes`` crossings, in metres.

    One crossing gets the base look-ahead (6 s on a highway: ~190 m at
    100 km/h, which is also roughly where an exit lane first appears).  Every
    additional crossing adds its own allowance, because it is executed as a
    separate one-lane move with a settle hold in between: a four-lane pull is
    prepared over ~500 m at 100 km/h instead of being requested 20 m before the
    junction.  ``lane_scale_per_lane`` is the user's percentage trim on that
    per-crossing allowance (50 = the designed value); ``base_prep_dist`` is an
    optional cap (0 = no cap).
    """
    if is_highway:
      base, cross_s, margin = NAV_WINDOW_HIGHWAY_S, NAV_CROSS_HIGHWAY_S, NAV_WINDOW_HIGHWAY_MARGIN
    else:
      base, cross_s, margin = NAV_WINDOW_CITY_S, NAV_CROSS_CITY_S, NAV_WINDOW_CITY_MARGIN
    scale = (lane_scale_per_lane if lane_scale_per_lane and lane_scale_per_lane > 0 else 50.0) / 50.0
    distance = v_ego * (base + max(0, lanes - 1) * cross_s * scale) + margin
    if base_prep_dist and base_prep_dist > 0:
      distance = min(distance, base_prep_dist)
    return max(NAV_LANE_MIN_DIST, min(distance, NAV_WINDOW_MAX))
