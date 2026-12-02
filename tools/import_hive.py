#!/usr/bin/env python3
"""Merge a Hive history CSV (from the browser exporter) into data/hive_indoor.enc.json.

  HIVE_DATA_KEY=<base64 key> python tools/import_hive.py hive_heating_history_YYYY-MM-DD.csv

Keeps everything already in the encrypted file and adds new readings. The key lives only in
GitHub Secrets (HIVE_DATA_KEY); the repo only ever holds the encrypted file.
"""
import base64, csv, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import hive_data

def main(paths):
    key = hive_data.key_from_env()
    have = {r[0]: r[1] for r in hive_data.load(key)}
    for p in paths:
        with open(p, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("date") and r.get("temperature"):
                    have[int(int(r["date"]) // 1000)] = round(float(r["temperature"]), 2)
    rows = sorted(have.items())
    hive_data.save(key, rows)
    print(f"{len(rows)} readings, {rows[0][0]} .. {rows[-1][0]}")

if __name__ == "__main__":
    main(sys.argv[1:])
