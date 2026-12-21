#!/usr/bin/env python3
"""Generate the cockpit HUD pictures the browser draws with drawImage.

The on-device UI paints its own textures; the browser HUD needs the same few
pictures as standalone files.  Everything here is deterministic vector art, so
the checked-in output can be reviewed as text and regenerated at any time:

  python3 openpilot/sunnypilot/carrot_web/gen_cockpit_assets.py

Output lands in carrot_web/web/assets and is served from /assets/ (server.py
maps the names in UI_ASSETS).  Keep the SVGs small: the car is drawn a few
hundred pixels tall, the status icons about 30.
"""

from __future__ import annotations

import os

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "web", "assets")

# --- status bar icons -------------------------------------------------------
# 24x24 stroke icons, white on transparent so the HUD can dim them with
# globalAlpha and the card background shows through.

ICON_HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" '
             'viewBox="0 0 24 24" fill="none" stroke="#ffffff" stroke-width="1.8" '
             'stroke-linecap="round" stroke-linejoin="round">')
ICON_TAIL = "</svg>"

ICONS = {
  # three arcs and the dot, the usual Wi-Fi wedge
  "ic_wifi.svg": (
    '<path d="M3.5 9.5a13 13 0 0 1 17 0"/>'
    '<path d="M6.5 13a8.5 8.5 0 0 1 11 0"/>'
    '<path d="M9.5 16.4a4 4 0 0 1 5 0"/>'
    '<circle cx="12" cy="19.2" r="1.1" fill="#ffffff" stroke="none"/>'
  ),
  # four bars of increasing height: no operator logo, just the signal
  "ic_cell.svg": (
    '<rect x="3.2" y="14.5" width="3.2" height="5.2" rx="0.8" fill="#ffffff" stroke="none"/>'
    '<rect x="8.0" y="11.4" width="3.2" height="8.3" rx="0.8" fill="#ffffff" stroke="none"/>'
    '<rect x="12.8" y="8.3" width="3.2" height="11.4" rx="0.8" fill="#ffffff" stroke="none"/>'
    '<rect x="17.6" y="5.2" width="3.2" height="14.5" rx="0.8" fill="#ffffff" stroke="none"/>'
  ),
  # satellite dish: a bowl, a feed and the mast
  "ic_sat.svg": (
    '<path d="M4.6 13.8a8 8 0 0 1 5.6-9.2"/>'
    '<path d="M7.2 16.4a11.5 11.5 0 0 0 9.2-9.2"/>'
    '<path d="M6.4 17.2 17.6 6"/>'
    '<circle cx="18.4" cy="5.2" r="1.4"/>'
    '<path d="M9.8 14.2 5 19"/>'
  ),
  # thermometer with a bulb
  "ic_thermo.svg": (
    '<path d="M10 14.2V5.8a2 2 0 0 1 4 0v8.4a4.2 4.2 0 1 1-4 0Z"/>'
    '<path d="M12 8.5v7.2"/>'
  ),
  # battery / system voltage: a bolt
  "ic_volt.svg": (
    '<path d="M13.2 2.8 5.8 13.6h5.3l-1 7.6 7.9-11.2h-5.5Z" fill="#ffffff" stroke="none"/>'
  ),
}

# --- navigation arrow -------------------------------------------------------
# A lane-change / turn arrow: stem then a bend, both directions mirrored.

TURN_HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" '
             'viewBox="0 0 24 24" fill="none" stroke="#ffffff" stroke-width="2.2" '
             'stroke-linecap="round" stroke-linejoin="round">')
TURN_LEFT = (
  '<path d="M18 20V12.5A4.5 4.5 0 0 0 13.5 8H6"/>'
  '<path d="M10 4 6 8l4 4"/>'
)
TURN_RIGHT = (
  '<path d="M6 20v-7.5A4.5 4.5 0 0 1 10.5 8H18"/>'
  '<path d="M14 4l4 4-4 4"/>'
)

# --- the car, seen from above ----------------------------------------------
# 200x400 so the HUD can size it by height and keep the width at half of that.
# The reference screenshots use a photo; this keeps the same silhouette, glass
# and light placement so the card reads the same at a glance.

