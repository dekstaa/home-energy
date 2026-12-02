"""Heating signature for a combi gas boiler, from daily smart meter gas, outdoor temperature
and a hand-written event log (heating_log.csv).

Model, per radiator-temperature setting:
  daily gas = hot water + min(slope x max(0, balance - outdoor), ceiling)

* Hot water: median gas on warm days (no heating). Separates a combi's showers/taps from heating.
* Balance: outdoor temperature where heating starts (fitted once for the house).
* Slope: kWh per degree-day while the house can keep up.
* Ceiling: the most heating gas a day can burn at that radiator temperature. When the boiler
  runs non-stop and the room still can't reach target, the radiators (not the boiler) are the
  limit, and raising the radiator temperature raises the ceiling. Radiator output scales with
  (mean water temp - room temp)^1.3, which gives the expected gain from each setting.
* Days with the wood burner lit are left out of the fits (its heat isn't in the gas data).

heating_log.csv columns: date,event,value,note
  event = radiator_temp (value in C) | pressure (e.g. 0.9->1.6) | thermostat (location)
          | wood_burner (lit that day) | observation (free text)
"""
import csv
import os
import re
from collections import defaultdict
from datetime import date

import energy

ASSUMED_EFFICIENCY = 0.88
WARM_DAY_C = 16.0
COLD_DAY_C = 5.0           # days at or below this show the ceiling
MILD_DAY_C = 8.0           # 52C still reaches target at 8-10C outside (owner observation)
FLOW_RETURN_DROP = 10.0    # typical K drop across the system
ROOM_C = 19.0
RADIATOR_EXP = 1.3


def read_log(path=None):
    path = path or os.path.join(energy.BASE_DIR, "heating_log.csv")
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            d = (r.get("date") or "").strip()
            if not d:
                continue
            rows.append({"date": d, "event": (r.get("event") or "").strip().lower(),
                         "value": (r.get("value") or "").strip(), "note": (r.get("note") or "").strip(),
                         "applies_to": [x.strip().lower() for x in (r.get("applies_to") or "").replace(",", ";").split(";") if x.strip()]})
    return sorted(rows, key=lambda r: r["date"])


def setting_on(log, day):
    cur = None
    for r in log:
        if r["date"] > day:
            break
        if r["event"] == "radiator_temp":
            try:
                cur = float(r["value"])
            except ValueError:
                pass
    return cur


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def read_schedule(cfg):
    if not cfg.has_section("hive_schedule"):
        return None
    sch = {}
    for i, d in enumerate(DAYS):
        items = []
        for part in cfg.get("hive_schedule", d, fallback="").split(","):
            if "@" in part:
                hm, t = part.strip().split("@")
                h, m = map(int, hm.split(":"))
                items.append((h * 60 + m, float(t)))
        sch[i] = sorted(items)
    return sch if any(sch.values()) else None


def target_cap(log, day):
    """Latest hive_target event on or before `day`: caps the schedule's targets (e.g. 20 = 'max 20')."""
    cap = None
    for r in log:
        if r["date"] > day:
            break
        if r["event"] == "hive_target":
            try:
                cap = float(r["value"].split()[0])
            except (ValueError, IndexError):
                cap = None
    return cap


def target_at(sch, local_dt):
    wd, mins = local_dt.weekday(), local_dt.hour * 60 + local_dt.minute
    cur = [t for start, t in sch.get(wd, []) if start <= mins]
    if cur:
        return cur[-1]
    for back in range(1, 8):
        prev = sch.get((wd - back) % 7, [])
        if prev:
            return prev[-1][1]
    return None


def pressure_loss(log):
    out, prev = [], None   # prev = (date, pressure after top-up)
    for r in log:
        if r["event"] != "pressure":
            continue
        m = re.match(r"\s*([\d.]*)\s*->\s*([\d.]+)", r["value"])
        if not m:
            continue
        before = float(m.group(1)) if m.group(1) else None
        after = float(m.group(2))
        if prev and before is not None:
            months = (date.fromisoformat(r["date"]) - date.fromisoformat(prev[0])).days / 30.44
            if months > 0:
                out.append({"from": prev[0], "to": r["date"], "drop_bar": round(prev[1] - before, 2),
                            "bar_per_month": round((prev[1] - before) / months, 3)})
        prev = (r["date"], after)
    return out


