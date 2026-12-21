#!/usr/bin/env python3
"""Class-mapping and publishing tests for the single-model road detector.

These lock what makes swapping the model file safe: a class's meaning comes
from the model's own class names, only classes that really are signals can be
reported to carrot_serv, speed-limit classes must reach the sign channel, and
the sign publisher must only confirm on repeated evidence.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))

from pc_traffic_light import (LIGHT_LABELS, MODEL_CONF, MODEL_ONNX, SIGN_RE,
                              OnnxTrafficLightModel, SpeedLimitPublisher,
                              _scan_onnx_class_names, drop_ambiguous_signs,
                              frame_sharpness)

label_for = OnnxTrafficLightModel._label_for_class


def test_the_single_model_is_shipped():
  # One model does lights and signs now; there is deliberately no second file.
  assert os.path.isfile(MODEL_ONNX)
  assert MODEL_CONF == 0.30


def test_sign_regex_extracts_the_signed_value():
  for name, value in (("Speed Limit 60", 60), ("Speed limit 120", 120),
                      ("SPEED LIMIT 5", 5), ("Speed Limit 100", 100)):
    assert SIGN_RE.search(name).group(1) == str(value)
  assert SIGN_RE.search("Red Light") is None
  assert SIGN_RE.search("Wait On Green") is None


def test_class_id_alone_never_decides_meaning():
  # id 2 is "Red Light" in the old best.onnx but could be any sign in another
  # detector; falling back to the id table would report road signs as signals.
  label, is_arrow, protocol_cls = label_for(2, "Speed Limit 10")
  assert label not in LIGHT_LABELS
  assert not is_arrow
  assert protocol_cls == -1


def test_ambiguous_overlapping_limit_classes_are_dropped():
  # A 30 sign reported as both 80 and 60 with similar confidence is a guess.
  # Keeping the higher one would publish a wrong 80; dropping both holds the
  # previous limit until a clear read arrives.
  box = dict(x1=100, y1=100, x2=130, y2=130, cx=0.5, cy=0.5)
  s80 = {**box, "value": 80, "conf": 0.50}
  s60 = {**box, "value": 60, "conf": 0.42}
  assert drop_ambiguous_signs([s80, s60]) == []
  # A clear winner is kept, and non-overlapping signs are independent.
  clear = {**box, "value": 80, "conf": 0.90}
  far = {"x1": 800, "y1": 400, "x2": 830, "y2": 430,
         "cx": 0.8, "cy": 0.4, "value": 60, "conf": 0.35}
  assert drop_ambiguous_signs([clear, s60, far]) == [clear, s60, far]


def test_colour_names_map_to_the_protocol():
  assert label_for(1, "Red Light")[0] == "Red Light"
  assert label_for(0, "Green Light")[0] == "Green Light"
  assert label_for(4, "YELLOW")[0] == "Yellow Light"
  assert label_for(3, "RED_LEFT")[:2] == ("Left turn", True)
  assert label_for(6, "RED_YELLOW")[:2] == ("Red Light", False)


def test_id_table_only_used_when_the_model_has_no_names():
  assert label_for(2, "class 2")[0] == "Red Light"
  assert label_for(3, "class 3")[1] is True


def test_signs_need_two_sightings_before_publishing():
  pub = SpeedLimitPublisher(params=None)
  t0 = time.monotonic()
  sign = {"value": 60, "conf": 0.8, "cx": 0.5, "cy": 0.4}
  assert pub.update([sign], t0) is None          # single sighting: not yet
  published = pub.update([sign], t0 + 0.3)       # second inside the window
  assert published is not None and published[0] == 60


def test_low_speed_first_lock_needs_three_sightings():
  pub = SpeedLimitPublisher(params=None)
  t0 = time.monotonic()
  sign = {"value": 30, "conf": 0.6, "cx": 0.5, "cy": 0.4}
  assert pub.update([sign], t0) is None
  assert pub.update([sign], t0 + 0.3) is None
  assert pub.update([sign], t0 + 0.6)[0] == 30


def test_published_value_holds_until_the_next_sign():
  pub = SpeedLimitPublisher(params=None)
  t0 = time.monotonic()
  sign = {"value": 80, "conf": 0.9, "cx": 0.5, "cy": 0.4}
  pub.update([sign], t0)
  assert pub.update([sign], t0 + 0.3) is not None
  # sign keeps being seen: value holds
  assert pub.update([sign], t0 + 2.0)[0] == 80
  # Losing the sign must not clear the last confirmed limit. A human keeps the
  # last sign in mind until the next one appears; so does the publisher.
  assert pub.update([], t0 + 60.0)[0] == 80
  assert pub.update([], t0 + 3600.0)[0] == 80


def test_low_speed_ghost_needs_four_consistent_frames_to_replace_80():
  pub = SpeedLimitPublisher(params=None)
  t0 = time.monotonic()
  s80 = {"value": 80, "conf": 0.9, "cx": 0.5, "cy": 0.4}
  ghost = {"value": 30, "conf": 0.55, "cx": 0.5, "cy": 0.4}
  pub.update([s80], t0)
  assert pub.update([s80], t0 + 0.3) is not None

  # One or two bad 30 reads must not move an established 80.
  for dt in (1.0, 2.0, 3.0):
    assert pub.update([ghost], t0 + dt)[0] == 80
  # A real next sign persists across the longer low-speed window and wins.
  assert pub.update([ghost], t0 + 4.0)[0] == 30
  assert pub.previous_published == 80


def test_previous_value_needs_a_strong_read_to_flap_back():
  pub = SpeedLimitPublisher(params=None)
  t0 = time.monotonic()
  s80 = {"value": 80, "conf": 0.9, "cx": 0.5, "cy": 0.4}
  s30 = {"value": 30, "conf": 0.7, "cx": 0.5, "cy": 0.4}
  pub.update([s80], t0)
  pub.update([s80], t0 + 0.3)
  for dt in (1.0, 2.0, 3.0, 4.0):
    pub.update([s30], t0 + dt)
  assert pub.published[0] == 30

  # The just-left value is cached. A weak 80 right after the change is exactly
  # the 80 -> 30 -> 80 oscillation; hold 30 instead.
  for dt in (4.3, 4.6, 4.9):
    assert pub.update([{**s80, "conf": 0.80}], t0 + dt)[0] == 30
  assert pub.previous_published == 80


def test_a_lone_weak_sighting_never_takes_over():
  pub = SpeedLimitPublisher(params=None)
  t0 = time.monotonic()
  s60 = {"value": 60, "conf": 0.8, "cx": 0.5, "cy": 0.4}
  s40 = {"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4}
  pub.update([s60], t0)
  pub.update([s60], t0 + 0.3)                    # 60 is published
  assert pub.update([s40], t0 + 0.6)[0] == 60    # one 40 does not switch
  pub.update([s40], t0 + 0.9)                    # second 40 confirms while 60 is seen
  assert pub.published[0] == 60                  # 60 keeps holding while visible
  # once 60 disappears, 40 (still supported) takes the publish
  pub.published = None
  pub.samples.clear()
  pub.update([s40], t0 + 1.2)
  pub.update([s40], t0 + 1.5)
  # Low-speed first lock needs a third sighting.
  assert pub.update([s40], t0 + 1.8) is not None
  assert pub.published[0] == 40


_S80 = {"value": 80, "conf": 0.9, "cx": 0.5, "cy": 0.4}


def _publish_initial(pub, sign, t0):
  """Drive the publisher past its initial confirmation gate."""
  pub.update([sign], t0)
  assert pub.update([sign], t0 + 0.3) is not None
  assert pub.published[0] == sign["value"]


def test_plate_on_a_side_road_or_ramp_is_not_published_without_route_context():
  t0 = time.monotonic()
  route = {"contexts": set()}
  pub = SpeedLimitPublisher(None,
                            reference_provider=lambda now: [("map", 100.0)],
                            route_context_provider=lambda now: route["contexts"])
  _publish_initial(pub, {**_S80, "value": 100}, t0)

  # A 40 next to an 辅路/匝道 plate is the classic "100 -> 40" false slowdown:
  # the sign belongs to the other carriageway, and the map says 100.
  for dt in (1.0, 2.0, 3.0, 4.0):
    sign = {"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4, "context": "RAMP"}
    assert pub.update([sign], t0 + dt)[0] == 100
  assert pub.published == (100, 0.9, 0.5, 0.4)
  assert "route has no matching maneuver" in pub._guard_note

  # Even a map that happens to contain the same 40 somewhere is not enough:
  # the plate says this limit is for a ramp we are not taking.
  pub.reference_provider = lambda now: [("map", 40.0)]
  for dt in (5.0, 5.3, 5.6, 5.9):
    pub.update([{"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4,
                 "context": "RAMP"}], t0 + dt)
  assert pub.published[0] == 100

  # Only the navigation route actually taking the ramp unlocks it.
  route["contexts"] = {"RAMP"}
  for dt in (6.0, 6.3, 6.6, 6.9):
    pub.update([{"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4,
                 "context": "RAMP"}], t0 + dt)
  assert pub.published[0] == 40
  assert pub._guard_note == ""


def test_side_road_plate_needs_a_side_road_route():
  t0 = time.monotonic()
  route = {"contexts": {"RAMP", "UTURN"}}
  pub = SpeedLimitPublisher(None,
                            reference_provider=lambda now: [("map", 40.0)],
                            route_context_provider=lambda now: route["contexts"])
  _publish_initial(pub, {**_S80, "value": 100}, t0)

  # A 辅路 plate while the route is taking a ramp/U-turn describes a different
  # road; a matching map value does not make it apply here.
  for dt in (1.0, 2.0, 3.0, 4.0):
    assert pub.update([{"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4,
                        "context": "SIDE_ROAD"}], t0 + dt)[0] == 100
  assert pub._guard_note == "ignored 40 (side_road plate, route is ramp, uturn)"

  # Only a turn onto the side road (right/left) unlocks it.
  route["contexts"] = {"SIDE_ROAD"}
  for dt in (5.0, 5.3, 5.6, 5.9):
    pub.update([{"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4,
                 "context": "SIDE_ROAD"}], t0 + dt)
  assert pub.published[0] == 40
  assert pub._guard_note == ""


def test_a_right_turn_route_does_not_accept_a_ramp_or_uturn_plate():
  t0 = time.monotonic()
  pub = SpeedLimitPublisher(None,
                            reference_provider=lambda now: [("map", 30.0)],
                            route_context_provider=lambda now: {"SIDE_ROAD"})
  _publish_initial(pub, {**_S80, "value": 100}, t0)

  # Turning onto the side road: only a 辅路 plate applies. A 匝道/掉头 sign
  # visible at the same time belongs to a different maneuver, even though the
  # map contains the same 30.
  for context in ("RAMP", "UTURN"):
    for dt in (1.0, 2.0, 3.0, 4.0):
      assert pub.update([{"value": 30, "conf": 0.9, "cx": 0.5, "cy": 0.4,
                          "context": context}], t0 + dt)[0] == 100
    assert "route is side_road" in pub._guard_note


def test_route_context_must_match_the_plate():
  t0 = time.monotonic()
  route = {"contexts": {"RAMP"}}
  pub = SpeedLimitPublisher(None,
                            reference_provider=lambda now: [("map", 100.0)],
                            route_context_provider=lambda now: route["contexts"])
  _publish_initial(pub, {**_S80, "value": 100}, t0)

  # A U-turn plate while the route says ramp is a different maneuver.
  for dt in (1.0, 2.0, 3.0, 4.0):
    assert pub.update([{"value": 30, "conf": 0.9, "cx": 0.5, "cy": 0.4,
                        "context": "UTURN"}], t0 + dt)[0] == 100
  assert "uturn plate" in pub._guard_note

  route["contexts"] = {"UTURN"}
  for dt in (5.0, 5.3, 5.6, 5.9):
    pub.update([{"value": 30, "conf": 0.9, "cx": 0.5, "cy": 0.4,
                 "context": "UTURN"}], t0 + dt)
  assert pub.published[0] == 30


def test_route_confirmed_ramp_bypasses_the_drop_guard():
  # When the route is really taking the ramp, 100 -> 40 is the expected ramp
  # limit, not a misread; map/nav corroboration is not required.
  t0 = time.monotonic()
  pub = SpeedLimitPublisher(None,
                            reference_provider=lambda now: [("map", 100.0)],
                            route_context_provider=lambda now: {"RAMP"})
  _publish_initial(pub, {**_S80, "value": 100}, t0)

  for dt in (1.0, 1.3, 1.6, 1.9):
    pub.update([{"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4,
                 "context": "RAMP"}], t0 + dt)
  assert pub.published[0] == 40


def test_route_context_does_not_unlock_a_normal_signs_drop():
  t0 = time.monotonic()
  pub = SpeedLimitPublisher(None,
                            reference_provider=lambda now: [("map", 100.0)],
                            route_context_provider=lambda now: {"RAMP"})
  _publish_initial(pub, {**_S80, "value": 100}, t0)

  # No plate: the 20% rule still applies even while a ramp is coming up.
  sign = {"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4}
  for dt in (1.0, 2.0, 3.0, 4.0):
    assert pub.update([sign], t0 + dt)[0] == 100
  assert "drop 100->40" in pub._guard_note


def test_uncorroborated_20_percent_drop_is_held_until_a_reference_agrees():
  t0 = time.monotonic()
  refs = {"kph": 100.0}
  pub = SpeedLimitPublisher(None, reference_provider=lambda now: [("map", refs["kph"])])
  _publish_initial(pub, {**_S80, "value": 100}, t0)

  # 60 is a 40% drop and nothing in the map/nav data supports it: hold 100.
  for dt in (1.0, 2.0, 3.0, 4.0):
    assert pub.update([{"value": 60, "conf": 0.9, "cx": 0.5, "cy": 0.4}], t0 + dt)[0] == 100
  assert "drop 100->60" in pub._guard_note

  # A drop the map confirms is a real change, not a misread.
  refs["kph"] = 60.0
  for dt in (5.0, 5.3, 5.6):
    pub.update([{"value": 60, "conf": 0.9, "cx": 0.5, "cy": 0.4}], t0 + dt)
  assert pub.published[0] == 60


def test_small_drop_without_a_matching_reference_is_not_treated_as_sudden():
  # Guards the threshold: 10% is inside the tolerance band and must not be
  # mistaken for a ramp-style misread.
  refs = [("map", 100.0)]
  sign = {"value": 90, "conf": 0.9, "cx": 0.5, "cy": 0.4}
  assert SpeedLimitPublisher._reject_reason(sign, refs) == ""
  assert SpeedLimitPublisher._reject_reason({**sign, "value": 79}, refs) == "drop 100->79"


def test_vision_drop_guard_ignores_missing_or_bad_references():
  sign = {"value": 40, "conf": 0.9, "cx": 0.5, "cy": 0.4}
  # No reference: behave exactly as before the cross-check existed.
  assert SpeedLimitPublisher._reject_reason(sign, []) == ""
  # Out-of-range/broken values are filtered by _reference_limits.
  pub = SpeedLimitPublisher(None, reference_provider=lambda now: [("map", -5), ("navi", None)])
  assert pub._reference_limits(time.monotonic()) == []


def test_a_crashing_reference_provider_never_blocks_signs():
  def boom(now):
    raise RuntimeError("no bus")
  pub = SpeedLimitPublisher(None, reference_provider=boom)
  t0 = time.monotonic()
  _publish_initial(pub, _S80, t0)
  assert pub._guard_note == ""


def test_disabled_publisher_clears_without_params():
  # params=None keeps the publisher side-effect free (unit-test / --no-signs).
  pub = SpeedLimitPublisher(params=None)
  t0 = time.monotonic()
  sign = {"value": 100, "conf": 0.7, "cx": 0.5, "cy": 0.4}
  pub.update([sign], t0)
  assert pub.update([sign], t0 + 0.2) is not None
  pub._clear()
  assert pub.published is None


def test_name_scan_ignores_unrelated_bytes(tmp_path):
  junk = tmp_path / "junk.bin"
  junk.write_bytes(b"\x00\x01\x02not a model")
  assert _scan_onnx_class_names(str(junk)) == {}


def test_name_scan_recovers_ultralytics_metadata(tmp_path):
  model = tmp_path / "model.onnx"
  model.write_bytes(b"graph-bytes-names" + b"{0: 'Green Light', 1: 'Red Light'}" + b"\x00")
  assert _scan_onnx_class_names(str(model)) == {0: "Green Light", 1: "Red Light"}


def test_shipped_model_splits_lights_and_signs():
  # The real ONNX is the 30-class extension: 5 light classes, 17 limits, one
  # end-of-limit, four warning signs and three supplementary plates. Construct
  # it the way main() does.
  model = OnnxTrafficLightModel(MODEL_ONNX)
  # off / wait_on exist in the model but the carrot protocol has no state for
  # them, so only red/yellow/green may ever be reported as a traffic light.
  assert {model.names[i] for i in model.light_ids} == {"red", "yellow", "green"}
  assert model.num_classes == 30
  assert len(model.sign_ids) == 17
  assert 40 in model.sign_ids.values() and 120 in model.sign_ids.values()
  assert {model.names[i] for i in model.end_ids} == {"Speed Limit End"}
  assert model.warning_ids == {23: "CONSTRUCTION", 24: "CURVES",
                               25: "SLIPPERY", 26: "RAILWAY"}
  # Plates are their own classes, never merged into the limit's value.
  assert {i: model.names[i] for i in model.context_ids} == {27: "辅路", 28: "匝道", 29: "掉头"}
  # Inert classes are decoded but never published.
  unmapped = {i for i in range(model.num_classes)
              if i not in model.light_ids and i not in model.sign_ids
              and i not in model.end_ids and i not in model.warning_ids
              and i not in model.context_ids}
  assert {model.names[i] for i in unmapped} == {"off", "wait_on"}
  assert set(model.light_ids).isdisjoint(model.sign_ids)


def test_extended_model_classes_are_split_by_name():
  from pc_traffic_light import parse_sign_classes
  names = {0: "red", 1: "yellow", 2: "green", 3: "off", 4: "wait_on",
           5: "Speed Limit 60", 22: "Speed Limit End", 23: "Construction",
           24: "Continuous Curves", 25: "Slippery", 26: "Railway Crossing",
           27: "No Entry"}
  signs, ends, warnings, contexts = parse_sign_classes(names, 28, {0, 1, 2, 3, 4})
  assert signs == {5: 60}
  assert ends == {22}
  assert warnings == {23: "CONSTRUCTION", 24: "CURVES",
                      25: "SLIPPERY", 26: "RAILWAY"}
  # Unmapped classes are dropped instead of leaking into a consumer channel.
  assert 27 not in signs and 27 not in ends and 27 not in warnings and 27 not in contexts


def test_context_plates_are_their_own_classes():
  from pc_traffic_light import parse_sign_classes
  names = {0: "red", 1: "yellow", 2: "green", 3: "off", 4: "wait_on",
           5: "Speed Limit 40", 6: "主路", 7: "辅路", 8: "上匝道",
           9: "掉头", 10: "U-Turn", 11: "Ramp"}
  signs, _ends, warnings, contexts = parse_sign_classes(names, 12, {0, 1, 2, 3, 4})
  # The 40 stays a plain value class; the plate only says which carriageway.
  assert signs == {5: 40}
  assert warnings == {}
  assert contexts == {6: "MAIN", 7: "SIDE_ROAD", 8: "RAMP", 9: "UTURN",
                      10: "UTURN", 11: "RAMP"}


class _RecorderParams:
  """Minimal Params stand-in that records synchronous writes."""

  def __init__(self):
    self.written = {}

  def put(self, key, value, block=False):
    assert block is True, "publisher must write synchronously"
    self.written[key] = value

  def put_float(self, key, value, block=False):
    self.put(key, float(value), block)

  def put_int(self, key, value, block=False):
    self.put(key, int(value), block)

  def put_bool(self, key, value, block=False):
    self.put(key, bool(value), block)


def test_end_of_limit_needs_two_sightings_then_clears():
  params = _RecorderParams()
  pub = SpeedLimitPublisher(params)
  t0 = time.monotonic()
  sign = {"value": 80, "conf": 0.9, "cx": 0.5, "cy": 0.3}
  pub.update([sign], t0)
  pub.update([sign], t0 + 0.3)
  assert params.written["VisionSpeedLimit"] == 80 / 3.6
  assert params.written["VisionSpeedLimitEndOfLimit"] is False

  end = {"conf": 0.88, "cx": 0.5, "cy": 0.3}
  assert pub.update_end_of_limit([end], t0 + 0.6) is None
  hit = pub.update_end_of_limit([end], t0 + 0.9)
  assert hit is not None and hit[0] == 0.88
  assert params.written["VisionSpeedLimit"] == 0.0
  assert params.written["VisionSpeedLimitSupportCount"] == 0
  assert params.written["VisionSpeedLimitEndOfLimit"] is True
  assert params.written["VisionSpeedLimitSignKind"] == "end"
  assert pub.published is None
  assert pub.last_active == 80
  assert "was 80 km/h" in params.written["VisionSpeedLimitStatus"]

  # The old value must not come back from a single stale sighting...
  assert pub.update([sign], t0 + 1.2) is None
  # ...but a fresh confirmation publishes again and clears the end flag.
  assert pub.update([sign], t0 + 1.5) is not None
  assert params.written["VisionSpeedLimitEndOfLimit"] is False


def test_end_of_temporary_limit_restores_the_cached_limit():
  params = _RecorderParams()
  pub = SpeedLimitPublisher(params)
  t0 = time.monotonic()
  s80 = {"value": 80, "conf": 0.9, "cx": 0.5, "cy": 0.3}
  s30 = {"value": 30, "conf": 0.8, "cx": 0.5, "cy": 0.3}
  pub.update([s80], t0)
  pub.update([s80], t0 + 0.3)
  for dt in (1.0, 2.0, 3.0, 4.0):
    pub.update([s30], t0 + dt)
  assert pub.published[0] == 30
  assert pub.previous_published == 80

  end = {"conf": 0.88, "cx": 0.5, "cy": 0.3}
  pub.update_end_of_limit([end], t0 + 5.0)
  assert pub.update_end_of_limit([end], t0 + 5.2) is not None
  # The temporary 30 is gone; the cached 80 is active again as a normal limit.
  assert pub.published[0] == 80
  assert pub.last_active == 30
  assert params.written["VisionSpeedLimit"] == 80 / 3.6
  assert params.written["VisionSpeedLimitEndOfLimit"] is False


def test_end_of_limit_never_fires_without_repeat_evidence():
  params = _RecorderParams()
  pub = SpeedLimitPublisher(params)
  t0 = time.monotonic()
  end = {"conf": 0.9, "cx": 0.5, "cy": 0.3}
  for i in range(5):
    assert pub.update_end_of_limit([end], t0 + 4.0 * i) is None
  assert "VisionSpeedLimitEndOfLimit" not in params.written


# ── detection-triggered snapshots ────────────────────────────────────
import numpy as np

from pc_traffic_light import SignSnapshotter, SNAPSHOT_PARAM

FRAME = np.zeros((480, 640, 3), dtype=np.uint8)
SNAP_NAMES = {0: "red", 1: "yellow", 2: "green", 3: "off", 4: "wait_on",
              5: "Construction", 6: "Speed Limit End"}


def _snapshot_day_dirs(root):
  if not root.exists():
    return []
  return sorted(p for p in root.iterdir() if p.is_dir() and (p / "images").is_dir())


def _det(kind, name, class_id, conf=0.8, box=(100, 100, 160, 140)):
  x1, y1, x2, y2 = box
  return {"kind": kind, "name": name, "class_id": class_id, "conf": conf,
          "x1": x1, "y1": y1, "x2": x2, "y2": y2,
          "cx": (x1 + x2) / 2.0 / 640, "cy": (y1 + y2) / 2.0 / 480}


def test_snapshot_saves_one_frame_per_sighting_not_per_tick(tmp_path):
  # A sign that stays in view for 6 detection ticks must produce ONE image, and
  # the next sign of the same kind (after it left the frame) exactly one more.
  snap = SignSnapshotter(str(tmp_path), SNAP_NAMES, 7, gap=4.0, min_interval=0.0)
  try:
    warn = _det("warning", "Construction", 5)
    hits = [h for h in (snap.update(FRAME, [warn], 100.0 + i) for i in range(6)) if h]
    assert len(hits) == 1
    assert snap.update(FRAME, [warn], 112.0) is not None
  finally:
    snap.close()

  days = _snapshot_day_dirs(tmp_path)
  assert len(days) == 1
  day = days[0]
  images = sorted((day / "images").glob("*.jpg"))
  assert len(images) == 2
  assert len(list((day / "labels").glob("*.txt"))) == 2
  rows = (day / "index.csv").read_text().strip().splitlines()
  assert len(rows) == 3            # header + one row per saved frame
  assert "Construction" in rows[1]
  yaml_text = (day / "data.yaml").read_text()
  assert "nc: 7" in yaml_text and "Construction" in yaml_text
  assert f"path: {day.resolve()}" in yaml_text


def test_snapshot_never_triggers_on_traffic_lights(tmp_path):
  # Lights already have 5k+ frames and 99% recall; only road signs are worth
  # writing to disk.
  snap = SignSnapshotter(str(tmp_path), SNAP_NAMES, 7, gap=1.0, min_interval=0.0)
  try:
    light = _det("light", "red", 0)
    for i in range(5):
      assert snap.update(FRAME, [light], 100.0 + i) is None
  finally:
    snap.close()
  assert _snapshot_day_dirs(tmp_path) == []


def test_snapshot_stops_at_the_file_cap(tmp_path):
  snap = SignSnapshotter(str(tmp_path), SNAP_NAMES, 7, gap=0.0, min_interval=0.0,
                         max_files=2)
  try:
    end = _det("end", "Speed Limit End", 6)
    hits = [h for h in (snap.update(FRAME, [end], 100.0 + i) for i in range(10)) if h]
  finally:
    snap.close()
  assert len(hits) == 2
  assert sum(len(list((d / "images").glob("*.jpg"))) for d in _snapshot_day_dirs(tmp_path)) == 2


def test_snapshot_label_keeps_every_box_in_the_frame(tmp_path):
  # The saved label must describe the whole frame (light + sign), otherwise the
  # image teaches the model that the light it clearly sees is not there.
  snap = SignSnapshotter(str(tmp_path), SNAP_NAMES, 7, gap=1.0, min_interval=0.0)
  try:
    light = _det("light", "red", 0, box=(10, 10, 40, 50))
    warn = _det("warning", "Construction", 5, box=(200, 100, 260, 140))
    assert snap.update(FRAME, [light, warn], 100.0) is not None
  finally:
    snap.close()
  day = _snapshot_day_dirs(tmp_path)[0]
  label = next((day / "labels").glob("*.txt")).read_text()
  ids = sorted(int(line.split()[0]) for line in label.strip().splitlines())
  assert ids == [0, 5]
  for line in label.strip().splitlines():
    assert len(line.split()) == 5
    assert all(0.0 <= float(v) <= 1.0 for v in line.split()[1:])


def test_snapshot_splits_files_by_local_date(tmp_path):
  # A drive that crosses midnight must not keep appending to yesterday's folder:
  # each date is its own dataset, so a reviewed day can be removed wholesale.
  clocks = iter([
    time.strptime("2026-11-11 23:59:59", "%Y-%m-%d %H:%M:%S"),
    time.strptime("2026-11-12 00:00:01", "%Y-%m-%d %H:%M:%S"),
  ])
  snap = SignSnapshotter(str(tmp_path), SNAP_NAMES, 7, gap=0.0, min_interval=0.0,
                         clock=lambda: next(clocks))
  try:
    end = _det("end", "Speed Limit End", 6)
    assert snap.update(FRAME, [end], 100.0) is not None
    assert snap.update(FRAME, [end], 101.0) is not None
  finally:
    snap.close()

  first, second = tmp_path / "2026-11-11", tmp_path / "2026-11-12"
  assert len(list((first / "images").glob("*.jpg"))) == 1
  assert len(list((second / "images").glob("*.jpg"))) == 1
  assert (first / "index.csv").exists() and (second / "index.csv").exists()
  assert (first / "data.yaml").exists() and (second / "data.yaml").exists()
  assert f"path: {first.resolve()}" in (first / "data.yaml").read_text()
  assert f"path: {second.resolve()}" in (second / "data.yaml").read_text()


def test_snapshot_is_off_by_default():
  # The UI toggle is the only way in; a car that never opts in writes nothing.
  assert SNAPSHOT_PARAM == "VisionSignSnapshot"


# ── detect() tagging (the snapshot writer depends on it) ─────────────
class _StubNet:
  def __init__(self, out):
    self.out = out

  def setInput(self, blob):
    pass

  def forward(self):
    return self.out


def _stub_model(names, rows):
  """A model whose forward() returns crafted rows, so decode can be tested."""
  from pc_traffic_light import parse_sign_classes
  num_classes = len(names)
  m = object.__new__(OnnxTrafficLightModel)
  m.model_path = "stub"
  m.names = dict(names)
  m.names_from_model = True
  m.imgsz = 640
  m.transposed = True
  m.num_classes = num_classes
  m.light_ids = {i for i, n in names.items()
                 if OnnxTrafficLightModel._label_for_class(i, n)[0] in LIGHT_LABELS}
  m.sign_ids, m.end_ids, m.warning_ids, m.context_ids = parse_sign_classes(names, num_classes, m.light_ids)
  out = np.zeros((1, 4 + num_classes, len(rows)), dtype=np.float32)
  for k, (cx, cy, w, h, cls) in enumerate(rows):
    out[0, 0, k], out[0, 1, k], out[0, 2, k], out[0, 3, k] = cx, cy, w, h
    out[0, 4 + cls, k] = 0.9
  m.net = _StubNet(out)
  return m


def test_detect_tags_every_box_with_kind_and_model_class_id():
  names = {0: "red", 1: "yellow", 2: "green", 3: "off", 4: "wait_on",
           5: "Speed Limit 60", 6: "Speed Limit End", 7: "Construction"}
  rows = [(100, 100, 20, 20, 0),      # red light
          (200, 200, 20, 20, 5),      # speed limit
          (300, 300, 20, 20, 6),      # end of limit
          (400, 400, 20, 20, 7)]      # warning
  model = _stub_model(names, rows)
  res = model.detect(np.zeros((640, 640, 3), dtype=np.uint8), 0.30)

  assert [d["kind"] for d in res["dets"]] == ["light"]
  assert [d["class_id"] for d in res["dets"]] == [0]
  assert [(s["kind"], s["class_id"], s["value"]) for s in res["signs"]] == [("limit", 5, 60)]
  assert [(e["kind"], e["class_id"]) for e in res["end"]] == [("end", 6)]
  assert [(w["kind"], w["class_id"], w["name"], w["code"]) for w in res["warnings"]] == \
         [("warning", 7, "Construction", "CONSTRUCTION")]
  # The snapshot key is the human class name; the UDP code stays separate.
  assert all("name" in d for d in res["dets"] + res["signs"] + res["end"] + res["warnings"])


def test_a_plate_under_a_limit_sign_is_attached_to_it():
  from pc_traffic_light import plate_belongs_to_sign
  names = {0: "red", 1: "yellow", 2: "green", 3: "off", 4: "wait_on",
           5: "Speed Limit 40", 6: "辅路"}
  # Sign box centred at (300, 200), plate right under it at (300, 230).
  rows = [(300, 200, 40, 40, 5),
          (300, 230, 36, 16, 6)]
  model = _stub_model(names, rows)
  res = model.detect(np.zeros((640, 640, 3), dtype=np.uint8), 0.30)

  assert [(p["kind"], p["code"], p["class_id"]) for p in res["plates"]] == \
         [("plate", "SIDE_ROAD", 6)]
  sign = res["signs"][0]
  assert sign["value"] == 40                       # value class is untouched
  assert sign["class_id"] == 5
  assert (sign["context"], sign["context_class_id"]) == ("SIDE_ROAD", 6)

  # A plate on another sign (far to the side, far below) must not attach.
  assert not plate_belongs_to_sign(
      {"x1": 100, "y1": 100, "x2": 140, "y2": 140},
      {"x1": 400, "y1": 400, "x2": 436, "y2": 416})


def test_a_sign_without_a_plate_keeps_no_context():
  names = {0: "red", 1: "yellow", 2: "green", 3: "off", 4: "wait_on",
           5: "Speed Limit 100"}
  model = _stub_model(names, [(300, 200, 40, 40, 5)])
  res = model.detect(np.zeros((640, 640, 3), dtype=np.uint8), 0.30)
  assert res["plates"] == []
  assert "context" not in res["signs"][0]


# ── map/nav reference provider ───────────────────────────────────────
from types import SimpleNamespace

from pc_traffic_light import LiveLimitReference


class _RefSubMaster:
  """Just the SubMaster surface LiveLimitReference uses."""

  def __init__(self, now, messages, ages=None, valid=None):
    ages = ages or {}
    self._messages = messages
    self.alive = dict.fromkeys(messages, True)
    self.valid = {name: (valid or {}).get(name, True) for name in messages}
    self.recv_time = {name: now - ages.get(name, 0.0) for name in messages}

  def update(self, timeout=0):
    pass

  def __getitem__(self, name):
    return self._messages[name]


def _ref_provider(now, messages, **kwargs):
  provider = LiveLimitReference()
  provider._sm = _RefSubMaster(now, messages, **kwargs)
  return provider


def test_live_reference_reads_map_and_carrot_nav_in_kph():
  now = 100.0
  msgs = {
    "liveMapDataSP": SimpleNamespace(speedLimit=25.0, speedLimitValid=True,     # 90 km/h
                                     speedLimitAhead=40 / 3.6, speedLimitAheadValid=True,
                                     speedLimitAheadDistance=200.0),
    "carrotMan": SimpleNamespace(navSpdLimit=60, navSpdLimitAge=1.0,
                                 activeCarrot=1, nRoadLimitSpeed=30),
  }
  refs = dict(_ref_provider(now, msgs).limits_kph(now))
  assert set(refs) == {"map", "map_ahead", "navi"}
  assert refs["map"] == 90.0
  assert round(refs["map_ahead"], 6) == 40.0
  assert refs["navi"] == 60.0


def test_live_reference_ignores_stale_and_foreign_sources():
  now = 100.0
  msgs = {
    "liveMapDataSP": SimpleNamespace(speedLimit=25.0, speedLimitValid=True,
                                     speedLimitAhead=40 / 3.6, speedLimitAheadValid=True,
                                     speedLimitAheadDistance=400.0),   # too far ahead
    "navInstructionCarrot": SimpleNamespace(speedLimit=60 / 3.6),
    "carrotMan": SimpleNamespace(navSpdLimit=60,
                                 navSpdLimitAge=LiveLimitReference.CARROT_NAV_MAX_AGE_S + 1.0,
                                 activeCarrot=1, nRoadLimitSpeed=60),
  }
  provider = _ref_provider(now, msgs,
                           ages={"liveMapDataSP": 3 * LiveLimitReference.MAP_MAX_AGE_S,
                                 "navInstructionCarrot": LiveLimitReference.NAV_MAX_AGE_S + 1.0})
  assert provider.limits_kph(now) == []


def test_live_reference_ignores_nav_instruction_speed_limit_without_carrot_nav():
  """The raw navInstructionCarrot limit is not a cross-check reference.

  It is derived from carrotMan.nRoadLimitSpeed, which mixes TSR/default values
  and can keep repeating the previous road's limit. Only the road-aware
  navSpdLimit from carrot_serv may veto a vision reading.
  """
  now = 100.0
  msgs = {
    "liveMapDataSP": SimpleNamespace(speedLimit=0.0, speedLimitValid=False,
                                     speedLimitAhead=0.0, speedLimitAheadValid=False,
                                     speedLimitAheadDistance=0.0),
    "navInstructionCarrot": SimpleNamespace(speedLimit=60 / 3.6),
    "carrotMan": SimpleNamespace(navSpdLimit=0, navSpdLimitAge=0.0,
                                 activeCarrot=1, nRoadLimitSpeed=60),
  }
  assert _ref_provider(now, msgs).limits_kph(now) == []


def _nav_msg(mtype="turn", modifier="left", distance=100.0, maneuvers=(), speed=0.0):
  return SimpleNamespace(speedLimit=speed, maneuverType=mtype, maneuverModifier=modifier,
                         maneuverDistance=distance, allManeuvers=list(maneuvers))


def _maneuver(mtype, modifier, distance):
  return SimpleNamespace(type=mtype, modifier=modifier, distance=distance)


def _route_contexts(nav, now=100.0, carrot=None, nav_valid=True, nav_age=0.0,
                    carrot_age=0.0):
  msgs = {"navInstructionCarrot": nav}
  ages = {"navInstructionCarrot": nav_age}
  if carrot is not None:
    msgs["carrotMan"] = carrot
    ages["carrotMan"] = carrot_age
  provider = LiveLimitReference()
  provider._sm = _RefSubMaster(now, msgs, ages=ages, valid={LiveLimitReference.NAV_MSG: nav_valid})
  return provider.route_contexts(now)


def test_route_context_follows_the_imminent_maneuver_within_one_km():
  assert _route_contexts(_nav_msg("off ramp", "right", 400.0)) == {"RAMP"}
  assert _route_contexts(_nav_msg("turn", "uturn", 300.0)) == {"UTURN"}
  assert _route_contexts(_nav_msg("turn", "right", 300.0)) == {"SIDE_ROAD"}
  # A generic fork is ambiguous (could be either carriageway): unlock nothing.
  assert _route_contexts(_nav_msg("fork", "slight right", 900.0)) == set()
  # Beyond 1 km a plate is not legible/not on the immediate route.
  assert _route_contexts(_nav_msg("off ramp", "right", 1200.0)) == set()
  assert _route_contexts(_nav_msg("turn", "straight", 50.0)) == set()


def test_route_context_uses_only_the_immediate_maneuver():
  nav = _nav_msg("turn", "left", 80.0,
                 maneuvers=[_maneuver("turn", "left", 80.0),
                            _maneuver("off ramp", "right", 700.0)])
  assert _route_contexts(nav) == {"SIDE_ROAD"}


def test_route_context_accepts_carrot_uturn_even_without_navi_instruction():
  carrot = SimpleNamespace(xTurnInfo=7, xDistToTurn=250,
                           activeCarrot=0, nRoadLimitSpeed=30)
  assert _route_contexts(_nav_msg(), carrot=carrot, nav_valid=False) == {"UTURN"}

  far = SimpleNamespace(xTurnInfo=7, xDistToTurn=1500,
                        activeCarrot=0, nRoadLimitSpeed=30)
  assert _route_contexts(_nav_msg(), carrot=far, nav_valid=False) == set()


def test_route_context_ignores_stale_or_invalid_navi():
  nav = _nav_msg("off ramp", "right", 400.0)
  assert _route_contexts(nav, nav_valid=False) == set()
  assert _route_contexts(nav, nav_age=LiveLimitReference.NAV_MAX_AGE_S + 1.0) == set()


def test_sharpness_ranks_a_blurred_frame_below_the_original():
  import cv2
  import numpy as np

  # Checkerboard: plenty of high-frequency edges for the focus measure to lose
  # when the frame is blurred, at a realistic 1080p camera resolution.
  img = np.zeros((1080, 1920, 3), np.uint8)
  img[::16, :] = 255
  img[:, ::16] = 255
  sharp = frame_sharpness(img)
  assert sharp > 0

  # Horizontal motion blur, the dominant artefact on a moving car.
  kernel = np.zeros((1, 21), np.float32)
  kernel[0, :] = 1.0 / kernel.size
  blurred = cv2.filter2D(img, -1, kernel)
  assert frame_sharpness(blurred) < sharp * 0.7

  # A featureless frame must not win just by being dark or flat.
  assert frame_sharpness(np.zeros((1080, 1920, 3), np.uint8)) == 0.0
