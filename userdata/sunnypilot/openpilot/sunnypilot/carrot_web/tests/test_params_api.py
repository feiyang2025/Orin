"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import pytest
from types import SimpleNamespace

from openpilot.common.params import ParamKeyType
from openpilot.sunnypilot.carrot_web import params_api


class FakeParams:
  def __init__(self, entries):
    self._type = {}
    self._value = {}
    self._default = {}
    for name, spec in entries.items():
      key_type, value = spec[0], spec[1]
      default = spec[2] if len(spec) > 2 else value
      self._type[name] = key_type
      self._value[name] = value
      self._default[name] = default

  def all_keys(self):
    return list(self._type)

  def get_type(self, name):
    return self._type[name]

  def get(self, name, block=False, return_default=False):
    if name in self._value:
      return self._value[name]
    return self._default[name] if return_default else None

  def get_default_value(self, name):
    return self._default[name]

  def put(self, name, value, block=False):
    self._value[name] = value

  def remove(self, name):
    self._value.pop(name, None)


@pytest.mark.parametrize("key,group", [
  ("CarrotVisionEnabled", "carrot_vision"),
  ("LiveTorqueParamsToggle", "lateral"),
  ("ToyotaAutoHold", "vehicle"),
  ("Mads", "mads"),
  ("BlinkerMinLateralControlSpeed", "lane_change"),
  ("SmartCruiseControlVision", "vision"),
  ("MapdVersion", "navigation"),
  ("OffroadMode", "device"),
  ("ModelManager_DownloadRef", "models"),
  ("IsOffroad", "runtime"),
  ("OnroadCycleRequested", "runtime"),
  ("BlindSpot", "lane_change"),
])
def test_group_for_known_keys(key, group):
  assert params_api._group_for(key) == group


def test_catalog_follows_group_order_and_counts():
  params = FakeParams({
    "CarrotVisionEnabled": (ParamKeyType.BOOL, True),
    "LiveTorqueParamsToggle": (ParamKeyType.BOOL, False),
    "ToyotaAutoHold": (ParamKeyType.BOOL, False),
    "OffroadMode": (ParamKeyType.BOOL, False),
    "SomeCustomSetting": (ParamKeyType.BOOL, False),
  })

  catalog = params_api.catalog(params)
  assert [group["id"] for group in catalog["groups"]] == [
    "carrot_vision", "lateral", "vehicle", "device", "other",
  ]

  by_key = {item["key"]: item for item in catalog["params"]}
  assert by_key["CarrotVisionEnabled"]["group"] == "carrot_vision"
  assert by_key["LiveTorqueParamsToggle"]["group"] == "lateral"
  assert by_key["SomeCustomSetting"]["group"] == "other"


def test_catalog_skips_secrets_and_bytes():
  params = FakeParams({
    "AccessToken": (ParamKeyType.STRING, "secret"),
    "SecOCKey": (ParamKeyType.STRING, "secret"),
    "CarrotVisionEnabled": (ParamKeyType.BOOL, True),
    "LiveTorqueParameters": (ParamKeyType.BYTES, b"\x00"),
  })

  keys = {item["key"] for item in params_api.list_params(params)}
  assert keys == {"CarrotVisionEnabled"}


def test_missing_default_falls_back_to_zero():
  params = FakeParams({
    "ShowDebugInfo": (ParamKeyType.BOOL, False, None),
    "ChevronInfo": (ParamKeyType.INT, 0, None),
  })

  bool_entry = params_api._entry(params, "ShowDebugInfo")
  assert bool_entry["default"] is False
  assert bool_entry["modified"] is False

  int_entry = params_api._entry(params, "ChevronInfo")
  assert int_entry["default"] == 0
  assert int_entry["modified"] is False


def test_unset_value_uses_default_instead_of_marking_modified():
  params = FakeParams({"IsLiveStreaming": (ParamKeyType.BOOL, False, None)})
  params.remove("IsLiveStreaming")

  entry = params_api._entry(params, "IsLiveStreaming")
  assert entry["value"] is False
  assert entry["default"] is False
  assert entry["modified"] is False


def test_entry_includes_localizable_metadata():
  params = FakeParams({
    "CarrotVisionEnabled": (ParamKeyType.BOOL, True),
    "MadsAutoEngageLateral": (ParamKeyType.BOOL, False),
  })

  vision = params_api._entry(params, "CarrotVisionEnabled")
  assert vision["label"] == "sunnypilot Vision"
  assert vision["description"] is None

  mads = params_api._entry(params, "MadsAutoEngageLateral")
  assert mads["label"] == "Auto Engage Lateral"
  assert isinstance(mads["description"], list) and mads["description"]


