import asyncio
import json
import types

from openpilot.system.webrtc import sdp, webrtcd


def _offer() -> str:
  return "\r\n".join([
    "v=0",
    "o=- 1 1 IN IP4 0.0.0.0",
    "a=candidate:1 1 udp 2130706431 192.168.1.20 5000 typ host",
    "a=candidate:2 1 udp 1694498815 8f3a1c2e-1234-4b1a-9c5d-abcdef012345.local 5000 typ host",
    "a=end-of-candidates",
    "m=video 9 UDP/TLS/RTP/SAVPF 96",
    "",
  ])


def test_sanitizer_strips_mdns_and_end_of_candidates_on_pc(monkeypatch):
  monkeypatch.setattr(sdp, "PC", True)
  cleaned = sdp.sanitize_browser_sdp(_offer())

  assert "192.168.1.20" in cleaned
  assert ".local" not in cleaned
  assert "a=end-of-candidates" not in cleaned
  assert cleaned.endswith("\r\n")


def test_sanitizer_keeps_offer_on_device(monkeypatch):
  monkeypatch.setattr(sdp, "PC", False)
  offer = _offer()

  assert sdp.sanitize_browser_sdp(offer) == offer


def test_pc_answers_from_every_interface(monkeypatch):
  # A viewer on another network (VPN, a second LAN) has to be handed a candidate
  # it can reach, so on PC the media socket must not be pinned to one address.
  monkeypatch.setattr(webrtcd, "PC", True)
  monkeypatch.setattr(webrtcd, "_default_route_ip", lambda: "192.168.195.13")

  assert webrtcd._bind_address() is None


def test_device_stays_pinned_to_its_default_route(monkeypatch):
  monkeypatch.setattr(webrtcd, "PC", False)
  monkeypatch.setattr(webrtcd, "_default_route_ip", lambda: "192.168.195.13")

  assert webrtcd._bind_address() == "192.168.195.13"


def test_handle_get_stream_sanitizes_before_building_session(monkeypatch, mocker):
  monkeypatch.setattr(sdp, "PC", True)
  mocker.patch.object(webrtcd, "cloudlog")
  captured = {}

  class FakeSession:
    def __init__(self, body):
      captured["sdp"] = body.sdp
      self.identifier = "session-id"
      self.video_enabled = True
      self.run_task = None

    async def get_answer(self):
      return types.SimpleNamespace(sdp="answer-sdp", type="answer")

    def start(self):
      loop = asyncio.get_running_loop()
      self.run_task = loop.create_future()
      self.run_task.set_result(None)

    async def stop(self):
      pass

  mocker.patch.object(webrtcd, "StreamSession", FakeSession)

  body = json.dumps({"sdp": _offer(), "cameras": ["road"], "enabled": True}).encode()
  status, _, _ = asyncio.run(webrtcd.handle_get_stream(webrtcd.ServerState(), body, "application/json"))

  assert status == 200
  assert "192.168.1.20" in captured["sdp"]
  assert ".local" not in captured["sdp"]
  assert "a=end-of-candidates" not in captured["sdp"]
