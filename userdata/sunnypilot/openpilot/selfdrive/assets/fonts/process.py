#!/usr/bin/env python3
"""Build the CJK/Thai font subsets used by the raylib UI.

The UI loads the fonts on the fly and asks raylib to rasterize only the
codepoints that occur in the selected language's translation file.  The font
file itself therefore has to contain every glyph we might ask for, otherwise
raylib draws a question mark instead of the character.

This script scans the .po translation catalogs (the same files the extractor
writes) and regenerates the small Noto subsets from a full Noto source font.
It is wired into the SCons build so translations and fonts can never drift
apart: adding a new translated string automatically adds its glyphs.

When no full source font is available (e.g. on a device rebuilding from an
existing checkout) the script validates that the committed subsets already
cover every character and fails with instructions instead of silently
shipping a UI full of "?" boxes.
"""
from __future__ import annotations

import io
import json
import os
import struct
import sys
import tempfile
from pathlib import Path

try:
  from fontTools import subset
  from fontTools.ttLib import TTCollection, TTFont
  HAVE_FONTTOOLS = True
except ImportError:  # device builds may not ship the optional font tooling
  subset = None
  TTCollection = None
  TTFont = None
  HAVE_FONTTOOLS = False

FONT_DIR = Path(__file__).resolve().parent
REPO_ROOT = FONT_DIR.parents[3]
TRANSLATIONS_DIR = REPO_ROOT / "openpilot" / "selfdrive" / "ui" / "translations"
LANGUAGES_FILE = TRANSLATIONS_DIR / "languages.json"

EXTRA_CHARS = "–‑✓×°§•X⚙✕◀▶✔⌫⇧␣○●↳çêüñ–‑✓×°§•€£¥"

# language code -> (output font, Noto Sans CJK face name)
CJK_FONTS = {
  "zh-CHS": ("NotoSansCJKsc-Regular.otf", "Noto Sans CJK SC"),
  "zh-CHT": ("NotoSansCJKtc-Regular.otf", "Noto Sans CJK TC"),
  "ja": ("NotoSansCJKjp-Regular.otf", "Noto Sans CJK JP"),
  "ko": ("NotoSansCJKkr-Regular.otf", "Noto Sans CJK KR"),
}
THAI_FONT = ("NotoSansThai-Regular.ttf", "Noto Sans Thai")

SOURCE_TTC_CANDIDATES = [
  os.environ.get("NOTO_CJK_TTC"),
  str(FONT_DIR / "NotoSansCJK-Regular.ttc"),
  "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
  "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.otf",
]
SOURCE_THAI_CANDIDATES = [
  os.environ.get("NOTO_THAI_FONT"),
  str(FONT_DIR / "NotoSansThai-full.ttf"),
  "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",
]
# Thai faces ship no Latin glyphs, but the UI renders ASCII and version
# numbers with the same fallback font.  Merge in a Latin face so Thai text
# never turns numbers and labels into "?" boxes.
SOURCE_LATIN_CANDIDATES = [
  os.environ.get("NOTO_LATIN_FONT"),
  "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
  str(FONT_DIR / "DejaVuSans.ttf"),
  "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
  str(FONT_DIR / "Inter-Regular.ttf"),
]


def _languages() -> dict[str, str]:
  if not LANGUAGES_FILE.exists():
    return {}
  with LANGUAGES_FILE.open(encoding="utf-8") as f:
    return json.load(f)


def _read_po(code: str) -> set[str]:
  """Characters that this catalog can actually display.

  Only translated text is scanned: msgids are English source strings and may
  contain decorative emoji that no Noto CJK face ships.  Including them would
  fail the glyph check even though the UI never renders them for this
  language.
  """
  po_path = TRANSLATIONS_DIR / f"app_{code}.po"
  if not po_path.exists():
    return set()
  chars: set[str] = set()
  in_msgstr = False
  for raw in po_path.read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if line.startswith("msgid"):
      in_msgstr = False
    elif line.startswith("msgstr"):
      in_msgstr = True
      if " " in line:
        chars.update(line.split(" ", 1)[1])
    elif line.startswith('"') and in_msgstr:
      chars.update(line)
  return chars


def _is_best_effort(ch: str) -> bool:
  """Decorative emoji/symbols that Noto CJK does not ship."""
  cp = ord(ch)
  return 0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF


def _needed_chars(codes) -> set[str]:
  """Characters actually requested by the UI for the given catalogs."""
  chars = set(map(chr, range(32, 127))) | set(EXTRA_CHARS)
  for code in codes:
    chars |= _read_po(code)
  return chars


def _thai_needed_chars() -> set[str]:
  return _needed_chars(["th"])


