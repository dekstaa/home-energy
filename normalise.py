"""Weather (degree-day) and daylight normalisation.

Gas:   gas_wn  = gas  - s x (HDD - HDD_normal)        s = kWh per degree-day, fitted on your data
Elec:  elec_dn = elec - b x (dark_h - dark_h_mean)     b = kWh per extra hour of darkness
HDD_normal is the long-term average heating degree-days for that date (Open-Meteo history,
smoothed over +/-7 days). Costs move by the adjusted kWh x that day's unit price; standing
charges are not adjusted.
"""
import math
from collections import defaultdict
from datetime import date


def day_length(lat, d):
    """Hours from sunrise to sunset (standard -0.833 deg altitude)."""
    doy = d.timetuple().tm_yday
    decl = math.radians(23.44) * math.sin(2 * math.pi * (doy - 81) / 365)
    phi = math.radians(lat)
    c = (math.sin(math.radians(-0.833)) - math.sin(phi) * math.sin(decl)) / (math.cos(phi) * math.cos(decl))
    c = max(-1.0, min(1.0, c))
    return 2 * math.degrees(math.acos(c)) / 15


def _fit(pts):
    n = len(pts)
    if n < 20:
        return None
    mx = sum(x for x, _ in pts) / n; my = sum(y for _, y in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts); sxy = sum((x - mx) * (y - my) for x, y in pts)
    syy = sum((y - my) ** 2 for _, y in pts)
    if not sxx or not syy:
        return None
    a = sxy / sxx
    return {"slope": a, "intercept": my - a * mx, "r2": (sxy * sxy) / (sxx * syy), "n": n}


def compute(con, cfg, since=None):
    lat = cfg.getfloat("weather", "latitude", fallback=53.43)
    hb = cfg.getfloat("weather", "heating_base_c", fallback=15.5)
    temps = {r["day"]: r["tmean"] for r in con.execute("SELECT day, tmean FROM weather WHERE tmean IS NOT NULL")}
    if not temps:
        return {"available": False}
    # long-term normal HDD by day of year, smoothed
    by_doy = defaultdict(list)
    for d, t in temps.items():
        by_doy[min(365, date.fromisoformat(d).timetuple().tm_yday)].append(max(0.0, hb - t))
    raw = {k: sum(v) / len(v) for k, v in by_doy.items()}
    normal = {}
    for k in range(1, 366):
        win = [raw.get((k - 1 + o) % 365 + 1) for o in range(-7, 8)]
        win = [w for w in win if w is not None]
        normal[k] = sum(win) / len(win) if win else None
    years = sorted({d[:4] for d in temps})

    daily = {}
    for fuel in ("electricity", "gas"):
        for r in con.execute("SELECT local_day d, SUM(kwh) kwh, SUM(pence) pence FROM consumption WHERE fuel=? GROUP BY d", (fuel,)):
            daily.setdefault(r["d"], {})[fuel] = (r["kwh"], r["pence"])
    rows = {}
    for d, v in daily.items():
        if since and d < since:
            continue
        dd = date.fromisoformat(d)
        t = temps.get(d)
        dl = day_length(lat, dd)
        rows[d] = {"hdd": None if t is None else max(0.0, hb - t),
                   "hdd_normal": normal.get(min(365, dd.timetuple().tm_yday)),
                   "daylight_h": dl, "dark_h": 24 - dl,
                   "gas": v.get("gas"), "elec": v.get("electricity")}
    gfit = _fit([(r["hdd"], r["gas"][0]) for r in rows.values() if r["hdd"] is not None and r["gas"]])
    efit = _fit([(r["dark_h"], r["elec"][0]) for r in rows.values() if r["elec"]])
    s = gfit["slope"] if gfit and gfit["slope"] > 0 else 0.0
    b = efit["slope"] if efit and efit["slope"] > 0 else 0.0
    dark_mean = sum(r["dark_h"] for r in rows.values()) / len(rows) if rows else 12.0
    out = {}
    for d, r in rows.items():
        o = {"hdd": r["hdd"], "hdd_normal": r["hdd_normal"], "daylight_h": r["daylight_h"]}
        if r["gas"]:
            kwh, p = r["gas"]
            adj = -s * (r["hdd"] - r["hdd_normal"]) if (r["hdd"] is not None and r["hdd_normal"] is not None) else 0.0
            adj = max(adj, -kwh)   # never below zero
            o["gas_kwh_wn"] = kwh + adj
            o["gas_cost_adj"] = adj * (p / kwh if kwh else 0) / 100
        if r["elec"]:
            kwh, p = r["elec"]
            adj = max(-b * (r["dark_h"] - dark_mean), -kwh)
            o["elec_kwh_dn"] = kwh + adj
            o["elec_cost_adj"] = adj * (p / kwh if kwh else 0) / 100
        out[d] = o
    return {"available": True, "days": out,
            "gas_fit": gfit and {k: round(v, 4) for k, v in gfit.items()},
            "elec_fit": efit and {k: round(v, 4) for k, v in efit.items()},
            "dark_mean": round(dark_mean, 2), "normal_years": [years[0], years[-1]], "heating_base_c": hb}
