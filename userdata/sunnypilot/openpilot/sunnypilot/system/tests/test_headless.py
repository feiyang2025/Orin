import pytest

from openpilot.common.params import Params
from openpilot.common.version import sunnylink_consent_declined, terms_version, terms_version_sp, training_version
from openpilot.sunnypilot.system import headless


@pytest.fixture
def params(tmp_path) -> Params:
  # 用 tmp_path 做参数目录, 别把首启确认写进真的 PARAMS_ROOT
  return Params(str(tmp_path))


def test_headless_mode_follows_env(monkeypatch):
  monkeypatch.delenv(headless.ENV_VAR, raising=False)
  assert not headless.headless_mode()
  monkeypatch.setenv(headless.ENV_VAR, "1")
  assert headless.headless_mode()


def test_skip_first_boot_confirmations(params):
  # 台架首启: 协议没同意, 训练没做, driver view 与 offroad 告警都会挡住 startup_conditions
  params.put_bool("IsDriverViewEnabled", True)
  params.put("Offroad_ExcessiveActuation", {"visible": True, "extra_text": "longitudinal"})
  params.put("Offroad_ConnectivityNeeded", {"visible": True, "extra_text": ""})

  headless.skip_first_boot_confirmations(params)

  # hardwared 的 startup_conditions: 协议 / 训练 / driver view / 告警 全过
  assert params.get("HasAcceptedTerms") == terms_version
  assert params.get("HasAcceptedTermsSP") == terms_version_sp
  assert params.get("CompletedTrainingVersion") == training_version
  assert not params.get_bool("IsDriverViewEnabled")
  assert params.get("Offroad_ExcessiveActuation") is None
  assert params.get("Offroad_ConnectivityNeeded") is None
  # sunnylink consent 记成"已拒绝": 台架不联网上报, consent 页也不会停在 UI 上
  assert params.get("CompletedSunnylinkConsentVersion") == sunnylink_consent_declined
  assert not params.get_bool("SunnylinkEnabled")


def test_skip_first_boot_confirmations_is_idempotent(params):
  headless.skip_first_boot_confirmations(params)
  headless.skip_first_boot_confirmations(params)
  assert params.get("HasAcceptedTerms") == terms_version