def _verifiable_chars(codes) -> set[str]:
  """Characters that must exist or the UI would show question marks.

  The icon-ish EXTRA characters are best-effort: Noto Sans CJK and Noto Sans
  Thai do not ship every symbol (backspace, gear, ...) and those are not part
  of the translated copy.  Translated text and plain ASCII are mandatory.
  """
  chars = set(map(chr, range(32, 127)))
  for code in codes:
    chars |= _read_po(code)
  return {ch for ch in chars if not _is_best_effort(ch)}


def _find_source_ttc() -> Path | None:
  for candidate in SOURCE_TTC_CANDIDATES:
    if candidate and Path(candidate).exists():
      return Path(candidate)
  return None


def _find_thai_source() -> Path | None:
  for candidate in SOURCE_THAI_CANDIDATES:
    if candidate and Path(candidate).exists():
      return Path(candidate)
  return None


def _find_latin_source() -> Path | None:
  for candidate in SOURCE_LATIN_CANDIDATES:
    if candidate and Path(candidate).exists():
      return Path(candidate)
  return None


def _merge_thai(thai_source: Path, latin_source: Path) -> TTFont:
  """Return a Thai font that also carries Latin and common UI symbols."""
  from fontTools.merge import Merger
  from fontTools.ttLib.scaleUpem import scale_upem

  thai = TTFont(str(thai_source))
  latin = TTFont(str(latin_source))
  temp_path: str | None = None
  try:
    # DejaVu is 2048 upem while Noto is 1000; scale it and drop its layout
    # tables so the merger cannot trip over incompatible GSUB/GPOS rules.
    if latin["head"].unitsPerEm != thai["head"].unitsPerEm:
      scale_upem(latin, thai["head"].unitsPerEm)
      for tag in ("GSUB", "GPOS", "GDEF", "BASE", "JSTF", "MATH"):
        if tag in latin:
          del latin[tag]
      fd, temp_path = tempfile.mkstemp(suffix=".ttf")
      os.close(fd)
      latin.save(temp_path)
      latin_path = temp_path
    else:
      latin_path = str(latin_source)
    merged = Merger().merge([str(thai_source), latin_path])
  finally:
    if temp_path is not None:
      os.unlink(temp_path)
  merged["head"].modified = thai["head"].modified
  merged["head"].created = thai["head"].created
  return merged


def _load_face(source: Path, face_name: str) -> TTFont:
  if source.suffix.lower() == ".ttc":
    collection = TTCollection(str(source))
    for font in collection.fonts:
      if font["name"].getDebugName(4) == face_name:
        return font
    raise RuntimeError(f"{face_name!r} not found in {source}")
  return TTFont(str(source))


def _subset(font: TTFont, codepoints: set[int]) -> bytes:
  modified = font["head"].modified
  created = font["head"].created
  font.recalcTimestamp = False
  options = subset.Options()
  options.layout_features = ["*"]
  options.name_IDs = ["*"]
  options.name_legacy = True
  options.name_languages = ["*"]
  options.notdef_outline = True
  options.recalc_bounds = True
  options.recalc_timestamp = False
  options.drop_tables += ["DSIG"]
  subsetter = subset.Subsetter(options=options)
  subsetter.populate(unicodes=codepoints)
  subsetter.subset(font)
  # Keep the generated font byte-for-byte reproducible: fontTools otherwise
  # stamps head.created/head.modified with the current time on every build.
  font["head"].modified = modified
  font["head"].created = created
  buf = io.BytesIO()
  font.save(buf)
  return buf.getvalue()


def _u16(data: bytes, offset: int) -> int:
  return struct.unpack_from(">H", data, offset)[0]


def _u32(data: bytes, offset: int) -> int:
  return struct.unpack_from(">I", data, offset)[0]


def _cmap_subtables(data: bytes) -> list[tuple[int, int, int]]:
  """Return ``(platform, encoding, offset)`` for every cmap subtable."""
  num_tables = _u16(data, 4)
  cmap_offset = None
  for i in range(num_tables):
    record = 12 + i * 16
    if data[record:record + 4] == b"cmap":
      cmap_offset = _u32(data, record + 8)
      break
  if cmap_offset is None:
    return []
  subtables = []
  for i in range(_u16(data, cmap_offset + 2)):
    record = cmap_offset + 4 + i * 8
    subtables.append((_u16(data, record), _u16(data, record + 2), cmap_offset + _u32(data, record + 4)))
  return subtables


def _cmap_format_4(data: bytes, offset: int, out: set[int]) -> None:
  seg_count = _u16(data, offset + 6) // 2
  end_codes = offset + 14
  start_codes = end_codes + 2 * seg_count + 2
  id_deltas = start_codes + 2 * seg_count
  id_range_offsets = id_deltas + 2 * seg_count
  for i in range(seg_count):
    end = _u16(data, end_codes + 2 * i)
    start = _u16(data, start_codes + 2 * i)
    delta = _u16(data, id_deltas + 2 * i)
    range_offset = _u16(data, id_range_offsets + 2 * i)
    for codepoint in range(start, end + 1):
      if codepoint == 0xFFFF:
        continue
      if range_offset == 0:
        glyph = (codepoint + delta) & 0xFFFF
      else:
        address = id_range_offsets + 2 * i + range_offset + 2 * (codepoint - start)
        if address + 2 > len(data):
          continue
        glyph = _u16(data, address)
        if glyph:
          glyph = (glyph + delta) & 0xFFFF
      if glyph:
        out.add(codepoint)


