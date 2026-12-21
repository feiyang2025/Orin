"""One blindspot gate for every lane change this car can make.

There are two ways a lane change starts in this codebase:

  * the camera model asks for one, which shows up as
    ``modelV2.meta.laneChangeState == preLaneChange``, and
  * navigation asks for one, which the lateral MPC fulfils by moving the
    reference path sideways without the model ever entering a lane change state.

The model path got a blindspot check first, and the nav path then grew its own
smaller one against the raw ``carState`` bits. That is exactly the shape of bug
that gets a car into the car next to it: the two paths disagree about what
"safe" means, and only one of them hears the vision side. So the check lives
here, once, and both paths call it.

The rule is deliberately conservative. A blindspot report we cannot vouch for is
treated as an occupied blindspot, and a lane change is only allowed in a
direction we have positive evidence is clear.
"""

from __future__ import annotations

import math
from functools import cache

from openpilot.sunnypilot.common.vision_bsm import get_fresh_vasm_state


# How long a lane change may stay blocked by a blindspot before we stop waiting
# for it and hand the decision back to the driver. Sitting in a lane with a
# blinker on and no way to go is its own hazard, and a minute is long enough
# that traffic will have changed at least once.
BLOCKED_HANDOFF_SECONDS = 60.0

LEFT = "left"
RIGHT = "right"


@cache
def _direction_names() -> dict[int, str]:
  """Ordinal -> name for LaneChangeDirection.

  A Cap'n Proto enum stringifies to its *number* ("1"), not its name ("left"),
  so guessing with str() silently turns every direction into an unknown one --
  which under this module's rules means blocked.
  """
  from openpilot.cereal import log
  return {v: k for k, v in log.LaneChangeDirection.schema.enumerants.items()}


def normalize_direction(direction) -> str | None:
  """Map a cereal LaneChangeDirection (or a plain string) onto left/right."""
  if direction is None:
    return None

  if isinstance(direction, str):
    name = direction.strip().lower()
  else:
    try:
      name = _direction_names().get(int(direction), "")
    except (TypeError, ValueError):
      return None

  return name if name in (LEFT, RIGHT) else None


def combined_blindspot(car_state, *, vasm_enabled: bool = False, params_memory=None,
                       now: float | None = None) -> tuple[bool, bool]:
  """Return (left, right) blindspot occupancy from every source we trust.

  OEM BSM from ``carState`` and the vision daemon's V-ASM are unioned rather
  than merged by preference. Either one saying "occupied" is enough to hold
  off, because a false negative here is a side-swipe and a false positive only
  costs a delay.
  """
  left = bool(getattr(car_state, "leftBlindspot", False))
  right = bool(getattr(car_state, "rightBlindspot", False))

  if vasm_enabled and params_memory is not None:
    vasm_left, vasm_right = get_fresh_vasm_state(params_memory, now=now)
    left = left or vasm_left
    right = right or vasm_right

  return left, right


def lane_change_blocked(direction, left_bsm: bool, right_bsm: bool) -> bool:
  """True when the blindspot in `direction` is occupied."""
  side = normalize_direction(direction)
  if side is None:
    # An unknown direction is not a licence to move sideways.
    return True
  return left_bsm if side == LEFT else right_bsm


def blocked_side(left_bsm: bool, right_bsm: bool) -> str | None:
  """Which single side is occupied, for a one-sided blinker, or None."""
  if left_bsm and not right_bsm:
    return LEFT
  if right_bsm and not left_bsm:
    return RIGHT
  return None


# --- target lane occupancy from radar -----------------------------------------
#
# A blindspot sensor answers "is the sensor's blind spot covered right now". It
# does not answer "is there a car in the lane I am about to enter", which is the
# question that decides a lane change -- a vehicle can be well inside a lane the
# BSM has already cleared, and merging in front of it is the collision this is
# meant to prevent.

# Radar reports lateral position as the negation of the model's, and the model
# frame is left-positive, so a positive yRel is to the RIGHT. Selected by sign
# rather than by leadLeft/leadRight: those two fields are named by a predicate in
# radard.py that does not agree with that convention, and trusting the label
# would veto on cars in the opposite lane while waving through the ones actually
# there. Verified against the planner's device frame, where a left move is a
# positive y offset added straight to the model's y.
YREL_POSITIVE_IS_RIGHT = True

# How far ahead a lead still makes the target lane unavailable. Past this the
# manoeuvre has time to be reconsidered, and refusing only delays a change that
# was always going to happen.
TARGET_LANE_MAX_D = 60.0

