"""Yorkshire Water smart meter data (daily litres and cost), encrypted at data/water.enc.json.

Import the monthly CSVs exported from the Yorkshire Water online account ("Your usage") with
tools/import_water.py. Uses the same key as the Hive data (HIVE_DATA_KEY secret).
Portal costs are volumetric only: water, and water + sewerage. Standing charges are not included.
"""
import base64, json, os, re
from datetime import date, timedelta
from statistics import median

import energy

PATH = os.path.join(energy.BASE_DIR, "data", "water.enc.json")
AAD = b"water-daily"
MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                       "August", "September", "October", "November", "December"], 1)}


def _key():
    k = os.environ.get("HIVE_DATA_KEY", "").strip()
    return base64.b64decode(k) if k else None


def load(key=None):
    key = key or _key()
    if not key or not os.path.exists(PATH):
        return []
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    blob = json.load(open(PATH))
    return json.loads(AESGCM(key).decrypt(base64.b64decode(blob["iv"]), base64.b64decode(blob["ct"]), AAD))


def save(key, rows):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(rows, separators=(",", ":")).encode(), AAD)
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH, "w") as fh:
        json.dump({"v": 1, "iv": base64.b64encode(iv).decode(), "ct": base64.b64encode(ct).decode()}, fh)


def parse_month_csv(text):
    """Rows of [YYYY-MM-DD, litres, water_gbp, total_gbp] from one monthly export."""
    lines = [l.strip() for l in text.splitlines()]
    m = re.match(r"Time Period:,\s*([A-Za-z]+)\s+(\d{4})", lines[0]) if lines else None
    if not m or m.group(1) not in MONTHS:
        return []   # yearly summary or unknown file
    y, mo = int(m.group(2)), MONTHS[m.group(1)]
    out = []
    for l in lines:
        r = re.match(r"(\d{1,2})\s+\w+,(\d+),£([\d.]+),£([\d.]+)", l)
        if r:
            out.append([date(y, mo, int(r.group(1))).isoformat(), int(r.group(2)), float(r.group(3)), float(r.group(4))])
    return out


def summary():
    rows = load()
    if not rows:
        return {"available": False}
    rows.sort()
    daily = [{"day": d, "l": l, "water": w, "total": t} for d, l, w, t in rows]
    months = {}
    for r in daily:
        m = months.setdefault(r["day"][:7], {"month": r["day"][:7], "l": 0, "water": 0.0, "total": 0.0, "days": 0, "zero_days": 0})
        m["l"] += r["l"]; m["water"] += r["water"]; m["total"] += r["total"]; m["days"] += 1
        m["zero_days"] += 1 if r["l"] == 0 else 0
    for m in months.values():
        m["water"] = round(m["water"], 2); m["total"] = round(m["total"], 2)
        m["water_per_m3"] = round(m["water"] / (m["l"] / 1000), 3) if m["l"] else None
        m["total_per_m3"] = round(m["total"] / (m["l"] / 1000), 3) if m["l"] else None
    # Continuous-use check: stretches where even the lowest day of the week stays high and the
    # days are unusually even. People use water unevenly; a running cistern or drip does not.
    used = [r["l"] for r in daily if r["l"] > 0]
    base = median(sorted(used)[: max(1, len(used) // 3)]) if used else 0   # typical quiet day
    flags, i = [], 0
    while i + 7 <= len(daily):
        win = [r["l"] for r in daily[i:i + 7]]
        if min(win) > max(250, 2.5 * base):
            j = i + 7
            while j < len(daily) and daily[j]["l"] > max(250, 2.5 * base) * 0.9:
                j += 1
            seg = daily[i:j]
            vals = [r["l"] for r in seg]
            extra = sum(v - base for v in vals)
            flags.append({"from": seg[0]["day"], "to": seg[-1]["day"], "days": len(seg), "min_l": min(vals),
                          "median_l": median(vals), "extra_l": round(extra),
                          "extra_gbp": round(extra / 1000 * (sum(r["total"] for r in seg) / max(1, sum(vals) / 1000)), 2)})
            i = j
        else:
            i += 1
    # Re-cost each stretch against a normal day: median of days outside any stretch (zero days excluded)
    inside = set()
    for f in flags:
        d0, d1 = date.fromisoformat(f["from"]), date.fromisoformat(f["to"])
        while d0 <= d1:
            inside.add(d0.isoformat()); d0 += timedelta(days=1)
    normal_vals = [r["l"] for r in daily if r["day"] not in inside and r["l"] > 0]
    normal = median(normal_vals) if normal_vals else base
    per_m3 = sum(r["total"] for r in daily) / max(0.001, sum(r["l"] for r in daily) / 1000)
    for f in flags:
        seg = [r["l"] for r in daily if f["from"] <= r["day"] <= f["to"]]
        f["extra_l"] = round(sum(max(0, v - normal) for v in seg))
        f["extra_gbp"] = round(f["extra_l"] / 1000 * per_m3, 2)
    events = []
    try:
        import heating
        events = [e for e in heating.read_log() if e["event"] in ("irrigation", "occupancy", "water", "leak")]
    except Exception:
        pass
    irrigation = [e for e in events if e["event"] == "irrigation"]
    for f in flags:
        f["irrigation"] = any(e["date"] <= f["to"] for e in irrigation)
    return {"available": True, "events": events, "normal_l": round(normal), "per_m3": round(per_m3, 3), "daily": daily, "monthly": sorted(months.values(), key=lambda m: m["month"]),
            "baseline_l": round(base), "flags": flags, "first": daily[0]["day"], "last": daily[-1]["day"]}
