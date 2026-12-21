"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from __future__ import annotations

MAX_NAV_LIMIT_KPH = 200.0
# A value that just changed may belong to the new road even if the navigation
# source reports the road name one packet later. Keep such a fresh value across
# a road-key change; a value that has been stable is the one we retire.
ROAD_KEY_GRACE_S = 2.5


class NavLimitFreshness:
  """Track a navigation speed limit together with the road it belongs to.

  The phone navigation app keeps repeating the last speed limit while the
  route data is unchanged. A road change (a turn, a U-turn, leaving a named
  road, ...) does not necessarily produce a new speed-limit value, so a
  timestamp-only freshness check can keep a limit from the previous road alive
  indefinitely. This helper remembers the road identity that was current when
  the value was accepted. If the road changes while the navigation repeats the
  same value, the value is invalidated and vision can take over.

  A value that actually changes on the new road is accepted normally. Once a
  repeated value has been invalidated for a road, it stays invalid until the
  navigation reports a different value; this prevents a 1 Hz keep-alive packet
  from immediately re-validating the stale number.
  """

  def __init__(self):
    self.value_kph = 0
    self.road_key = ""
    self.valid = False
    self.updated_at = 0.0
    self.value_changed_at = 0.0

  @staticmethod
  def normalize_road_key(*names: str | None) -> str:
    parts: list[str] = []
    for name in names:
      if name is None:
        continue
      text = " ".join(str(name).strip().split())
      if not text or text.lower() == "null":
        continue
      if text not in parts:
        parts.append(text)
    return "|".join(parts)

  def update(self, value_kph, road_key: str, now: float) -> None:
    try:
      value = int(round(float(value_kph)))
    except (TypeError, ValueError):
      return
    if not 0 < value <= MAX_NAV_LIMIT_KPH:
      return

    road_key = self.normalize_road_key(road_key)

    # Without road identity fall back to the old timestamp-only behaviour; we
    # cannot prove the value belongs to another road. However, if the value has
    # already been invalidated for a known road, an empty-key keep-alive must
    # not resurrect it; otherwise a second nav source could undo the check.
    if not road_key:
      if value != self.value_kph:
        self.value_kph = value
        self.value_changed_at = now
        self.updated_at = now
        self.valid = True
      elif self.valid or not self.road_key:
        self.updated_at = now
        self.valid = True
      return

    if not self.road_key:
      self.road_key = road_key
      self.value_kph = value
      self.value_changed_at = now
      self.updated_at = now
      self.valid = True
      return

    if road_key != self.road_key:
      self.road_key = road_key
      if value != self.value_kph:
        self.value_kph = value
        self.value_changed_at = now
        self.updated_at = now
        self.valid = True
      elif now - self.value_changed_at <= ROAD_KEY_GRACE_S:
        # The value was just updated, but the navigation reported the road name
        # one packet later. It belongs to the new road, not the old one.
        self.updated_at = now
        self.valid = True
      else:
        # The road changed but navigation is repeating the previous road's
        # limit. Keep value_kph for comparison but stop publishing it.
        self.valid = False
        self.updated_at = 0.0
      return

    if value != self.value_kph:
      self.value_kph = value
      self.value_changed_at = now
      self.updated_at = now
      self.valid = True
    elif self.valid:
      self.updated_at = now
    # Same road + same value + already invalid: keep it invalid until the value
    # changes. Vision is the active source meanwhile.

  def get(self, now: float, max_age: float) -> int:
    if self.valid and self.value_kph > 0 and now - self.updated_at <= max_age:
      return self.value_kph
    return 0
