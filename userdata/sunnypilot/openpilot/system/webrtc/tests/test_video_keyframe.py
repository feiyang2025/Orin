import asyncio
import itertools

from openpilot.system.webrtc.device import video as video_mod
from openpilot.system.webrtc.device.video import LiveStreamVideoStreamTrack

SERVICE = "livestreamNarrowRoadEncodeData"


class _Idx:
  def __init__(self, flags: int):
    self.flags = flags


class _EncodeData:
  def __init__(self, flags: int):
    self.idx = _Idx(flags)
    self.header = b""
    self.data = b""


class _FakeMessage:
  def __init__(self, flags: int):
    setattr(self, SERVICE, _EncodeData(flags))

  def which(self) -> str:
    return SERVICE


def _make_track(mocker) -> LiveStreamVideoStreamTrack:
  mocker.patch.object(video_mod.messaging, "sub_sock", return_value=mocker.Mock())
  return LiveStreamVideoStreamTrack("driver")


def test_starts_on_keyframe(mocker):
  track = _make_track(mocker)
  mocker.patch.object(video_mod.messaging, "recv_one_or_none", return_value=_FakeMessage(video_mod.V4L2_BUF_FLAG_KEYFRAME))

  packet = asyncio.run(track.recv())

  assert track._seen_keyframe
  assert packet.pts is not None


def test_starts_mid_gop_after_keyframe_timeout(mocker):
  track = _make_track(mocker)
  mocker.patch.object(video_mod.messaging, "recv_one_or_none", return_value=_FakeMessage(0))

  # One second per clock read: the third comparison crosses the 3 s budget.
  clock = itertools.count(1)
  mocker.patch.object(video_mod.time, "monotonic", side_effect=lambda: float(next(clock)))

  packet = asyncio.run(asyncio.wait_for(track.recv(), timeout=2))

  assert track._seen_keyframe
  assert packet.pts is not None


def test_keyframe_gate_resets_when_video_is_disabled(mocker):
  track = _make_track(mocker)
  track._seen_keyframe = True
  track._keyframe_wait_started_at = 12.0

  track.enable(False)

  assert not track._seen_keyframe
  assert track._keyframe_wait_started_at is None
