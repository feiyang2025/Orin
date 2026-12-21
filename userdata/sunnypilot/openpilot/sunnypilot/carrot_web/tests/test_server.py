"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import json
import threading
import time
from urllib import error, request

import pytest

from openpilot.sunnypilot.carrot_web import server as server_mod
from openpilot.sunnypilot.carrot_web.settings import WebSettings


class _FakeStore:
  def snapshot(self):
    return {"ok": True, "vEgoKph": 42.0, "lead": None}


class _FakeResponse:
  status_code = 200
  content = b'{"sdp": "answer-sdp", "type": "answer"}'
  headers = {"Content-Type": "application/json"}


@pytest.fixture
def web(tmp_path):
  settings = WebSettings(str(tmp_path / "web_settings.json"))
  server = server_mod.make_server("127.0.0.1", 0, state_store=_FakeStore(), settings=settings)
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  try:
    yield server
  finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def _url(server, path: str) -> str:
  return f"http://127.0.0.1:{server.server_port}{path}"


def _get(server, path: str):
  with request.urlopen(_url(server, path), timeout=3) as response:
    return response.status, response.read()


def _post(server, path: str, payload: dict):
  body = json.dumps(payload).encode()
  req = request.Request(_url(server, path), data=body, method="POST",
                        headers={"Content-Type": "application/json"})
  with request.urlopen(req, timeout=3) as response:
    return response.status, response.read()


def test_state_and_index(web):
  status, body = _get(web, "/api/state")
  assert status == 200
  assert json.loads(body)["vEgoKph"] == 42.0

  status, body = _get(web, "/")
  assert status == 200
  assert b"sunnypilot Vision" in body


def test_unknown_static_path_is_not_served_from_parent(web):
  with pytest.raises(error.HTTPError) as excinfo:
    _get(web, "/../server.py")
  assert excinfo.value.code == 404


def test_hud_assets_come_from_the_onroad_asset_directories(web):
  for name in server_mod.UI_ASSETS:
    status, body = _get(web, f"/assets/{name}")
    assert status == 200
    # The registry mixes PNG icons, SVG drawings and the TTF faces the HUD renders with.
    if name.endswith(".ttf"):
      assert body[:4] in (b"\x00\x01\x00\x00", b"true"), name  # sfnt / truetype magic
    elif name.endswith(".svg"):
      assert body.lstrip()[:5] in (b"<svg ", b"<svg>", b"<?xml"), name
    else:
      assert body[:8] == b"\x89PNG\r\n\x1a\n", name


def test_assets_route_serves_nothing_else(web):
  for path in ("/assets/server.py", "/assets/../server.py", "/assets/"):
    with pytest.raises(error.HTTPError) as excinfo:
      _get(web, path)
    assert excinfo.value.code == 404, path


def test_stream_forwards_browser_offer(web, monkeypatch):
  captured = {}

  def fake_post(url, json, timeout):
    captured["url"] = url
    captured["json"] = json
    return _FakeResponse()

  monkeypatch.setattr(server_mod.requests, "post", fake_post)

  status, body = _post(web, "/stream", {"sdp": "browser-offer"})

  assert status == 200
  assert json.loads(body)["sdp"] == "answer-sdp"
  assert captured["json"]["sdp"] == "browser-offer"
  assert captured["json"]["cameras"] == ["road"]
  assert captured["json"]["enabled"] is True


def test_stream_requires_sdp(web):
  with pytest.raises(error.HTTPError) as excinfo:
    _post(web, "/stream", {})
  assert excinfo.value.code == 400


def test_stream_attempts_are_recorded_for_the_browser(web, monkeypatch, caplog):
  # A viewer with no picture is either pointing at an address it cannot reach or
  # was refused by webrtcd, and manager throws a child's stderr away, so the
  # distinction has to be readable straight from the page's own health endpoint.
  class Answer(_FakeResponse):
    content = b'{"sdp": "v=0\\r\\na=candidate:1 1 UDP 1 192.168.195.13 50000 typ host"}'

  monkeypatch.setattr(server_mod.requests, "post", lambda url, json, timeout: Answer())
  offer = "v=0\r\na=candidate:9 1 UDP 1 10.0.0.2 9 typ host"
  assert _post(web, "/stream", {"sdp": offer})[0] == 200

  attempts = json.loads(_get(web, "/api/health")[1])["streamAttempts"]
  assert attempts[-1]["offered"] == ["10.0.0.2"]
  assert attempts[-1]["answered"] == ["192.168.195.13"]

  class Busy(_FakeResponse):
    status_code = 409
    content = b'{"error": "busy", "message": "someone else is connected."}'

  monkeypatch.setattr(server_mod.requests, "post", lambda url, json, timeout: Busy())
  with caplog.at_level("WARNING", logger="carrot_web"):
    with pytest.raises(error.HTTPError) as excinfo:
      _post(web, "/stream", {"sdp": "v=0"})
  assert excinfo.value.code == 409
  assert "someone else is connected" in caplog.text
  assert json.loads(_get(web, "/api/health")[1])["streamAttempts"][-1]["status"] == 409


