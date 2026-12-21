"""Persistent display settings matching ES200-OP-display-design.md."""
from __future__ import annotations

import json
import os
import threading
from typing import Any

from .config import CANVASES, DEFAULT_BITRATE_KBPS, MAX_BITRATE_KBPS, MIN_BITRATE_KBPS, SETTINGS_PATH

VALID_LAYOUTS = ("fullscreen", "op_left", "op_right")
VALID_OP_RATIOS = (50, 60, 65, 70)
VALID_VIEW_MODES = ("preview", "channel")
VALID_PREVIEW_FORMATS = ("h264_fmp4", "mjpeg")
VALID_CHANNEL_FORMATS = ("hls", "ts")
VALID_SOURCES = ("auto", "mock", "visionipc", "x11")

DEFAULT_SETTINGS: dict[str, Any] = {
  "layout": "op_left",          # fullscreen | op_left | op_right (ES200 8:3 ultrawide split default)
  "opRatio": 60,
  "aspectPreset": "8_3",
  "viewMode": "channel",        # preview | channel
  "previewFormat": "h264_fmp4", # h264_fmp4 | mjpeg
  "channelFormat": "ts",        # ts (low-latency default) | hls
  "bitrateKbps": DEFAULT_BITRATE_KBPS,
  "source": "auto",             # auto | mock | visionipc | x11
  "channelName": "OP 行车分屏",
  "channelGroup": "ES 200",
}


def sanitize_settings(raw: dict[str, Any], base: dict[str, Any] | None = None) -> dict[str, Any]:
  cfg = dict(DEFAULT_SETTINGS if base is None else base)
  if not isinstance(raw, dict):
    return cfg

  layout = raw.get("layout")
  aspect = raw.get("aspectPreset")
  if isinstance(aspect, str) and aspect in CANVASES:
    cfg["aspectPreset"] = aspect
  if isinstance(layout, str) and layout in VALID_LAYOUTS:
    cfg["layout"] = layout

  if "opRatio" in raw:
    try:
      ratio = int(raw["opRatio"])
      if ratio in VALID_OP_RATIOS:
        cfg["opRatio"] = ratio
    except (TypeError, ValueError):
      pass

  view_mode = raw.get("viewMode")
  if isinstance(view_mode, str) and view_mode in VALID_VIEW_MODES:
    cfg["viewMode"] = view_mode

  preview_fmt = raw.get("previewFormat")
  if isinstance(preview_fmt, str) and preview_fmt in VALID_PREVIEW_FORMATS:
    cfg["previewFormat"] = preview_fmt

  channel_fmt = raw.get("channelFormat")
  if isinstance(channel_fmt, str) and channel_fmt in VALID_CHANNEL_FORMATS:
    cfg["channelFormat"] = channel_fmt

  if "bitrateKbps" in raw:
    try:
      br = int(float(raw["bitrateKbps"]))
      cfg["bitrateKbps"] = max(MIN_BITRATE_KBPS, min(MAX_BITRATE_KBPS, br))
    except (TypeError, ValueError):
      pass

  source = raw.get("source")
  if isinstance(source, str) and source in VALID_SOURCES:
    cfg["source"] = source

  for text_key in ("channelName", "channelGroup"):
    val = raw.get(text_key)
    if isinstance(val, str) and val.strip():
      cfg[text_key] = val.strip()[:48]

  return cfg


class DisplaySettingsStore:
  """Thread-safe JSON-backed display settings store."""

  def __init__(self, path: str = SETTINGS_PATH) -> None:
    self._path = path
    self.state_dir = os.path.dirname(os.path.abspath(path))
    self._lock = threading.Lock()
    self._data = self._load()

  def _load(self) -> dict[str, Any]:
    if os.path.isfile(self._path):
      try:
        with open(self._path, encoding="utf-8") as fh:
          return sanitize_settings(json.load(fh))
      except Exception:
        pass
    return dict(DEFAULT_SETTINGS)

  def _save_locked(self) -> None:
    parent = os.path.dirname(self._path)
    if parent:
      os.makedirs(parent, exist_ok=True)
    tmp = self._path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
      json.dump(self._data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, self._path)

  def get(self) -> dict[str, Any]:
    with self._lock:
      return dict(self._data)

  def update(self, patch: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Apply patch and return (new_settings, changed_fields)."""
    with self._lock:
      old = dict(self._data)
      self._data = sanitize_settings(patch, base=old)
      changed = {k: v for k, v in self._data.items() if old.get(k) != v}
      if changed:
        self._save_locked()
      return dict(self._data), changed
