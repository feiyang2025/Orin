from openpilot.sunnypilot.carrot_web import mjpeg


class _Handler:
  def __init__(self, path: str):
    self.path = path


def test_requested_width_defaults_to_the_configured_preview():
  assert mjpeg._requested_width(_Handler("/video.mjpg"), 1928) == mjpeg.OUT_WIDTH


def test_requested_width_follows_the_window_and_clamps_to_the_frame():
  assert mjpeg._requested_width(_Handler("/video.mjpg?width=1280&ts=1"), 1928) == 1280
  # Asking for the native size or more means "do not resize at all".
  assert mjpeg._requested_width(_Handler("/video.mjpg?width=1928"), 1928) == 0
  assert mjpeg._requested_width(_Handler("/video.mjpg?width=4000"), 1928) == 0
  # A garbled query must not take the stream down.
  assert mjpeg._requested_width(_Handler("/video.mjpg?width=nope"), 1928) == mjpeg.OUT_WIDTH
