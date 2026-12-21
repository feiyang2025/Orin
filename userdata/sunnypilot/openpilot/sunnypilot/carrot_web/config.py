"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
import os
import socket

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(PACKAGE_DIR, "web")

DEFAULT_HOST = os.environ.get("CARROT_WEB_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("CARROT_WEB_PORT", "7000"))

# Keep web user state outside the git tree so a reset/sync does not wipe it.
# On a device /data persists across updates; on a PC fall back to the user cache.
_DEFAULT_DATA_DIR = "/data/carrot" if os.path.isdir("/data") else os.path.expanduser("~/.cache/sunnypilot/carrot")
CARROT_DATA_DIR = os.environ.get("CARROT_DATA_DIR", _DEFAULT_DATA_DIR)
CARROT_STATE_DIR = os.path.join(CARROT_DATA_DIR, "state")
CARROT_WEB_SETTINGS_PATH = os.path.join(CARROT_STATE_DIR, "web_settings.json")


def default_route_ip() -> str | None:
  """Return the source address of the default route without sending a packet."""
  sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
  try:
    sock.connect(("8.8.8.8", 53))
    return sock.getsockname()[0]
  except OSError:
    return None
  finally:
    sock.close()
