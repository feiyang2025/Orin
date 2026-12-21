#!/usr/bin/env python3
from itertools import chain
import os
from openpilot.common.basedir import BASEDIR
from openpilot.system.ui.lib.multilang import SYSTEM_UI_DIR, UI_DIR, TRANSLATIONS_DIR, multilang
from openpilot.selfdrive.ui.translations.potools import extract_strings, generate_pot, merge_po, init_po

LANGUAGES_FILE = os.path.join(str(TRANSLATIONS_DIR), "languages.json")
POT_FILE = os.path.join(str(TRANSLATIONS_DIR), "app.pot")


SELFDRIVE_DIR = os.path.join(BASEDIR, "openpilot/selfdrive")
SUNNYPILOT_SELFDRIVE_DIR = os.path.join(BASEDIR, "openpilot/sunnypilot/selfdrive")
CARROT_WEB_DIR = os.path.join(BASEDIR, "openpilot/sunnypilot/carrot_web")


def update_translations():
  files = []
  # Walk the whole UI tree instead of a hand-maintained list so new layouts,
  # mici widgets and sunnypilot panels are picked up automatically.
  for root, _, filenames in chain(os.walk(str(UI_DIR)),
                                  os.walk(SYSTEM_UI_DIR),
                                  os.walk(os.path.join(SELFDRIVE_DIR, "selfdrived")),
                                  os.walk(os.path.join(SUNNYPILOT_SELFDRIVE_DIR, "selfdrived")),
                                  os.walk(CARROT_WEB_DIR)):
    if os.sep + "tests" + os.sep in root + os.sep or root.endswith(os.sep + "tests"):
      continue
    for filename in filenames:
      if filename.endswith(".py"):
        files.append(os.path.relpath(os.path.join(root, filename), BASEDIR))

  # Extract translatable strings and generate .pot template
  entries = extract_strings(files, BASEDIR)
  generate_pot(entries, POT_FILE)

  # Generate/update translation files for each language
  for name in multilang.languages.values():
    po_file = os.path.join(str(TRANSLATIONS_DIR), f"app_{name}.po")
    if os.path.exists(po_file):
      merge_po(po_file, POT_FILE)
    else:
      init_po(POT_FILE, po_file, name)


if __name__ == "__main__":
  update_translations()