def radiator_factor(setting, ref=52.0):
    """Expected radiator output relative to the reference setting."""
    mwt = lambda f: f - FLOW_RETURN_DROP / 2 - ROOM_C
    if not setting or mwt(setting) <= 0 or mwt(ref) <= 0:
        return None
    return (mwt(setting) / mwt(ref)) ** RADIATOR_EXP


def _fit_slope(points, tbal, base, cap=None):
    num = den = 0.0
    for t, k in points:
        dd = max(0.0, tbal - t)
        if cap is not None and k - base >= cap * 0.97:
            continue   # day sitting on the ceiling: tells us nothing about the slope
        num += dd * (k - base)
        den += dd * dd
    return num / den if den else None


def _predict(t, base, s, tbal, cap):
    h = s * max(0.0, tbal - t)
    return base + (min(h, cap) if cap else h)


def _r2(points, f):
    ys = [k for _, k in points]
    if len(ys) < 3:
        return None
    mean = sum(ys) / len(ys)
    ss_tot = sum((y - mean) ** 2 for y in ys)
    ss_res = sum((k - f(t)) ** 2 for t, k in points)
    return 1 - ss_res / ss_tot if ss_tot else None


def _pct(vals, q):
    v = sorted(vals)
    return v[min(len(v) - 1, max(0, int(round(q * (len(v) - 1)))))] if v else None


