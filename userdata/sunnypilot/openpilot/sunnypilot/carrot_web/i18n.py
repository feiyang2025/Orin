"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
"""Translation catalog access for the sunnypilot Vision web page.

The on-device UI and the browser share the exact same ``.po`` catalogs, so a
string translated once is available everywhere.  This module deliberately uses
only the standard library and does not import the UI stack.
"""

import json
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
TRANSLATIONS_DIR = PACKAGE_DIR.parents[2] / "openpilot" / "selfdrive" / "ui" / "translations"
LANGUAGES_FILE = TRANSLATIONS_DIR / "languages.json"

# Languages whose glyphs are served from the bundled Noto fonts instead of
# relying on whatever the browser happens to have installed.
FONT_FILES = {
  "zh-CHS": "NotoSansCJKsc-Regular.otf",
  "zh-CHT": "NotoSansCJKtc-Regular.otf",
  "ja": "NotoSansCJKjp-Regular.otf",
  "ko": "NotoSansCJKkr-Regular.otf",
  "th": "NotoSansThai-Regular.ttf",
}
FONT_DIR = PACKAGE_DIR.parents[1] / "selfdrive" / "assets" / "fonts"


def _parse_quoted(value: str) -> str:
  value = value.strip()
  if not (value.startswith('"') and value.endswith('"')):
    return ""
  value = value[1:-1]
  out: list[str] = []
  i = 0
  while i < len(value):
    if value[i] == "\\" and i + 1 < len(value):
      c = value[i + 1]
      out.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(c, value[i:i + 2]))
      i += 2
    else:
      out.append(value[i])
      i += 1
  return "".join(out)


def load_po(path: Path) -> dict[str, str]:
  """Return ``msgid -> msgstr`` for a .po file (plurals use the first form)."""
  messages: dict[str, str] = {}
  try:
    lines = path.read_text(encoding="utf-8").splitlines()
  except OSError:
    return messages

  msgid = ""
  msgstr = ""
  plural: dict[int, str] = {}
  plural_idx = 0
  field = ""

  def finish() -> None:
    nonlocal msgid, msgstr, plural, field
    if msgid:
      if plural:
        messages[msgid] = plural.get(0, "")
      elif msgstr:
        messages[msgid] = msgstr
    msgid = msgstr = ""
    plural = {}
    field = ""

  for raw in lines:
    line = raw.strip()
    if not line:
      finish()
      continue
    if line.startswith("#"):
      continue
    if line.startswith("msgid_plural "):
      field = "msgid_plural"
      continue
    if line.startswith("msgid "):
      msgid = _parse_quoted(line[len("msgid "):])
      field = "msgid"
      continue
    if line.startswith("msgstr["):
      idx = int(line[len("msgstr["):line.index("]")])
      plural[idx] = _parse_quoted(line[line.index("]") + 1:])
      plural_idx = idx
      field = "plural"
      continue
    if line.startswith("msgstr "):
      msgstr = _parse_quoted(line[len("msgstr "):])
      field = "msgstr"
      continue
    if line.startswith('"'):
      text = _parse_quoted(line)
      if field == "msgid":
        msgid += text
      elif field == "msgstr":
        msgstr += text
      elif field == "plural":
        plural[plural_idx] = plural.get(plural_idx, "") + text
  finish()
  return messages


def available_languages() -> dict[str, str]:
  """Return ``{native name: code}`` in catalog order."""
  try:
    with LANGUAGES_FILE.open(encoding="utf-8") as fh:
      data = json.load(fh)
  except (OSError, json.JSONDecodeError):
    return {"English": "en"}
  return data if isinstance(data, dict) else {"English": "en"}


def resolve_language(code: str | None, accept_language: str = "") -> str:
  """Pick a supported language from an explicit code or Accept-Language."""
  codes = {v: k for k, v in available_languages().items()}
  if code and code in codes:
    return code

  # Match "zh-CN", "zh-Hans", "pt-BR", ...
  if accept_language:
    requested = [part.split(";")[0].strip().lower() for part in accept_language.split(",") if part.strip()]
    for tag in requested:
      if tag in codes:
        return tag
      base = tag.split("-")[0]
      aliases = {
        "zh": "zh-CHS", "zh-cn": "zh-CHS", "zh-hans": "zh-CHS", "zh-sg": "zh-CHS",
        "zh-tw": "zh-CHT", "zh-hk": "zh-CHT", "zh-hant": "zh-CHT",
        "pt": "pt-BR",
      }
      if tag in aliases and aliases[tag] in codes:
        return aliases[tag]
      for candidate in codes:
        if candidate.lower() == tag or candidate.lower().split("-")[0] == base:
          return candidate
  return "en"


def catalog(code: str | None, accept_language: str = "") -> dict:
  language = resolve_language(code, accept_language)
  return {
    "language": language,
    "languages": [{"code": value, "name": key} for key, value in available_languages().items()],
    "messages": load_po(TRANSLATIONS_DIR / f"app_{language}.po"),
    "fonts": FONT_FILES,
  }


def font_path(name: str) -> Path | None:
  """Only expose the bundled fonts, never arbitrary paths."""
  if name not in FONT_FILES.values():
    return None
  path = FONT_DIR / name
  return path if path.is_file() else None
