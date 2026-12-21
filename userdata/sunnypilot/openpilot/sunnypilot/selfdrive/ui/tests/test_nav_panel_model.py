"""
Copyright (c) 2021-, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.

build_lane_view 无界面单测: 数据整理只吃普通对象(或 capnp reader), 不依赖 raylib。
"""
from types import SimpleNamespace

from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.selfdrive.controls.lib.nav_lane_guidance import (
  DIR_BUS, DIR_LEFT, DIR_STRAIGHT)
from openpilot.sunnypilot.selfdrive.ui.nav_panel_model import build_info_card, build_lane_view, build_route_text

GO_STRAIGHT, TURN_LEFT, TURN_RIGHT = 8, 1, 2
AHEAD, LEFT, RIGHT, BUS = 0, 1, 3, 21
FREEWAY, CITY = 0, 9


def nav_ok(**kw):
  base = dict(valid=True, ts=100.0, guideAction=TURN_LEFT, distanceToNextGuidance=123.0,
              roadClass=FREEWAY, numberOfLanes=3, laneActions=[LEFT, AHEAD, AHEAD],
              highlightLane=[True, False, False])
  base.update(kw)
  return SimpleNamespace(**base)


def noa(**kw):
  base = dict(egoLane=2, targetLane=0, lanesToCross=2, reason="visual", virtualBlinker=1,
              blocked=False, blockReason="", direction=-1)
  base.update(kw)
  return SimpleNamespace(**base)


class TestBuildLaneView(OpenpilotTestCase):
  def test_happy_path(self):
    v = build_lane_view(nav_ok(), noa(), now=100.2)
    assert v.nav_ok
    assert v.guide_text and v.dist_text == "123 m" and v.road_class_text
    assert [c.bits for c in v.lanes] == [DIR_LEFT, DIR_STRAIGHT, DIR_STRAIGHT]
    assert v.lanes[0].recommended and not v.lanes[1].recommended
    assert v.ego_lane == 2 and v.target_lane == 0 and v.lanes_to_cross == 2
    assert v.attention_dir == -1 and not v.blocked
    assert v.status_text  # reason 文案已本地化, 非空即可(语言环境不确定)

  def test_stale_nav_clears_lanes(self):
    v = build_lane_view(nav_ok(ts=90.0), noa(), now=100.2)
    assert not v.nav_ok and v.lanes == []
    assert v.status_text  # stale 文案

  def test_no_feeds(self):
    v = build_lane_view(None, None, now=1.0)
    assert not v.nav_ok and v.status_text
    v = build_lane_view(None, noa(), now=1.0)
    assert v.status_text  # 决策端还在说话, 但导航数据断了, 以 stale 文案为准

  def test_need_proof_blinks_right(self):
    v = build_lane_view(nav_ok(), noa(reason="need_proof", direction=1, virtualBlinker=0), now=100.2)
    assert v.attention_dir == 1

  def test_blocked_text(self):
    v = build_lane_view(nav_ok(), noa(blocked=True, blockReason="bsm"), now=100.2)
    assert v.blocked and v.block_text

  def test_bus_lane_cell_restricted(self):
    n = nav_ok(numberOfLanes=2, laneActions=[AHEAD, BUS], highlightLane=[False, True])
    v = build_lane_view(n, None, now=100.2)
    assert v.lanes[1].restricted and v.lanes[1].bits & DIR_BUS

  def test_unknown_action_dim_cell(self):
    n = nav_ok(numberOfLanes=1, laneActions=[255], highlightLane=[False])
    v = build_lane_view(n, None, now=100.2)
    assert v.lanes[0].bits == 0

  def test_road_class_labels(self):
    assert build_lane_view(nav_ok(roadClass=CITY), None, now=100.2).road_class_text == "城市道路"
    assert build_lane_view(nav_ok(roadClass=FREEWAY), None, now=100.2).road_class_text == "高速"

  def test_guide_straight_no_side_attention(self):
    n = nav_ok(guideAction=GO_STRAIGHT)
    v = build_lane_view(n, noa(reason="in_lane", virtualBlinker=0, direction=0), now=100.2)
    assert v.attention_dir == 0