def analyse(con, cfg):
    log = read_log()
    wood = {r["date"] for r in log if r["event"] == "wood_burner"}
    temps = {r["day"]: r["tmean"] for r in con.execute("SELECT day, tmean FROM weather WHERE tmean IS NOT NULL")}
    indoor = {}
    try:
        for r in con.execute("SELECT local_day, AVG(temp) t, COUNT(*) n FROM indoor GROUP BY local_day"):
            if r["n"] >= 40:
                indoor[r["local_day"]] = r["t"]
    except Exception:
        pass
    sch = read_schedule(cfg)
    at_target = {}
    if sch:
        from datetime import datetime, timezone
        tally = defaultdict(lambda: [0, 0, 0.0])
        caps = {}
        try:
            for r in con.execute("SELECT ts, local_day, temp FROM indoor"):
                loc = datetime.fromtimestamp(r["ts"], timezone.utc).astimezone(energy.LONDON)
                tgt = target_at(sch, loc)
                if tgt is None:
                    continue
                cap = caps.get(r["local_day"])
                if cap is None:
                    cap = caps[r["local_day"]] = target_cap(log, r["local_day"]) or 1e9
                tgt = min(tgt, cap)
                t = tally[r["local_day"]]
                t[0] += 1
                t[1] += 1 if r["temp"] >= tgt - 0.5 else 0
                t[2] += max(0.0, tgt - r["temp"])
        except Exception:
            pass
        at_target = {d: (v[1] / v[0], v[2] / v[0]) for d, v in tally.items() if v[0] >= 40}
    days = []
    for r in con.execute("SELECT local_day, SUM(kwh) kwh, COUNT(*) n FROM consumption WHERE fuel='gas' "
                         "GROUP BY local_day ORDER BY local_day"):
        if r["n"] >= 46 and r["local_day"] in temps:   # complete days (46/50 on clock-change days)
            days.append({"day": r["local_day"], "kwh": r["kwh"], "t": temps[r["local_day"]],
                         "setting": setting_on(log, r["local_day"]), "wood": r["local_day"] in wood,
                         "tin": indoor.get(r["local_day"]),
                         "at_target": (at_target.get(r["local_day"]) or (None, None))[0],
                         "short_c": (at_target.get(r["local_day"]) or (None, None))[1]})
    out = {"available": False, "log": log, "pressure": pressure_loss(log), "efficiency": ASSUMED_EFFICIENCY,
           "radiators": dict(cfg.items("radiators")) if cfg.has_section("radiators") else {},
           "house": dict(cfg.items("house")) if cfg.has_section("house") else {}}
    moved = max((r["date"] for r in log if r["event"] == "moved_in"), default=None)
    if moved:
        days = [d for d in days if d["day"] >= moved]
    fit_days = [d for d in days if not d["wood"]]
    if len(fit_days) < 30:
        return out

    warm = [d["kwh"] for d in fit_days if d["t"] >= WARM_DAY_C]
    base = _pct(warm, 0.5) if len(warm) >= 7 else min(d["kwh"] for d in fit_days)

    # Balance temperature for the house: fitted on milder heating days (below any ceiling)
    mild = [(d["t"], d["kwh"]) for d in fit_days if d["t"] > 6]
    best = None
    for i in range(17):
        tb = 10.0 + i * 0.5
        s = _fit_slope(mild, tb, base)
        if s and s > 0:
            r2 = _r2(mild, lambda t: _predict(t, base, s, tb, None))
            if r2 is not None and (best is None or r2 > best[1]):
                best = (tb, r2)
    tbal = best[0] if best else 15.5

    # One heat-loss slope for the house, from mild heating days where 52C still reaches target
    mild_fit = [(d["t"], d["kwh"]) for d in fit_days if MILD_DAY_C <= d["t"] < tbal - 1]
    s_house = _fit_slope(mild_fit, tbal, base) if len(mild_fit) >= 10 else None
    demand = lambda t: (s_house or 0) * max(0.0, tbal - t)

    groups = defaultdict(list)
    for d in fit_days:
        groups[d["setting"]].append(d)
    settings = []
    for st, ds in sorted(groups.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)):
        cold = [d for d in ds if d["t"] <= COLD_DAY_C]
        spans, start, prev = [], None, None
        for d in ds:
            if start is None or (date.fromisoformat(d["day"]) - date.fromisoformat(prev)).days > 3:
                if start:
                    spans.append([start, prev])
                start = d["day"]
            prev = d["day"]
        if start:
            spans.append([start, prev])
        row = {"setting": st, "days": len(ds), "cold_days": len(cold), "spans": spans,
               "expected_factor": None if st is None else round(radiator_factor(st), 2),
               "ceiling_kwh": None, "ceiling_kw": None, "delivered_pct": None, "limited": None,
               "at_0c": None, "cold_mean_t": None,
               "cold_indoor": None, "cold_indoor_min": None}
        att = [d["at_target"] for d in cold if d["at_target"] is not None]
        sh = [d["short_c"] for d in cold if d["short_c"] is not None]
        row["cold_at_target_pct"] = round(100 * sum(att) / len(att)) if att else None
        row["cold_short_c"] = round(sum(sh) / len(sh), 2) if sh else None
        cin = [d["tin"] for d in cold if d["tin"] is not None]
        if cin:
            row["cold_indoor"] = round(sum(cin) / len(cin), 1)
            row["cold_indoor_min"] = round(min(cin), 1)
        if len(cold) >= 5 and s_house:
            heat = [d["kwh"] - base for d in cold]
            ratio = sorted(h / demand(d["t"]) for h, d in zip(heat, cold) if demand(d["t"]) > 0)
            cap = _pct(heat, 0.9)
            delivered = ratio[len(ratio) // 2] if ratio else None
            limited = delivered is not None and delivered < 0.9
            row.update({"ceiling_kwh": round(cap, 1), "ceiling_kw": round(cap * ASSUMED_EFFICIENCY / 24, 2),
                        "delivered_pct": None if delivered is None else round(delivered * 100),
                        "limited": limited, "cold_mean_t": round(sum(d["t"] for d in cold) / len(cold), 1),
                        "at_0c": round(base + (min(demand(0), cap) if limited else demand(0)), 1)})
        settings.append(row)
    ref = next((x for x in settings if x["setting"] == 52 and x["ceiling_kwh"] and x["limited"]), None)
    for x in settings:
        x["measured_factor"] = round(x["ceiling_kwh"] / ref["ceiling_kwh"], 2) if ref and x["ceiling_kwh"] and x["limited"] else None
    s_main = None if not s_house else round(s_house, 3)
    # With real indoor temperature: heating gas = a x (indoor - outdoor) + b on heating days.
    # Works on radiator-limited days too, because the indoor temperature shows the shortfall.
    # Fitted separately for each period between building changes (insulation etc.).
    def fit(sub):
        pts = [(d["tin"] - d["t"], d["kwh"] - base) for d in sub
               if d["tin"] is not None and d["t"] < tbal - 1 and d["kwh"] - base > 0]
        if len(pts) < 15:
            return None
        n = len(pts); mx = sum(x for x, _ in pts) / n; my = sum(y for _, y in pts) / n
        sxx = sum((x - mx) ** 2 for x, _ in pts); sxy = sum((x - mx) * (y - my) for x, y in pts)
        if sxx <= 0:
            return None
        a_ = sxy / sxx; b_ = my - a_ * mx
        ss_tot = sum((y - my) ** 2 for _, y in pts); ss_res = sum((y - (a_ * x + b_)) ** 2 for x, y in pts)
        return {"n": n, "kwh_per_k_day": round(a_, 3), "intercept_kwh": round(b_, 2),
                "heat_loss_w_per_k": round(a_ * ASSUMED_EFFICIENCY * 1000 / 24),
                "free_heat_kw": round(-b_ * ASSUMED_EFFICIENCY / 24, 2) if b_ < 0 else 0.0,
                "free_heat_k": round(-b_ / a_, 1) if (b_ < 0 and a_ > 0) else 0.0,
                "r2": round(1 - ss_res / ss_tot, 3) if ss_tot else None,
                "points": [{"x": round(x, 2), "y": round(y, 1)} for x, y in pts]}

    breaks = [r for r in log if r["event"] in ("insulation", "fabric", "draughtproofing", "glazing")]
    edges = [None] + [r["date"] for r in breaks] + [None]
    periods = []
    for i in range(len(edges) - 1):
        lo, hi = edges[i], edges[i + 1]
        sub = [d for d in fit_days if (lo is None or d["day"] >= lo) and (hi is None or d["day"] < hi)]
        f = fit(sub)
        label = ("before " + breaks[0]["value"] if i == 0 else "after " + breaks[i - 1]["value"]) if breaks else "all"
        periods.append({"from": lo or (sub[0]["day"] if sub else None), "to": hi, "label": label,
                        "change": None if i == 0 else breaks[i - 1]["value"], "fit": f})
    current = next((p["fit"] for p in reversed(periods) if p["fit"]), None)
    out["indoor"] = {"days": len(indoor), "first": min(indoor) if indoor else None, "last": max(indoor) if indoor else None,
                     "fit": current, "periods": periods}

    out.update({
        "available": True,
        "hot_water_kwh_day": round(base, 2), "warm_days": len(warm),
        "balance_c": tbal, "kwh_per_dd": s_main,
        "heat_loss_w_per_k": None if not s_main else round(s_main * ASSUMED_EFFICIENCY * 1000 / 24),
        "demand_kw_0c": None if not s_main else round(demand(0) * ASSUMED_EFFICIENCY / 24, 2),
        "settings": settings, "wood_days": len([d for d in days if d["wood"]]),
        "schedule": {DAYS[k]: v for k, v in (sch or {}).items()},
        "model": {"room_c": ROOM_C, "flow_return_drop": FLOW_RETURN_DROP, "exp": RADIATOR_EXP, "cold_day_c": COLD_DAY_C},
        "daily": [{"day": d["day"], "kwh": round(d["kwh"], 2), "t": round(d["t"], 1), "setting": d["setting"], "wood": d["wood"],
                   "tin": None if d["tin"] is None else round(d["tin"], 1),
                   "at_target": None if d["at_target"] is None else round(d["at_target"], 2)}
                  for d in days],
    })
    return out