def test_coerce_types():
  assert params_api._coerce("x", ParamKeyType.BOOL, "on") is True
  assert params_api._coerce("x", ParamKeyType.BOOL, "0") is False
  assert params_api._coerce("x", ParamKeyType.INT, "42") == 42
  assert params_api._coerce("x", ParamKeyType.FLOAT, "1.5") == 1.5
  assert params_api._coerce("x", ParamKeyType.JSON, '{"a": 1}') == {"a": 1}
  with pytest.raises(ValueError):
    params_api._coerce("x", ParamKeyType.JSON, "")


def test_set_param_coerces_and_tracks_modified():
  params = FakeParams({"CarrotVisionEnabled": (ParamKeyType.BOOL, False)})

  entry = params_api.set_param("CarrotVisionEnabled", "true", params)
  assert entry["value"] is True
  assert entry["modified"] is True

  entry = params_api.reset_param("CarrotVisionEnabled", params)
  assert entry["value"] is False
  assert entry["modified"] is False


def test_set_param_rejects_excluded_keys():
  params = FakeParams({"AccessToken": (ParamKeyType.STRING, "")})
  with pytest.raises(PermissionError):
    params_api.set_param("AccessToken", "new-token", params)


def test_entry_carries_on_device_widget_metadata():
  params = FakeParams({
    "OnroadScreenOffTimer": (ParamKeyType.INT, 5),
    "MaxTimeOffroad": (ParamKeyType.INT, 1800),
    "CustomAccLongPressIncrement": (ParamKeyType.INT, 5),
    "LongitudinalPersonality": (ParamKeyType.INT, 1),
    "ModelRunnerOverride": (ParamKeyType.INT, 2),
  })

  timer = params_api._entry(params, "OnroadScreenOffTimer")
  assert timer["widget"] == "option"
  assert (timer["min"], timer["max"], timer["step"]) == (0, 15, 1)
  assert timer["map"][15] == 600

  offroad = params_api._entry(params, "MaxTimeOffroad")
  assert offroad["map"][11] == 1800
  assert offroad["format"] == "offroad_time"

  long_press = params_api._entry(params, "CustomAccLongPressIncrement")
  assert (long_press["min"], long_press["max"]) == (1, 3)
  assert long_press["map"] == {1: 1, 2: 5, 3: 10}

  personality = params_api._entry(params, "LongitudinalPersonality")
  assert personality["widget"] == "choice"
  assert personality["options"] == ["Aggressive", "Standard", "Relaxed"]

  runner = params_api._entry(params, "ModelRunnerOverride")
  assert runner["widget"] == "switch"
  assert (runner["switch_on"], runner["switch_off"]) == (1, 2)


def test_conditions_control_visibility_and_enabled_state():
  params = FakeParams({
    "LaneTurnDesire": (ParamKeyType.BOOL, False),
    "ShowAdvancedControls": (ParamKeyType.BOOL, False),
    "LaneTurnValue": (ParamKeyType.FLOAT, 19.0),
    "ScreenSaverEnabled": (ParamKeyType.BOOL, False),
    "ScreenSaverTimeout": (ParamKeyType.INT, 300),
    "ChevronInfo": (ParamKeyType.INT, 0),
    "Blendful": (ParamKeyType.BOOL, False),
    "ModelRunnerOverride": (ParamKeyType.INT, 2),
  })

  assert params_api._entry(params, "LaneTurnValue")["visible"] is False
  params.put("LaneTurnDesire", True)
  params.put("ShowAdvancedControls", True)
  assert params_api._entry(params, "LaneTurnValue")["visible"] is True

  assert params_api._entry(params, "ScreenSaverTimeout")["visible"] is False
  params.put("ScreenSaverEnabled", True)
  assert params_api._entry(params, "ScreenSaverTimeout")["visible"] is True

  assert params_api._entry(params, "ChevronInfo")["enabled"] is False
  params.put("AlphaLongitudinalEnabled", True)
  assert params_api._entry(params, "ChevronInfo")["enabled"] is True

  # Blendful is available with either runner now, so it is never gated.
  assert params_api._entry(params, "Blendful")["enabled"] is True
  params.put("ModelRunnerOverride", 1)
  assert params_api._entry(params, "Blendful")["enabled"] is True


def test_json_params_render_read_only_unless_editable():
  params = FakeParams({
    "CarList": (ParamKeyType.JSON, {"Honda Civic 2019": {"brand": "honda"}}),
    "VASMAnnotationConfig": (ParamKeyType.JSON, {}),
  })

  assert params_api._entry(params, "CarList")["widget"] == "info"
  assert params_api._entry(params, "VASMAnnotationConfig")["widget"] == "json"


def test_lock_key_disables_a_row():
  params = FakeParams({"Mads": (ParamKeyType.BOOL, True), "MadsLock": (ParamKeyType.BOOL, True)})
  assert params_api._entry(params, "Mads")["enabled"] is False