def hd(**kw):
  base = dict(valid=True, longitude=122.190128, latitude=30.064662, altitude=2.3,
              heading=0.0, laneValid=True, laneId=9)
  base.update(kw)
  return SimpleNamespace(**base)


class TestBuildInfoCard(OpenpilotTestCase):
  def test_valid_hd_localization(self):
    c = build_info_card(hd(), speed_kmh=42.6, dest=None)
    vals = {r.label: r.value for r in c.rows}
    assert c.rows[0].value == "42 km/h"
    assert vals["经度"] == "122.190128" and vals["纬度"] == "30.064662"
    assert vals["海拔"] == "2.3 m" and vals["航向"] == "90°"  # 东零 -> 北零顺时针
    fix = next(r for r in c.rows if r.label == "定位")
    assert fix.value == "OK" and fix.emphasis == 1
    assert vals["车道"] == "9"

  def test_no_hd_localization(self):
    c = build_info_card(None, speed_kmh=0.0, dest=None)
    fix = next(r for r in c.rows if r.label == "定位")
    assert fix.emphasis == 2 and fix.value != "OK"
    assert all(r.value == "--" for r in c.rows if r.label in ("经度", "纬度", "海拔", "航向"))

  def test_invalid_hd_like_missing(self):
    c = build_info_card(hd(valid=False, laneValid=False), speed_kmh=5.0, dest=None)
    assert next(r for r in c.rows if r.label == "定位").emphasis == 2

  def test_imperial_speed(self):
    c = build_info_card(hd(), speed_kmh=100.0, dest=None, metric=False)
    assert "mph" in c.rows[0].value

  def test_dest_text(self):
    c = build_info_card(hd(), 0.0, {"state": "sent", "lat": 30.25, "lon": 120.16})
    assert "120.16" in c.dest_text and c.dest_text  # 坐标 + 已下发后缀(语言环境不确定)
    c = build_info_card(hd(), 0.0, {"state": "sent", "name": "旺角山"})
    assert "旺角山" in c.dest_text
    c = build_info_card(hd(), 0.0, {"state": "error", "lat": 0.0, "lon": 0.0})
    assert c.dest_text  # error 也有文案(lat/lon 全 0 时显示名字或坐标?)

  def test_dest_absent(self):
    assert build_info_card(hd(), 0.0, None).dest_text == ""
    assert build_info_card(hd(), 0.0, {}).dest_text == ""


class TestBuildRouteText(OpenpilotTestCase):
  def test_none_or_single_route_empty(self):
    assert build_route_text(None) == ""
    assert build_route_text(SimpleNamespace(routeCount=0, routeSelected=0, routeReq=0)) == ""
    assert build_route_text(SimpleNamespace(routeCount=1, routeSelected=5, routeReq=0)) == ""

  def test_multi_route_shows_count_and_current(self):
    nav = SimpleNamespace(routeCount=3, routeSelected=101, routeReq=0)
    t = build_route_text(nav)
    assert "3" in t and "101" in t

  def test_pending_switch_shown(self):
    nav = SimpleNamespace(routeCount=2, routeSelected=10, routeReq=11)
    assert "11" in build_route_text(nav)

  def test_no_pending_when_req_matches_selected(self):
    nav = SimpleNamespace(routeCount=2, routeSelected=11, routeReq=11)
    t = build_route_text(nav)
    assert t.count("11") == 1

  def test_lane_view_carries_route_text(self):
    nav = SimpleNamespace(valid=True, ts=100.0, guideAction=8, distanceToNextGuidance=50.0,
                          roadClass=9, numberOfLanes=0, laneActions=[], highlightLane=[],
                          routeCount=2, routeSelected=7, routeReq=0)
    v = build_lane_view(nav, None, now=100.2)
    assert "7" in v.route_text
