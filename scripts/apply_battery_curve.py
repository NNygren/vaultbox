#!/usr/bin/env python3
"""Give pisugar-server a voltage -> % table measured on a PiSugar 3 (stock cell) running a Pi Zero 2 W.

The built-in table is for another model and read about 75% with under half the run time left.
Here the percentage means "share of idle run time remaining" (one full discharge, checked against a
second partial one). Stop pisugar-server before running this; the old config is kept as *.orig.
"""
import json
import os
import shutil
import sys

# (volts, percent), highest first: pisugar-server requires that order
CURVE = [(4.18, 100), (4.12, 95), (4.04, 87), (3.95, 74), (3.89, 65), (3.83, 55), (3.78, 43),
         (3.75, 25), (3.72, 19), (3.68, 13), (3.62, 10), (3.55, 6), (3.45, 2), (3.31, 0)]

path = sys.argv[1] if len(sys.argv) > 1 else "/etc/pisugar-server/config.json"
with open(path) as f:
    cfg = json.load(f)
if not os.path.exists(path + ".orig"):
    shutil.copy2(path, path + ".orig")
cfg["battery_curve"] = [list(p) for p in CURVE]
cfg["auto_shutdown_level"] = 1  # backstop only; VaultBox shuts down first
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
print("battery table applied")