def _model_params():
  return FakeParams({
    "Blendful": (ParamKeyType.BOOL, False),
    "PcModelName": (ParamKeyType.STRING, "BigVIEW"),
    "ModelManager_ActiveBundle": (ParamKeyType.STRING, ""),
    "ModelManager_ActiveBundleChestnut": (ParamKeyType.STRING, ""),
    "ModelManager_DownloadRef": (ParamKeyType.STRING, ""),
    "ModelRunnerOverride": (ParamKeyType.INT, 2),
  })


def _model_env(monkeypatch, local=("BigVIEW",), bundles=()):
  monkeypatch.setattr(params_api, "PC", True)
  monkeypatch.setattr(params_api, "scan_pc_models", lambda: {name: object() for name in local})
  monkeypatch.setattr(params_api, "chestnut_present", lambda: False)
  monkeypatch.setattr(params_api, "get_cached_bundles",
                      lambda _params, source: [SimpleNamespace(ref=b["ref"], displayName=b["label"])
                                               for b in bundles if b["source"] == source])


def test_model_selection_replaces_manager_rows(monkeypatch):
  params = _model_params()
  _model_env(monkeypatch, local=("BigVIEW", "Other"), bundles=({"source": "qcom", "ref": "ref-q", "label": "Q Model"},))

  catalog = params_api.catalog(params)
  by_key = {item["key"]: item for item in catalog["params"]}

  assert "ModelManager_ActiveBundle" not in by_key
  assert "ModelManager_DownloadRef" not in by_key
  assert "PcModelName" not in by_key
  assert by_key["Blendful"]["group"] == "models"
  assert by_key["Blendful"]["widget"] == "switch"
  # The runner choice is a real user setting and stays as its own row.
  assert by_key["ModelRunnerOverride"]["group"] == "models"
  assert by_key["ModelRunnerOverride"]["widget"] == "switch"

  selection = by_key["ModelSelection"]
  assert selection["widget"] == "select"
  assert [option["value"] for option in selection["options"]] == ["", "PC BigVIEW", "PC Other", "ref-q"]
  assert selection["options"][0]["group"] == "Local Models"
  assert selection["options"][-1]["group"] == "Catalog Models"
  assert selection["value"] == "PC BigVIEW"
  # The selector comes before the other Models rows.
  model_keys = [item["key"] for item in catalog["params"] if item["group"] == "models"]
  assert model_keys == ["ModelSelection", "Blendful", "ModelRunnerOverride"]


def test_model_selection_does_not_report_the_pc_default(monkeypatch):
  # "Default"/small removes PcModelName. The registered default (BigVIEW) is
  # not a user pick and must not be shown or loaded as the active local model.
  params = _model_params()
  params.remove("PcModelName")
  choices = [{"value": "ref-q"}, {"value": "PC BigVIEW"}]
  assert params_api._selected_model_ref(params, choices) == "ref-q"


def test_v2_runner_switch_is_editable(monkeypatch):
  params = _model_params()
  _model_env(monkeypatch, local=("BigVIEW",))

  entry = params_api.set_param("ModelRunnerOverride", 1, params)

  assert params.get("ModelRunnerOverride") == 1
  assert entry["widget"] == "switch"


def test_selecting_local_model_clears_bundles(monkeypatch):
  params = _model_params()
  params.put("ModelManager_ActiveBundle", '{"ref": "old"}')
  params.put("ModelRunnerOverride", 1)
  _model_env(monkeypatch, local=("BigVIEW", "Other"))

  entry = params_api.set_param("ModelSelection", "PC Other", params)

  assert params.get("PcModelName") == "Other"
  assert params.get("ModelManager_ActiveBundle") is None
  assert params.get("ModelManager_ActiveBundleChestnut") is None
  assert params.get("ModelManager_DownloadRef") is None
  assert params.get("ModelRunnerOverride") is None
  assert entry["value"] == "PC Other"


def test_selecting_catalog_model_clears_local_override(monkeypatch):
  params = _model_params()
  params.put("ModelManager_ActiveBundle", '{"ref": "old"}')
  _model_env(monkeypatch, local=("BigVIEW",), bundles=({"source": "qcom", "ref": "ref-q", "label": "Q Model"},))

  entry = params_api.set_param("ModelSelection", "ref-q", params)

  assert params.get("ModelManager_DownloadRef") == "ref-q"
  assert params.get("PcModelName") is None
  # the old bundle stays active until the manager finishes the download
  assert params.get("ModelManager_ActiveBundle") == '{"ref": "old"}'
  assert entry["value"] == "ref-q"


def test_restart_toggle_requests_onroad_cycle():
  params = FakeParams({"OpenpilotEnabledToggle": (ParamKeyType.BOOL, False),
                       "OnroadCycleRequested": (ParamKeyType.BOOL, False)})
  params_api.set_param("OpenpilotEnabledToggle", True, params)
  assert params.get("OnroadCycleRequested") is True


