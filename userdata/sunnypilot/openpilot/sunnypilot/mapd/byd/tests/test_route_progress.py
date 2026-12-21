"""Offline regression cases for web navigation. No camera, MFR, or network required."""
import math
import time
import unittest
from types import SimpleNamespace

from openpilot.sunnypilot.mapd.byd.bridge import fill_web_nav_info
from openpilot.sunnypilot.mapd.byd.route_progress import RouteProgress


def point(east, north):
  return [30 + north / 111195, 110 + east / (111195 * math.cos(math.radians(30)))]


def route(*legs, ts=1):
  return {"active": True, "ts": ts, "originWgs": point(0, 0), "steps": [
    {"endWgs": point(x, y), "action": action, "distance": distance, "road": f"路{i}"}
    for i, (x, y, action, distance) in enumerate(legs)
  ]}


class TestRouteProgress(unittest.TestCase):
  def setUp(self):
    self.cursor = RouteProgress()
    self.plan = route((0, 100, "左转", 100), (-200, 100, "右转", 200))

  def step(self, x, y, **kwargs):
    lat, lon = point(x, y)
    gps = {"fix": True, "latitude": lat, "longitude": lon, "ts": time.time() * 1000, **kwargs}
    msg = SimpleNamespace()
    self.extra = fill_web_nav_info(self.plan, gps, msg, self.cursor)
    return msg

  def test_no_early_turn_or_rewind(self):
    for x, y, action, distance in [(0, 0, 1, 100), (0, 70, 1, 30), (0, 80, 1, 20),
                                    (0, 99, 1, 1), (-20, 100, 2, 180), (-30, 100, 2, 170)]:
      msg = self.step(x, y)
      self.assertEqual(msg.guideAction, action)
      self.assertAlmostEqual(msg.distanceToNextGuidance, distance, places=1)
      self.assertEqual(self.extra["nextRoad"], "路1" if action == 1 else "")

  def test_loop_stays_on_first_leg(self):
    self.plan = route((0, 100, "右转", 100), (40, 100, "右转", 40), (40, 0, "左转", 100))
    msg = self.step(0, 0)
    self.assertEqual(msg.guideAction, 2)
    self.assertEqual(round(msg.distanceToDestination), 240)

  def test_invalid_fix_stale_offroute_and_recovery(self):
    self.step(0, 0)
    self.assertFalse(self.step(0, 20, fix=False).valid)
    self.assertFalse(self.step(0, 20, ts=time.time() - 10).valid)
    self.assertFalse(self.step(0, 20, speed=6, bearing=180).valid)
    self.assertFalse(self.step(100, 20).valid)
    self.assertTrue(self.step(0, 25).valid)
    self.plan["active"] = False
    self.assertFalse(self.step(0, 25).valid)

  def test_bend_and_new_route(self):
    self.plan = route((50, 50, "驶出环岛", 100))
    self.plan["steps"][0]["shapeWgs"] = [point(0, 0), point(0, 50), point(50, 50)]
    self.assertEqual(round(self.step(0, 20).distanceToNextGuidance), 80)
    self.assertEqual(self.step(25, 50).guideAction, 0)
    self.assertTrue(self.extra["exitRing"])
    self.plan = route((0, 80, "靠右", 80), ts=2)
    self.assertEqual(self.step(0, 0).guideAction, 10)
    self.assertEqual(self.step(0, 78).guideAction, 20)

  def test_reacquire_after_bridge_restart_or_lost_fix(self):
    self.assertEqual(round(self.step(-70, 100).distanceToNextGuidance), 130)
    self.assertFalse(self.step(-75, 100, fix=False).valid)
    self.assertEqual(round(self.step(-150, 100).distanceToNextGuidance), 50)

  def test_old_endpoint_only_route(self):
    del self.plan["originWgs"]
    self.assertEqual(self.step(0, 0).guideAction, 1)
    self.assertEqual(round(self.step(0, 80).distanceToNextGuidance), 20)


if __name__ == "__main__":
  unittest.main()
