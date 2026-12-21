"""Shared ephemeral Params store for cross-process runtime state.

The upstream device build keeps this in ``/dev/shm/params``. That path is not
available on every PC (and does not exist on Windows), so use the same location
when it does exist and fall back to a stable per-machine temp directory. Every
process must construct this the same way or vision/BSM state will not be seen by
controls and the UI.

Set ``SUNNYPILOT_MEMORY_PARAMS_PATH`` to force a specific directory (useful for
tests or multi-instance setups).
"""
from __future__ import annotations

import os
import platform
import tempfile
from functools import lru_cache
from pathlib import Path

from openpilot.common.params import Params


@lru_cache(maxsize=1)
def memory_params_path() -> str:
  override = os.environ.get("SUNNYPILOT_MEMORY_PARAMS_PATH", "").strip()
  if override:
    return override

  # Match existing sunnypilot behavior on macOS: use the normal params store.
  if platform.system() == "Darwin":
    return ""

  shm = Path("/dev/shm")
  try:
    if shm.is_dir() and os.access(shm, os.W_OK):
      return str(shm / "params")
  except OSError:
    pass

  return str(Path(tempfile.gettempdir()) / "sunnypilot_params")


def get_memory_params() -> Params:
  """Return a Params instance backed by the shared ephemeral store."""
  return Params(memory_params_path())
