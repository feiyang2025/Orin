"""Track web routes in travel order using the WGS84 geometry saved at planning time."""
from __future__ import annotations

import math
import time
from bisect import bisect_left

METRES = 111195.0


def valid_fix(gps: dict | None) -> bool:
  if not gps or not gps.get("fix"):
    return False
  try:
    lat, lon = float(gps["latitude"]), float(gps["longitude"])
    ts = float(gps.get("ts", 0))
    if ts > 1e11:
      ts /= 1000
    return (abs(lat) <= 90 and abs(lon) <= 180 and (lat != 0 or lon != 0)
            and (not ts or -1 <= time.time() - ts <= 2))
  except (ValueError, TypeError, KeyError):
    return False


class RouteProgress:
  """A cursor belongs to one route. Never jump to a later nearby crossing or rewind a turn."""

  def __init__(self):
    self.key = None
    self.index = 0
    self.progress = 0.0
    self.edges = []
    self.ends = []
    self.last_fix = None
    self.missing = False

  def _xy(self, point):
    return ((float(point[1]) - self.lon) * self.scale, (float(point[0]) - self.lat) * METRES)

  def _build(self, route, gps):
    self.index = 0
    self.progress = 0.0
    self.last_fix = None
    self.missing = False
    self.edges = []
    self.ends = []
    steps = route["steps"]
    # Old saved routes contain only endpoints. Anchor their first leg at the first good fix.
    origin = route.get("originWgs") or [gps["latitude"], gps["longitude"]]
    self.lat, self.lon = map(float, origin)
    self.scale = METRES * math.cos(math.radians(self.lat))
    x = y = total = 0.0
    for st in steps:
      start = len(self.edges)
      length = 0.0
      for point in (st.get("shapeWgs") or []) + [st["endWgs"]]:
        nx, ny = self._xy(point)
        dx, dy = nx - x, ny - y
        size = math.hypot(dx, dy)
        if not math.isfinite(size):
          raise ValueError("invalid route point")
        if size < 0.1:
          continue
        self.edges.append((x, y, dx / size, dy / size, size, length, math.degrees(math.atan2(dx, dy))))
        length += size
        x, y = nx, ny
      # Preserve the routing service's actual road length on simplified polylines.
      road = float(st.get("distance") or length)
      if not math.isfinite(road) or road <= 0 or length == 0:
        road = length
      for j in range(start, len(self.edges)):
        ax, ay, ux, uy, size, offset, heading = self.edges[j]
        self.edges[j] = (total + road * offset / length, ax, ay, ux, uy, size, road / length, heading)
      total += road
      self.ends.append(total)

  def update(self, route, gps):
    if not route or not route.get("active") or not route.get("steps"):
      self.key = None
      return None
    if not valid_fix(gps):
      self.missing = True
      return None
    steps = route["steps"]
    key = (route.get("ts"), len(steps), steps[0].get("endWgs"), steps[-1].get("endWgs"))
    if key != self.key:
      self.key = None
      self._build(route, gps)
      self.key = key
    if not self.edges:
      return None

    x, y = self._xy((gps["latitude"], gps["longitude"]))
    speed = max(0.0, float(gps.get("speed") or 0))
    bearing = gps.get("bearing")
    moved = 0 if self.last_fix is None else math.hypot(x - self.last_fix[0], y - self.last_fix[1])
    # Limit forward search at crossings. An implausible jump must not consume future steps.
    ahead = 45.0 if self.last_fix is None else min(145.0, max(30.0, moved * 1.6 + 12, speed * 1.5))
    # A restarted bridge may already be midway down a long road. Reacquire only on
    # measured geometry, and reject ambiguous matches at crossings or parallel roads.
    reacquire = bool(route.get("originWgs")) and (self.last_fix is None or self.missing)
    matches = []
    best = None
    start = max(0, bisect_left(self.edges, (self.progress - 10,)) - 1)
    for i in range(start, len(self.edges)):
      offset, ax, ay, ux, uy, size, scale, heading = self.edges[i]
      if not reacquire and offset > self.progress + ahead:
        break
      along = min(size, max(0.0, (x - ax) * ux + (y - ay) * uy))
      pos = offset + along * scale
      if pos < self.progress - 10 or (not reacquire and pos > self.progress + ahead):
        continue
      error = math.hypot(x - ax - along * ux, y - ay - along * uy)
      if error > 22:
        continue
      angle = 0.0
      if speed > 2 and bearing is not None:
        angle = abs((heading - float(bearing) + 180) % 360 - 180)
        if angle > 110:
          continue
      if reacquire:
        if error <= 8:
          matches.append((error + angle / 14, pos))
        if pos > self.progress + ahead:
          continue
      score = error + angle / 14 + abs(pos - self.progress - moved) * 0.10
      candidate = (score, pos)
      if best is None or candidate < best:
        best = candidate
    if reacquire and matches and (best is None or best[0] > 8):
      chosen = min(matches)
      if not any(abs(pos - chosen[1]) > 30 and score < chosen[0] + 4 for score, pos in matches):
        best = chosen
    if best is None:
      self.missing = True
      return None
    self.missing = False
    self.progress = max(self.progress, best[1])
    self.last_fix = x, y
    # Wait for evidence of travel on the outgoing segment, not a radius around the intersection.
    while self.index + 1 < len(steps) and self.progress >= self.ends[self.index] + min(3, (self.ends[self.index + 1] - self.ends[self.index]) / 2):
      self.index += 1
    remaining = max(0.0, self.ends[-1] - self.progress)
    distance = max(0.0, self.ends[self.index] - self.progress)
    end = steps[-1]["endWgs"]
    ex, ey = self._xy(end)
    arrived = self.index == len(steps) - 1 and remaining <= 8 and math.hypot(x - ex, y - ey) <= 10
    return self.index, distance, remaining, arrived
