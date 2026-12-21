"""Configuration constants and runtime paths for ES200 OP display service."""
from __future__ import annotations

import os
import socket

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(PACKAGE_DIR, "web")

DEFAULT_HOST = os.environ.get("DISPLAY_HOST", "0.0.0.0")
# Reuse carrot_web's port 7000 by default (8080 is occupied by hwmon-8080.service on Orin)
DEFAULT_PORT = int(os.environ.get("DISPLAY_PORT", "7000"))

STATE_DIR = os.environ.get(
  "DISPLAY_STATE_DIR",
  os.path.join(os.path.dirname(PACKAGE_DIR), "state"),
)
SETTINGS_PATH = os.path.join(STATE_DIR, "display_settings.json")

# Encoded canvas and OP/map split are independent. The CarPlay viewport may be
# narrower than the physical display when the player or sidebar reserves space.
OUTPUT_WIDTH = 1600
OUTPUT_HEIGHT = 600
CANVASES = {
  "8_3": (OUTPUT_WIDTH, OUTPUT_HEIGHT),
  "12_5": (1920, 800),
  "11_5": (1584, 720),
  "2_1": (1440, 720),
  "16_9": (1280, 720),
}
OUTPUT_FPS = 20
DEFAULT_BITRATE_KBPS = 3000
MIN_BITRATE_KBPS = 1500
MAX_BITRATE_KBPS = 12000

# HLS ring buffer parameters (1s segments, 4 segments window for low latency)
HLS_SEGMENT_SECONDS = 1.0
HLS_WINDOW_SEGMENTS = 4

# Idle shutdown timeout for on-demand encoder when no viewer is pulling frames
ENCODER_IDLE_TIMEOUT_S = float(os.environ.get("DISPLAY_IDLE_TIMEOUT", "15.0"))


def default_route_ip() -> str:
  """Return the local LAN IP on the default route without sending packets."""
  sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
  try:
    sock.connect(("172.20.10.1", 80))
    return sock.getsockname()[0]
  except OSError:
    try:
      sock.connect(("8.8.8.8", 53))
      return sock.getsockname()[0]
    except OSError:
      return "127.0.0.1"
  finally:
    sock.close()
