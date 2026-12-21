"""Opt-in AR preview for an isolated PC bench, bound to the current mock process."""
import os
from pathlib import Path


def ar_bench_active() -> bool:
  if os.getenv("HEADLESS") != "1" or "pandad" not in os.getenv("BLOCK", "").split(","):
    return False
  try:
    marker = Path("/run/sunnypilot-ar-bench.pid")
    if marker.stat().st_uid != 0 or marker.stat().st_mode & 0o022:
      return False
    pid, start = marker.read_text().split()
    process = Path("/proc") / str(int(pid))
    return ((process / "stat").read_text().split()[21] == start and
            b"/tmp/mock_panda_can.py" in (process / "cmdline").read_bytes().split(b"\0"))
  except (OSError, ValueError, IndexError):
    return False