def test_health_reports_camera_age(web, monkeypatch):
  # The page trusts this number to tell a live camera from a frozen frame, so the
  # endpoint has to expose it even before any MJPEG client has attached.
  from openpilot.sunnypilot.carrot_web import mjpeg

  monkeypatch.setattr(mjpeg, "_last_frame_ts", 0.0)
  status, body = _get(web, "/api/health")
  assert status == 200
  assert json.loads(body)["cameraAge"] is None

  monkeypatch.setattr(mjpeg, "_last_frame_ts", time.monotonic() - 4.0)
  age = json.loads(_get(web, "/api/health")[1])["cameraAge"]
  assert age is not None and age > 1.5


def test_settings_roundtrip(web):
  status, body = _post(web, "/api/settings", {"showHud": False})
  assert status == 200
  assert json.loads(body)["showHud"] is False

  status, body = _get(web, "/api/settings")
  assert json.loads(body)["showHud"] is False


def test_settings_persist_hud_skin(web):
  status, body = _post(web, "/api/settings", {"skin": "sunnypilot-onroad"})
  assert status == 200
  assert json.loads(body)["skin"] == "sunnypilot-onroad"

  status, body = _get(web, "/api/settings")
  assert json.loads(body)["skin"] == "sunnypilot-onroad"


def test_params_catalog_endpoint(web, monkeypatch):
  monkeypatch.setattr(server_mod.params_api, "catalog", lambda: {
    "groups": [{"id": "carrot_vision", "label": "sunnypilot Vision", "count": 1}],
    "params": [{
      "key": "CarrotVisionEnabled", "type": "bool", "value": True,
      "default": False, "modified": True, "group": "carrot_vision",
    }],
  })

  status, body = _get(web, "/api/params")
  data = json.loads(body)
  assert status == 200
  assert data["groups"][0]["id"] == "carrot_vision"
  assert data["params"][0]["key"] == "CarrotVisionEnabled"


def test_param_update_returns_entry(web, monkeypatch):
  captured = {}

  def fake_set(key, value):
    captured["key"] = key
    captured["value"] = value
    return {"key": key, "type": "bool", "value": True, "default": False,
            "modified": True, "group": "carrot_vision"}

  monkeypatch.setattr(server_mod.params_api, "set_param", fake_set)

  status, body = _post(web, "/api/params", {"key": "CarrotVisionEnabled", "value": True})
  assert status == 200
  assert json.loads(body)["value"] is True
  assert captured == {"key": "CarrotVisionEnabled", "value": True}


def test_param_update_rejects_secret(web, monkeypatch):
  def fake_set(key, value):
    raise PermissionError(f"{key} is not editable from the web")

  monkeypatch.setattr(server_mod.params_api, "set_param", fake_set)

  with pytest.raises(error.HTTPError) as excinfo:
    _post(web, "/api/params", {"key": "AccessToken", "value": "x"})
  assert excinfo.value.code == 403


def test_param_update_unknown_key(web, monkeypatch):
  def fake_set(key, value):
    raise server_mod.UnknownKeyName(key)

  monkeypatch.setattr(server_mod.params_api, "set_param", fake_set)

  with pytest.raises(error.HTTPError) as excinfo:
    _post(web, "/api/params", {"key": "Nope", "value": 1})
  assert excinfo.value.code == 400


def test_actions_catalog_endpoint(web, monkeypatch):
  monkeypatch.setattr(server_mod.actions, "catalog", lambda: {
    "actions": [{"id": "calib_view", "group": "hardware", "title": "Camera Calibration", "button": "VIEW"}],
    "action_groups": [{"id": "hardware", "label": "Hardware & Calibration"}],
  })

  status, body = _get(web, "/api/actions")
  data = json.loads(body)
  assert status == 200
  assert data["actions"][0]["id"] == "calib_view"


def test_action_runs_and_returns_fresh_catalog(web, monkeypatch):
  captured = {}

  def fake_perform(action_id, payload):
    captured["id"] = action_id
    captured["payload"] = payload
    return {"ok": True, "dialog": {"title": "Camera Calibration", "text": "fl: 1"}}

  monkeypatch.setattr(server_mod.actions, "perform", fake_perform)
  monkeypatch.setattr(server_mod.actions, "catalog", lambda: {"actions": [], "action_groups": []})

  status, body = _post(web, "/api/action", {"id": "calib_view", "payload": {"camera": "fcam"}})
  data = json.loads(body)
  assert status == 200
  assert data["dialog"]["title"] == "Camera Calibration"
  assert captured == {"id": "calib_view", "payload": {"camera": "fcam"}}


def test_action_rejects_unknown_id(web, monkeypatch):
  def fake_perform(action_id, payload):
    raise server_mod.actions.ActionError(f"unknown action: {action_id}")

  monkeypatch.setattr(server_mod.actions, "perform", fake_perform)

  with pytest.raises(error.HTTPError) as excinfo:
    _post(web, "/api/action", {"id": "nope"})
  assert excinfo.value.code == 400


def test_action_requires_id(web):
  with pytest.raises(error.HTTPError) as excinfo:
    _post(web, "/api/action", {"payload": {}})
  assert excinfo.value.code == 400
