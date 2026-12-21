#!/usr/bin/env python3
"""Ensure the ssid="6666" network block has no disabled=1.
Usage: conf_guard.py <config_file> [--fix]
Exit 0: no disabled (or fixed). Prints 'NEED_FIX' if disabled found and --fix not given.
"""
import sys, re, shutil, os

path = sys.argv[1]
fix = "--fix" in sys.argv

with open(path, "r") as f:
    lines = f.readlines()

# Locate the network block containing ssid="6666"
start = end = None
depth = 0
in_block = False
block_has_6666 = False
for i, line in enumerate(lines):
    if re.search(r'^\s*network\s*=?\s*\{', line):
        in_block = True
        block_start = i
        block_has_6666 = False
    if in_block and re.search(r'^\s*ssid\s*=\s*"6666"', line):
        block_has_6666 = True
    if in_block and re.match(r'^\s*\}', line):
        if block_has_6666:
            start, end = block_start, i
            break
        in_block = False

if start is None:
    print("NO_6666_BLOCK")
    sys.exit(0)

disabled_lines = [i for i in range(start, end + 1)
                  if re.match(r'^\s*disabled\s*=', lines[i])]

if not disabled_lines:
    print("OK")
    sys.exit(0)

print("NEED_FIX", len(disabled_lines))
if not fix:
    sys.exit(0)

# Remove disabled lines within the 6666 block only
new_lines = [ln for i, ln in enumerate(lines)
             if not (start <= i <= end and re.match(r'^\s*disabled\s*=', ln))]
tmp = path + ".guardtmp"
with open(tmp, "w") as f:
    f.writelines(new_lines)
os.chmod(tmp, 0o644)
shutil.move(tmp, path)
print("FIXED")