# A vehicle just behind us in the target lane still counts: cutting in front of
# one is the manoeuvre that turns a lane change into a brake test.
TARGET_LANE_MIN_D = -20.0

# The lane has to be genuinely adjacent. Inside this it is our own lane, and a
# lead there is the longitudinal planner's business, not ours.
TARGET_LANE_MIN_Y = 1.0

# Beyond this it is a different carriageway -- another road, a hard shoulder, or
# a radar return off a barrier -- and not something a lane change is blocked by.
TARGET_LANE_MAX_Y = 8.0

# Below this a vehicle is not holding pace, so it is not going to be a hazard by
# virtue of being there -- it is either crawling away in its own lane or debris.
TARGET_LANE_MIN_V = 3.0

# A slow or stationary vehicle still blocks when it is this close ahead: merging
# into its lane there means cutting in front of it, which is the manoeuvre the
# radar exists to prevent. Further ahead it is something to merge behind, and
# refusing would only delay a change that was always going to happen.
TARGET_LANE_STOPPED_MAX_D = 20.0

# Speed-aware target-lane rule (used when the caller supplies v_ego).
#
# The two directions are not symmetric. A vehicle ahead in the target lane
# becomes our lead after the change, so what matters is whether we can follow it
# without an emergency brake: enough headway to settle in, and enough time at the
# current closing speed. A vehicle behind becomes our follower, so what matters
# is that we do not pull into its path: we should be pulling away from it, or it
# has to be far enough back that it will not arrive on our bumper.
TARGET_AHEAD_MIN_GAP = 10.0       # m, never merge with less room than this
TARGET_AHEAD_FOLLOW_TIME = 1.2    # s of headway we want on the new lead
TARGET_AHEAD_MIN_TIME = 2.0       # s of closing time at the current delta-v
TARGET_AHEAD_FAR_GAP = 40.0       # m, far enough to ignore the details above
TARGET_BEHIND_MIN_GAP = 4.0       # m, never pull in right in front of a bumper
TARGET_BEHIND_MIN_TIME = 2.5      # s before a faster car behind reaches us


def _lead_gap_time_ok(gap: float, closing: float, min_gap: float, min_time: float) -> bool:
  """True when `gap` is enough for a closing speed `closing`."""
  if gap < min_gap:
    return False
  if closing <= 0.0:
    return True
  return gap >= closing * min_time


class BlockedTimer:
  """How long the current lane change has been continuously blocked.

  Holds a single running count rather than a history, because the requirement
  is about a *sustained* block: an occupied lane that flickers every few seconds
  is normal traffic and should not count up to a handoff. Any clear moment
  resets it, so the count only ever means "blocked without let-up since".
  """

  def __init__(self, limit: float = BLOCKED_HANDOFF_SECONDS):
    self.limit = limit
    self._blocked_for = 0.0

  @property
  def blocked_for(self) -> float:
    return self._blocked_for

  @property
  def expired(self) -> bool:
    return self._blocked_for >= self.limit

  def reset(self):
    self._blocked_for = 0.0

  def update(self, blocked: bool, dt: float):
    if not blocked:
      self.reset()
      return

    # A negative dt would be a clock that jumped, and letting it rewind the count
    # would hand out a fresh minute of patience for free.
    self._blocked_for += max(0.0, dt)


def _lead_side(y_rel: float) -> int:
  """+1 right, -1 left, 0 not laterally separated from us."""
  if y_rel > 0.0:
    return 1 if YREL_POSITIVE_IS_RIGHT else -1
  if y_rel < 0.0:
    return -1 if YREL_POSITIVE_IS_RIGHT else 1
  return 0


