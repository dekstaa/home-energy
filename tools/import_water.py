#!/usr/bin/env python3
"""Merge Yorkshire Water monthly usage CSVs into data/water.enc.json (encrypted).

  HIVE_DATA_KEY=<key> python tools/import_water.py July_2026.csv August_2026.csv ...
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import base64, water

key = base64.b64decode(os.environ["HIVE_DATA_KEY"])
have = {r[0]: r for r in water.load(key)}
for p in sys.argv[1:]:
    for r in water.parse_month_csv(open(p, encoding="utf-8-sig").read()):
        have[r[0]] = r
rows = sorted(have.values())
water.save(key, rows)
print(f"{len(rows)} days, {rows[0][0]} .. {rows[-1][0]}")
