"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
"""Tiny JSON-backed settings store for the sunnypilot Vision page."""


import json
import os
import tempfile
import threading
from typing import Any

from .config import CARROT_WEB_SETTINGS_PATH

DEFAULT_SETTINGS: dict[str, Any] = {
  "showHud": True,
  "showSpeed": True,
  "mirror": False,
  # "auto" follows the browser language; otherwise a locale code from
  # languages.json (for example "zh-CHS").
  "language": "auto",
  # HUD look. "sunnypilot" keeps the original card; "sunnypilot-onroad" is the
  # larger onroad-style layout, "sunnypilot-minimal" floats the cluster over the
  # road and "sunnypilot-glass" puts it in a frosted card. Ids match the SKINS
  # registry in web/vision.js.
  "skin": "sunnypilot",
}


class WebSettings:
  def __init__(self, path: str = CARROT_WEB_SETTINGS_PATH):
    self._path = path
    self._lock = threading.Lock()
    self._data = dict(DEFAULT_SETTINGS)
    self._load()

  def _load(self) -> None:
    try:
      with open(self._path, encoding="utf-8") as fh:
        data = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
      return
    if isinstance(data, dict):
      merged = dict(DEFAULT_SETTINGS)
      merged.update({key: value for key, value in data.items() if key in DEFAULT_SETTINGS})
      self._data = merged

  def get(self) -> dict[str, Any]:
    with self._lock:
      return dict(self._data)

  def update(self, patch: dict[str, Any]) -> dict[str, Any]:
    with self._lock:
      for key, value in patch.items():
        if key in DEFAULT_SETTINGS and isinstance(value, type(DEFAULT_SETTINGS[key])):
          self._data[key] = value
      self._save_locked()
      return dict(self._data)

  def _save_locked(self) -> None:
    directory = os.path.dirname(self._path)
    try:
      os.makedirs(directory, exist_ok=True)
      fd, tmp = tempfile.mkstemp(dir=directory, prefix=".web_settings.", suffix=".json")
      with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(self._data, fh)
      os.replace(tmp, self._path)
    except OSError:
      # A read-only or missing /data must not take the viewer down.
      pass
