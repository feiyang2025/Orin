import asyncio
from dataclasses import dataclass
import struct
import time

from teleoprtc.tracks import TiciVideoStreamTrack

from openpilot.cereal import messaging
from openpilot.common.realtime import DT_MDL
from openpilot.common.params import Params


# v4l2 buffer flag marking an encoded keyframe (linux/videodev2.h)
V4L2_BUF_FLAG_KEYFRAME = 0x8

# A viewer attaches at an arbitrary point in the GOP, but an H.264 decoder can
# only start on SPS/PPS + IDR. Wait for a keyframe so the browser does not sit
# on a blank video until the next one. If an unexpected backend never marks one
# (or never honours the keyframe request), fall through instead of hanging.
KEYFRAME_WAIT_TIMEOUT_SECONDS = 3.0

# arbitrary 16-byte UUID identifying openpilot frame-timing SEI messages
TIMING_SEI_UUID = bytes([
  0xa5, 0xe0, 0xc4, 0xa4, 0x5b, 0x6e, 0x4e, 0x1e,
  0x9c, 0x7e, 0x12, 0x34, 0x56, 0x78, 0x9a, 0xbc,
])
_SEI_PREFIX = b'\x00\x00\x00\x01\x06\x05\x30' + TIMING_SEI_UUID


@dataclass(frozen=True)
class EncodedVideoFrame:
  data: bytes
  pts: int

  def __bytes__(self) -> bytes:
    return self.data


class LiveStreamVideoStreamTrack(TiciVideoStreamTrack):
  camera_to_sock_mapping = {
    "driver": "livestreamCabinEncodeData",
    "wideRoad": "livestreamWideRoadEncodeData",
    "road": "livestreamNarrowRoadEncodeData",
  }

  def __init__(self, camera_type: str, video_enabled: bool = True):
    super().__init__(camera_type, DT_MDL)

    self._camera_type = camera_type
    self._sock = self._make_sock(camera_type)
    self._pts = 0
    self._t0_ns = time.monotonic_ns()
    self.timing_sei_enabled = False
    self.params = Params()
    self._seen_keyframe = False
    self._keyframe_wait_started_at: float | None = None
    self.video_enabled = video_enabled

  def stop(self) -> None:
    super().stop()
    self._sock = None

  def _make_sock(self, camera_type: str) -> messaging.SubSocket:
    return messaging.sub_sock(self.camera_to_sock_mapping[camera_type], conflate=True)

  def switch_camera(self, camera_type: str) -> None:
    self._camera_type = camera_type
    self._seen_keyframe = False
    self._keyframe_wait_started_at = None
    self._sock = self._make_sock(camera_type)

  def enable(self, enabled: bool):
    self.video_enabled = enabled
    if not enabled:
      self._seen_keyframe = False
      self._keyframe_wait_started_at = None

  def request_keyframe(self) -> None:
    self.params.put("LivestreamRequestKeyframe", True, block=False)

  def _build_frame_data(self, msg) -> bytes:
    encode_data = getattr(msg, msg.which())
    if not self.timing_sei_enabled:
      return encode_data.header + encode_data.data

    idx = encode_data.idx
    sei_nal = _SEI_PREFIX + struct.pack('>4d',
      (idx.timestampEof - idx.timestampSof) / 1e6,
      (msg.logMonoTime - idx.timestampEof) / 1e6,
      (time.monotonic_ns() - msg.logMonoTime) / 1e6,
      time.time() * 1000,  # noqa: TID251
    ) + b'\x80'
    return encode_data.header + sei_nal + encode_data.data

  async def recv(self):
    while True:
      # while video is disabled, pause here without returning
      if not self.video_enabled:
        await asyncio.sleep(0.005)
        continue

      assert self._sock is not None
      msg = messaging.recv_one_or_none(self._sock)
      if msg is not None:
        if not self._seen_keyframe:
          is_keyframe = bool(getattr(msg, msg.which()).idx.flags & V4L2_BUF_FLAG_KEYFRAME)
          if is_keyframe:
            self._seen_keyframe = True
            self._keyframe_wait_started_at = None
            self.params.put("LivestreamRequestKeyframe", False, block=False)
          else:
            if self._keyframe_wait_started_at is None:
              self._keyframe_wait_started_at = time.monotonic()
            if time.monotonic() - self._keyframe_wait_started_at < KEYFRAME_WAIT_TIMEOUT_SECONDS:
              continue
            # Keep the viewer alive on an unexpected encoder backend; it can
            # still recover on the next keyframe.
            self._seen_keyframe = True
            self._keyframe_wait_started_at = None
            self._logger.warning("%s no keyframe within %.1fs, starting mid-GOP",
                                 self.camera_to_sock_mapping[self._camera_type], KEYFRAME_WAIT_TIMEOUT_SECONDS)
        break
      await asyncio.sleep(0.005)

    self._pts =  ((time.monotonic_ns() - self._t0_ns) * self._clock_rate) // 1_000_000_000
    self.log_debug("track sending frame %d", self._pts)

    return EncodedVideoFrame(self._build_frame_data(msg), self._pts)