def _cmap_coverage(data: bytes, offset: int) -> set[int]:
  """Decode the Unicode mappings of one cmap subtable without fontTools."""
  out: set[int] = set()
  fmt = _u16(data, offset)
  if fmt == 0:
    for codepoint in range(256):
      if data[offset + 6 + codepoint]:
        out.add(codepoint)
  elif fmt == 4:
    _cmap_format_4(data, offset, out)
  elif fmt == 6:
    first = _u16(data, offset + 6)
    count = _u16(data, offset + 8)
    for i in range(count):
      if _u16(data, offset + 10 + 2 * i):
        out.add(first + i)
  elif fmt in (12, 13):
    groups = _u16(data, offset + 12)
    for i in range(groups):
      record = offset + 16 + i * 12
      start, end, glyph = _u32(data, record), _u32(data, record + 4), _u32(data, record + 8)
      for codepoint in range(start, end + 1):
        mapped = glyph + (codepoint - start) if fmt == 12 else glyph
        if mapped:
          out.add(codepoint)
  return out


def _coverage(path: Path) -> set[int]:
  """Codepoints a font can render.

  Uses a tiny cmap reader instead of fontTools so the SCons build can validate
  the committed subsets on devices that only have the runtime dependencies.
  """
  data = path.read_bytes()
  out: set[int] = set()
  for _platform, _encoding, offset in _cmap_subtables(data):
    try:
      out |= _cmap_coverage(data, offset)
    except (struct.error, ValueError):
      continue
  return out


def _verify(output: Path, codepoints: set[int]) -> list[str]:
  if not output.exists():
    return [f"missing font {output.name}"]
  missing = codepoints - _coverage(output)
  return sorted(chr(c) for c in missing)


def _write_if_changed(path: Path, data: bytes) -> None:
  if path.exists() and path.read_bytes() == data:
    return
  path.write_bytes(data)
  print(f"wrote {path.name} ({len(data)} bytes)")


def _validate(required_by_font: dict[str, set[int]]) -> list[str]:
  problems: list[str] = []
  for output_name, codepoints in required_by_font.items():
    problems += _verify(FONT_DIR / output_name, codepoints)
  return problems


def main() -> int:
  cjk_codepoints = {ord(c) for c in _needed_chars(CJK_FONTS) if c not in "\n\r\t"}
  thai_codepoints = {ord(c) for c in _thai_needed_chars() if c not in "\n\r\t"}
  required_by_font = {output_name: {ord(c) for c in _verifiable_chars(CJK_FONTS) if c not in "\n\r\t"}
                      for _, (output_name, _) in CJK_FONTS.items()}
  required_by_font[THAI_FONT[0]] = {ord(c) for c in _verifiable_chars(["th"]) if c not in "\n\r\t"}

  source_ttc = _find_source_ttc()
  thai_source = _find_thai_source()
  latin_source = _find_latin_source()

  if not HAVE_FONTTOOLS:
    # Device builds may not ship the optional font tooling: validate the
    # committed subsets instead of producing a UI with missing glyphs.
    problems = _validate(required_by_font)
    if problems:
      print("Fonts are missing glyphs required by the translation catalogs:", file=sys.stderr)
      print("  " + " ".join(sorted(set(problems))[:200]), file=sys.stderr)
      print("Install fontTools and the Noto fonts (or set NOTO_CJK_TTC) to regenerate.", file=sys.stderr)
      return 1
    print("Translation glyphs are covered by the committed fonts.")
    return 0

  if source_ttc is not None:
    for code, (output_name, face_name) in CJK_FONTS.items():
      try:
        font = _load_face(source_ttc, face_name)
      except Exception as exc:
        print(f"warning: skipping {face_name}: {exc}", file=sys.stderr)
        continue
      _write_if_changed(FONT_DIR / output_name, _subset(font, cjk_codepoints))

  if thai_source is not None and latin_source is not None:
    try:
      merged = _merge_thai(thai_source, latin_source)
      _write_if_changed(FONT_DIR / THAI_FONT[0], _subset(merged, thai_codepoints))
    except Exception as exc:
      print(f"warning: could not regenerate {THAI_FONT[0]}: {exc}", file=sys.stderr)

  # Final guard: never leave the build with a font that cannot render the
  # translations we just scanned.
  problems = _validate(required_by_font)
  if problems:
    print("Generated fonts are still missing glyphs:", file=sys.stderr)
    print("  " + " ".join(sorted(set(problems))[:200]), file=sys.stderr)
    return 1
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