def test_headless_mode_turns_on_sunnypilot_vision():
  params = FakeParams({"HeadlessMode": (ParamKeyType.BOOL, False),
                       "CarrotVisionEnabled": (ParamKeyType.BOOL, False)})

  entry = params_api.set_param("HeadlessMode", True, params)
  assert entry["value"] is True
  assert params.get("CarrotVisionEnabled") is True

  # Turning headless off does not switch the viewer off behind the user's back.
  params.put("CarrotVisionEnabled", False)
  params_api.set_param("HeadlessMode", False, params)
  assert params.get("CarrotVisionEnabled") is False


def test_brand_rows_follow_the_detected_car_brand(monkeypatch):
  params = FakeParams({
    "ToyotaEnhancedBsm": (ParamKeyType.BOOL, False),
    "ToyotaAutoHold": (ParamKeyType.BOOL, False),
    "ToyotaTSS2Long": (ParamKeyType.BOOL, False),
    "ToyotaDriveMode": (ParamKeyType.BOOL, False),
  })
  toyota_keys = ("ToyotaEnhancedBsm", "ToyotaAutoHold", "ToyotaTSS2Long", "ToyotaDriveMode")

  # Without CarParamsPersistent the device has no brand page either.
  for key in toyota_keys:
    assert params_api._entry(params, key)["visible"] is False

  cp = type("CP", (), {"brand": "toyota", "openpilotLongitudinalControl": True,
                       "pcmCruise": True, "alphaLongitudinalAvailable": False, "flags": 0})()
  monkeypatch.setattr(params_api._ConditionContext, "_car_params", lambda self: cp)
  for key in toyota_keys:
    assert params_api._entry(params, key)["visible"] is True

  cp.brand = "hyundai"
  for key in toyota_keys:
    assert params_api._entry(params, key)["visible"] is False


def test_segmented_control_can_disable_individual_options():
  params = FakeParams({"SpeedLimitMode": (ParamKeyType.INT, 1)})

  # Without longitudinal/ICBM the Assist button is disabled but the row and
  # the other buttons stay usable, mirroring set_enabled_buttons().
  entry = params_api._entry(params, "SpeedLimitMode")
  assert entry["disabled_options"] == [3]
  assert entry["enabled"] is True

  params.put("AlphaLongitudinalEnabled", True)
  assert params_api._entry(params, "SpeedLimitMode")["disabled_options"] == []


def test_speed_limit_value_offset_only_for_fixed_and_percent():
  params = FakeParams({"SpeedLimitOffsetType": (ParamKeyType.INT, 0),
                       "SpeedLimitValueOffset": (ParamKeyType.INT, 0)})

  assert params_api._entry(params, "SpeedLimitValueOffset")["visible"] is False
  params.put("SpeedLimitOffsetType", 1)
  assert params_api._entry(params, "SpeedLimitValueOffset")["visible"] is True
  params.put("SpeedLimitOffsetType", 2)
  assert params_api._entry(params, "SpeedLimitValueOffset")["visible"] is True
  params.put("SpeedLimitOffsetType", 3)
  assert params_api._entry(params, "SpeedLimitValueOffset")["visible"] is False


def test_icbm_and_custom_acc_conditions():
  params = FakeParams({
    "IntelligentCruiseButtonManagement": (ParamKeyType.BOOL, False),
    "CustomAccIncrementsEnabled": (ParamKeyType.BOOL, True),
    "CustomAccShortPressIncrement": (ParamKeyType.INT, 1),
    "SmartCruiseControlVision": (ParamKeyType.BOOL, False),
    "IsOffroad": (ParamKeyType.BOOL, True),
  })

  # No CarParams/CP_SP on disk: ICBM is unavailable, feature degraded but sane.
  assert params_api._entry(params, "IntelligentCruiseButtonManagement")["enabled"] is False
  assert params_api._entry(params, "SmartCruiseControlVision")["enabled"] is False
  assert params_api._entry(params, "CustomAccIncrementsEnabled")["enabled"] is False
  assert params_api._entry(params, "CustomAccShortPressIncrement")["visible"] is True
  assert params_api._entry(params, "CustomAccShortPressIncrement")["enabled"] is False


def test_auto_lane_change_bsm_delay_needs_bsm_and_a_timer():
  params = FakeParams({
    "AutoLaneChangeTimer": (ParamKeyType.INT, 0),
    "AutoLaneChangeBsmDelay": (ParamKeyType.BOOL, False),
  })

  assert params_api._entry(params, "AutoLaneChangeBsmDelay")["enabled"] is False
  params.put("AutoLaneChangeTimer", 2)
  # Still false: no CarParams means no known BSM.
  assert params_api._entry(params, "AutoLaneChangeBsmDelay")["enabled"] is False