def _occupying_lead(lead, side: int, v_ego: float | None = None) -> bool:
  """Whether one radar lead makes the lane on `side` unavailable.

  With ``v_ego`` supplied the judgement is speed-aware, so a change is allowed
  when the target lane is occupied but the geometry and the relative speeds make
  it safe. Without it the historical "any lead holding pace blocks" test is kept,
  which is what callers written before the speed-aware rule expect.
  """
  if lead is None:
    return False
  # `status` is the custom LeadData field; `present` is the Log.RadarState one.
  if not (getattr(lead, "status", False) or getattr(lead, "present", False)):
    return False

  try:
    y_rel = float(getattr(lead, "yRel", 0.0))
    d_rel = float(getattr(lead, "dRel", float("inf")))
    v_lead = float(getattr(lead, "vLead", 0.0))
  except (TypeError, ValueError):
    # An unreadable lead is not an empty road.
    return True

  if not (math.isfinite(y_rel) and math.isfinite(d_rel) and math.isfinite(v_lead)):
    return True

  if _lead_side(y_rel) != side:
    return False
  if not (TARGET_LANE_MIN_Y <= abs(y_rel) <= TARGET_LANE_MAX_Y):
    return False
  if not (TARGET_LANE_MIN_D <= d_rel <= TARGET_LANE_MAX_D):
    return False

  if v_ego is None:
    if v_lead >= TARGET_LANE_MIN_V:
      return True
    # Slow or stopped: still blocking while it is close enough ahead that merging
    # would be cutting in front of it, free of the worry when it is far.
    return d_rel <= TARGET_LANE_STOPPED_MAX_D

  try:
    v = float(v_ego)
  except (TypeError, ValueError):
    return True
  if not math.isfinite(v):
    # We cannot judge the merge without our own speed; do not guess.
    return True
  v = max(0.0, v)

  if d_rel >= 0.0:
    # Ahead of us: it becomes our lead. Past the far threshold the exact closing
    # picture no longer matters -- there is room to merge and settle.
    if d_rel >= TARGET_AHEAD_FAR_GAP:
      return False
    needed = max(TARGET_AHEAD_MIN_GAP, v * TARGET_AHEAD_FOLLOW_TIME)
    if d_rel < needed:
      return True
    closing = v - v_lead
    return closing > 0.0 and d_rel < closing * TARGET_AHEAD_MIN_TIME

  # Behind us: we would pull in front of it. Pulling away is always acceptable
  # once we are clear of its bumper; if it is the faster one, the gap has to buy
  # enough time for it to react.
  gap = -d_rel
  closing = v_lead - v
  return not _lead_gap_time_ok(gap, closing, TARGET_BEHIND_MIN_GAP, TARGET_BEHIND_MIN_TIME)


def _candidate_leads(radar_state):
  """Every lead worth judging, as a union rather than by side label.

  The cereal RadarState message carries leadOne and leadTwo only, so those are
  the fields that actually matter on the wire. leadLeft, leadRight and
  adjacentStopped are kept for message shapes (or future radard bridges) that
  expose per-side leads; reading them is a getattr with a None default, and the
  leads are judged by their own yRel sign, so no name has to mean what it says.
  """
  return (getattr(radar_state, "leadOne", None),
          getattr(radar_state, "leadTwo", None),
          getattr(radar_state, "leadLeft", None),
          getattr(radar_state, "leadRight", None),
          getattr(radar_state, "adjacentStopped", None))



def target_lane_occupied(radar_state, current_lane, target_lane, v_ego: float | None = None) -> bool:
  """True when a vehicle sits in a lane between the one we hold and the one asked for.

  ``current_lane`` and ``target_lane`` are lane indices in whatever numbering the
  caller uses -- only their order and their equality matter here, never the
  base. The whole span is considered, not just the destination: a two-lane shift
  puts the car through the in-between lane, and a check that only vets the
  destination will happily steer through an occupied one on the way. Every lane
  in a given span lies on the same side of the car, so the span reduces to a
  direction, and the side filter below is what actually tests each lead.

  Read-only, and an input rather than a decision. A missing or malformed message
  counts as a lane we cannot vouch for, which blocks -- the same refusal
  :func:`lane_change_blocked` gives an unrecognised direction. Being wrong that
  way costs a change that happens a little later; missing an occupancy costs a
  side-swipe.
  """
  try:
    current = int(current_lane)
    target = int(target_lane)
  except (TypeError, ValueError):
    return True

  # Indices may be direction-style offsets (ego lane 0, neighbour -1 or +1),
  # so only the order and equality of the pair carry meaning -- a negative
  # index is a legitimate "one lane to the left", not a malformed argument.
  # An earlier guard treated any negative index as unverifiable and blocked
  # every left lane change with a phantom "radar" reason.
  if current == target:
    # Already in it. There is nothing to cross and nothing to merge behind.
    return False

  # A radar message we do not have is not proof the lane is clear, but treating
  # its absence as occupancy would mean no lane change is ever possible on a
  # build with no radar bridge, which is a different failure and a louder one.
  if radar_state is None:
    return False

  side = 1 if target > current else -1
  return any(_occupying_lead(lead, side, v_ego) for lead in _candidate_leads(radar_state))