CAR = """<svg xmlns="http://www.w3.org/2000/svg" width="200" height="400" viewBox="0 0 200 400">
  <defs>
    <linearGradient id="body" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0" stop-color="#8d97a1"/>
      <stop offset="0.14" stop-color="#dfe6ec"/>
      <stop offset="0.42" stop-color="#ffffff"/>
      <stop offset="0.62" stop-color="#f2f6f9"/>
      <stop offset="0.88" stop-color="#c6d0d9"/>
      <stop offset="1" stop-color="#7f8993"/>
    </linearGradient>
    <linearGradient id="glass" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#33404f"/>
      <stop offset="0.55" stop-color="#1a2431"/>
      <stop offset="1" stop-color="#0e151e"/>
    </linearGradient>
    <linearGradient id="roof" x1="0" y1="0" x2="1" y2="0">
      <stop offset="0" stop-color="#b9c3cc"/>
      <stop offset="0.5" stop-color="#f5f8fa"/>
      <stop offset="1" stop-color="#b3bdc7"/>
    </linearGradient>
    <linearGradient id="light" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#ffffff"/>
      <stop offset="1" stop-color="#bfe6ff"/>
    </linearGradient>
  </defs>
  <ellipse cx="100" cy="202" rx="96" ry="194" fill="#000000" opacity="0.45"/>
  <!-- wheels, slightly proud of the body -->
  <g fill="#12151a">
    <rect x="4" y="76" width="32" height="70" rx="13"/>
    <rect x="164" y="76" width="32" height="70" rx="13"/>
    <rect x="4" y="262" width="32" height="70" rx="13"/>
    <rect x="164" y="262" width="32" height="70" rx="13"/>
  </g>
  <g fill="#2a2f36">
    <rect x="10" y="86" width="20" height="50" rx="8"/>
    <rect x="170" y="86" width="20" height="50" rx="8"/>
    <rect x="10" y="272" width="20" height="50" rx="8"/>
    <rect x="170" y="272" width="20" height="50" rx="8"/>
  </g>
  <!-- mirrors -->
  <rect x="22" y="112" width="18" height="11" rx="5" fill="#dfe6ec"/>
  <rect x="160" y="112" width="18" height="11" rx="5" fill="#dfe6ec"/>
  <!-- body -->
  <rect x="36" y="16" width="128" height="368" rx="40" fill="url(#body)" stroke="#f8fbfd" stroke-width="2"/>
  <!-- hood creases -->
  <path d="M54 56 Q100 36 146 56" fill="none" stroke="#c3ccd4" stroke-width="2"/>
  <path d="M56 70 Q100 52 144 70" fill="none" stroke="#d7dfe6" stroke-width="1.5"/>
  <!-- windshield -->
  <path d="M58 98 Q100 82 142 98 L135 140 Q100 151 65 140 Z" fill="url(#glass)"/>
  <!-- roof and sunroof -->
  <rect x="60" y="140" width="80" height="104" rx="18" fill="url(#roof)"/>
  <rect x="69" y="148" width="62" height="88" rx="12" fill="#18202a"/>
  <path d="M69 236 Q100 247 131 236" fill="none" stroke="#3c4a5c" stroke-width="2"/>
  <!-- rear window -->
  <path d="M64 244 Q100 255 136 244 L143 284 Q100 299 57 284 Z" fill="url(#glass)"/>
  <!-- headlights -->
  <path d="M50 30 Q62 22 79 30 L79 42 Q62 49 50 42 Z" fill="url(#light)"/>
  <path d="M150 30 Q138 22 121 30 L121 42 Q138 49 150 42 Z" fill="url(#light)"/>
  <!-- taillights -->
  <path d="M51 362 Q63 355 79 362 L79 372 Q63 377 51 372 Z" fill="#e33b3b"/>
  <path d="M149 362 Q137 355 121 362 L121 372 Q137 377 149 372 Z" fill="#e33b3b"/>
  <!-- front and rear plates -->
  <rect x="88" y="18" width="24" height="8" rx="2" fill="#b7c2cb"/>
  <rect x="88" y="374" width="24" height="8" rx="2" fill="#b7c2cb"/>
</svg>
"""


def write(name: str, body: str) -> None:
  path = os.path.join(OUT, name)
  with open(path, "w", encoding="utf-8") as fh:
    fh.write(body)
  print(f"wrote {os.path.relpath(path, HERE)}  ({len(body)} bytes)")


def main() -> None:
  os.makedirs(OUT, exist_ok=True)
  for name, body in ICONS.items():
    write(name, ICON_HEAD + body + ICON_TAIL)
  write("ic_turn_left.svg", TURN_HEAD + TURN_LEFT + "</svg>")
  write("ic_turn_right.svg", TURN_HEAD + TURN_RIGHT + "</svg>")
  write("car_top.svg", CAR)


if __name__ == "__main__":
  main()
