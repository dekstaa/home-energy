#!/usr/bin/env python3
"""Merge Tapo P110 'Energy Usage.xls' exports into data/plugs.enc.json.

  HIVE_DATA_KEY=<key> python tools/import_tapo.py "Kitchen=Energy Usage.xls" "Hanging Lights=Energy Usage (1).xls"
Needs: pip install xlrd
"""
import base64, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import xlrd, plugs

key = base64.b64decode(os.environ["HIVE_DATA_KEY"])
data = plugs.load(key)
for arg in sys.argv[1:]:
    name, path = arg.split("=", 1)
    wb = xlrd.open_workbook(path)
    dev = data["devices"].setdefault(name, {"hourly": {}, "daily": {}, "monthly": {}})
    rows = lambda n: [wb.sheet_by_name(n).row_values(r) for r in range(1, wb.sheet_by_name(n).nrows)] if n in wb.sheet_names() else []
    last = None
    for t, v in rows("Day"):           # hourly, last 7 days
        if isinstance(v, float):
            dev["hourly"][t.replace("/", "-")[:13]] = v
    for d, v in rows("Month"):         # daily
        if isinstance(v, float):
            dev["daily"][d.replace("/", "-")] = v
    for m, v in rows("Year"):          # monthly
        if isinstance(v, float):
            dev["monthly"][m.replace("/", "-")] = v
    # a day still in progress (export time) is partial: keep it, the next export overwrites it
    print(f"{name}: {len(dev['hourly'])} hours, {len(dev['daily'])} days, {sum(1 for v in dev['monthly'].values() if v)} months")
plugs.save(key, data)
