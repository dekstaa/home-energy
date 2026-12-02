"""Config, storage and aggregation for the home energy dashboard.

Adapted from the NEC dashboard. Differences for a domestic account:
  * cost is worked out from your tariff's own rates (inc. VAT and standing charges),
    so there is no separate billing feed; each calendar month becomes one "billing" row
  * everything is grouped by UK local time, not UTC
  * the database is rebuilt from scratch on every run (GitHub Actions keeps no state)
"""
import configparser
import os
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FUELS = ("electricity", "gas")
LONDON = ZoneInfo("Europe/London")

SCHEMA = """
CREATE TABLE IF NOT EXISTS billing (
    fuel TEXT NOT NULL, agreement_id TEXT,
    period_start TEXT NOT NULL, period_end TEXT NOT NULL,   -- YYYY-MM-DD, end exclusive
    kwh REAL NOT NULL, cost_pence REAL NOT NULL, source TEXT NOT NULL,
    PRIMARY KEY (fuel, period_start, period_end)
);
CREATE TABLE IF NOT EXISTS consumption (
    fuel TEXT NOT NULL,
    interval_start TEXT NOT NULL,   -- ISO8601 UTC
    local_day TEXT NOT NULL,        -- YYYY-MM-DD Europe/London
    local_slot TEXT NOT NULL,       -- HH:MM Europe/London
    weekend INTEGER NOT NULL,
    kwh REAL NOT NULL,
    pence REAL NOT NULL,            -- energy cost of this half hour, inc. VAT
    PRIMARY KEY (fuel, interval_start)
);
CREATE TABLE IF NOT EXISTS standing (
    fuel TEXT NOT NULL, day TEXT NOT NULL, pence REAL NOT NULL,
    PRIMARY KEY (fuel, day)
);
CREATE TABLE IF NOT EXISTS weather (
    day TEXT PRIMARY KEY, tmean REAL, tmin REAL, tmax REAL
);
CREATE TABLE IF NOT EXISTS fetch_log (
    ts TEXT NOT NULL, job TEXT NOT NULL, ok INTEGER NOT NULL, detail TEXT
);
"""

# ---------------------------------------------------------------- config

ENV_OVERRIDES = {
    ("octopus", "api_key"): "OCTOPUS_API_KEY",
    ("octopus", "account_number"): "OCTOPUS_ACCOUNT",
    ("octopus", "api_base"): "OCTOPUS_API_BASE",
    ("weather", "latitude"): "HOME_LAT",
    ("weather", "longitude"): "HOME_LON",
}


def load_config(path=None):
    path = path or os.environ.get("HOME_ENERGY_CONFIG") or os.path.join(BASE_DIR, "config.ini")
    cfg = configparser.ConfigParser()
    cfg.read(path, encoding="utf-8")
    for (section, key), env in ENV_OVERRIDES.items():
        val = os.environ.get(env, "").strip()
        if val:
            if not cfg.has_section(section):
                cfg.add_section(section)
            cfg.set(section, key, val)
    return cfg


def cfg_list(cfg, section, key):
    raw = cfg.get(section, key, fallback="")
    return [x.strip() for x in raw.split(",") if x.strip()]


# ---------------------------------------------------------------- storage

def connect(path=":memory:"):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def to_local(ts_utc):
    return datetime.fromisoformat(ts_utc.replace("Z", "+00:00")).astimezone(LONDON)


def insert_consumption(con, fuel, rows):
    """rows: dicts with start (UTC iso), kwh, pence."""
    out = []
    for r in rows:
        loc = to_local(r["start"])
        out.append((fuel, r["start"], loc.date().isoformat(), loc.strftime("%H:%M"),
                    1 if loc.weekday() >= 5 else 0, r["kwh"], r["pence"]))
    with con:
        con.executemany("INSERT OR REPLACE INTO consumption VALUES (?,?,?,?,?,?,?)", out)
    return len(out)


def insert_standing(con, fuel, rows):
    with con:
        con.executemany("INSERT OR REPLACE INTO standing VALUES (?,?,?)", [(fuel, d, p) for d, p in rows])


def upsert_weather(con, rows):
    with con:
        con.executemany("INSERT OR REPLACE INTO weather VALUES (?,?,?,?)",
                        [(r["day"], r["tmean"], r["tmin"], r["tmax"]) for r in rows])
    return len(rows)


def last_weather_day(con):
    return con.execute("SELECT MAX(day) FROM weather WHERE tmean IS NOT NULL").fetchone()[0]


def log_fetch(con, job, ok, detail=""):
    with con:
        con.execute("INSERT INTO fetch_log VALUES (?,?,?,?)",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), job, 1 if ok else 0, str(detail)[:2000]))


def build_monthly_billing(con):
    """Turn half-hourly cost + daily standing charges into one row per calendar month.
    Months are cut at the last day with data, so the current month is a partial row."""
    for fuel in FUELS:
        days = {r["local_day"]: (r["kwh"], r["pence"]) for r in con.execute(
            "SELECT local_day, SUM(kwh) kwh, SUM(pence) pence FROM consumption WHERE fuel=? GROUP BY local_day", (fuel,))}
        standing = {r["day"]: r["pence"] for r in con.execute("SELECT day, pence FROM standing WHERE fuel=?", (fuel,))}
        months = defaultdict(lambda: {"first": None, "last": None, "kwh": 0.0, "pence": 0.0})
        for d, (kwh, pence) in days.items():
            m = months[d[:7]]
            m["first"] = min(m["first"] or d, d)
            m["last"] = max(m["last"] or d, d)
            m["kwh"] += kwh
            m["pence"] += pence + standing.get(d, 0.0)
        rows = []
        for mk, m in sorted(months.items()):
            end = (date.fromisoformat(m["last"]) + timedelta(days=1)).isoformat()
            rows.append((fuel, None, m["first"], end, round(m["kwh"], 3), round(m["pence"], 2), "rates"))
        with con:
            con.execute("DELETE FROM billing WHERE fuel=?", (fuel,))
            con.executemany("INSERT INTO billing VALUES (?,?,?,?,?,?,?)", rows)


# ---------------------------------------------------------------- aggregation

def _d(s):
    return date.fromisoformat(s[:10])


def _month_key(d):
    return f"{d.year:04d}-{d.month:02d}"


def prorate_to_months(rows):
    out = defaultdict(lambda: {"kwh": 0.0, "pence": 0.0})
    for r in rows:
        start, end = _d(r["period_start"]), _d(r["period_end"])
        days = (end - start).days
        if days <= 0:
            continue
        cur = start
        while cur < end:
            nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
            seg_end = min(nxt, end)
            frac = (seg_end - cur).days / days
            m = out[_month_key(cur)]
            m["kwh"] += r["kwh"] * frac
            m["pence"] += r["cost_pence"] * frac
            cur = seg_end
    return out


SERIES_FIELDS = [
    # key, label, unit, how to combine days (sum / mean / last)
    ("elec_kwh", "Electricity", "kWh", "sum"), ("elec_cost", "Electricity cost", "£", "sum"),
    ("gas_kwh", "Gas", "kWh", "sum"), ("gas_cost", "Gas cost", "£", "sum"),
    ("heating_kwh", "Heating gas (hot water removed)", "kWh", "sum"),
    ("outdoor_t", "Outdoor temp", "°C", "mean"), ("indoor_t", "Indoor temp (Hive)", "°C", "mean"),
    ("at_target", "Time at Hive target", "%", "mean"), ("radiator_c", "Boiler radiator setting", "°C", "last"),
    ("water_l", "Water", "L", "sum"), ("water_cost", "Water cost (inc. sewerage)", "£", "sum"),
    ("elec_peak_kwh", "Electricity 16:00-19:00", "kWh", "sum"), ("elec_night_kwh", "Electricity 00:00-07:00", "kWh", "sum"),
    ("gas_kwh_wn", "Gas, weather-normalised", "kWh", "sum"), ("gas_cost_wn", "Gas cost, weather-normalised", "£", "sum"),
    ("heating_kwh_wn", "Heating gas, weather-normalised", "kWh", "sum"),
    ("elec_kwh_dn", "Electricity, daylight-normalised", "kWh", "sum"), ("elec_cost_dn", "Electricity cost, daylight-normalised", "£", "sum"),
    ("hdd", "Heating degree-days", "°C·day", "sum"), ("hdd_normal", "Normal heating degree-days", "°C·day", "sum"),
    ("daylight_h", "Daylight", "h", "mean"),
]


def build_series(con, daily, heat, costs, norm=None):
    """One row per day with everything, for the custom views."""
    rows = defaultdict(dict)
    for key, f in (("elec", "electricity"), ("gas", "gas")):
        st = {r["day"]: r["pence"] for r in con.execute("SELECT day, pence FROM standing WHERE fuel=?", (f,))}
        for r in con.execute("SELECT local_day, SUM(kwh) kwh, SUM(pence) pence FROM consumption WHERE fuel=? GROUP BY local_day", (f,)):
            rows[r["local_day"]][key + "_kwh"] = r["kwh"]
            rows[r["local_day"]][key + "_cost"] = (r["pence"] + st.get(r["local_day"], 0)) / 100
    for r in con.execute("SELECT local_day, local_slot, kwh FROM consumption WHERE fuel='electricity'"):
        h = int(r["local_slot"][:2])
        if 16 <= h < 19:
            rows[r["local_day"]]["elec_peak_kwh"] = rows[r["local_day"]].get("elec_peak_kwh", 0) + r["kwh"]
        elif h < 7:
            rows[r["local_day"]]["elec_night_kwh"] = rows[r["local_day"]].get("elec_night_kwh", 0) + r["kwh"]
    for r in con.execute("SELECT day, tmean FROM weather WHERE tmean IS NOT NULL"):
        if r["day"] in rows:
            rows[r["day"]]["outdoor_t"] = r["tmean"]
    hw = (heat or {}).get("hot_water_kwh_day")
    for d in (heat or {}).get("daily", []):
        row = rows[d["day"]]
        if d.get("tin") is not None:
            row["indoor_t"] = d["tin"]
        if d.get("setting") is not None:
            row["radiator_c"] = d["setting"]
        if d.get("at_target") is not None:
            row["at_target"] = round(d["at_target"] * 100, 1)
        if hw is not None:
            row["heating_kwh"] = max(0.0, d["kwh"] - hw)
    for d, o in ((norm or {}).get("days") or {}).items():
        row = rows[d]
        for k in ("hdd", "hdd_normal", "daylight_h", "gas_kwh_wn", "elec_kwh_dn"):
            if o.get(k) is not None:
                row[k] = o[k]
        if "gas_cost_adj" in o and "gas_cost" in row:
            row["gas_cost_wn"] = row["gas_cost"] + o["gas_cost_adj"]
        if "elec_cost_adj" in o and "elec_cost" in row:
            row["elec_cost_dn"] = row["elec_cost"] + o["elec_cost_adj"]
        if "gas_kwh_wn" in o and "heating_kwh" in row and o.get("hdd") is not None:
            row["heating_kwh_wn"] = max(0.0, row["heating_kwh"] + (o["gas_kwh_wn"] - row.get("gas_kwh", o["gas_kwh_wn"])))
    extra_fields = []
    try:
        import plugs
        ps = plugs.summary()
    except Exception:
        ps = {"available": False}
    if ps.get("available"):
        for dv in ps["devices"]:
            extra_fields.append((dv["key"], dv["name"] + " (plug)", "kWh", "sum"))
            for d, v in dv["daily"].items():
                if d in rows:
                    rows[d][dv["key"]] = v
        for d, row in rows.items():
            metered = [row[dv["key"]] for dv in ps["devices"] if dv["key"] in row]
            if metered and "elec_kwh" in row:
                row["elec_other_kwh"] = max(0.0, row["elec_kwh"] - sum(metered))
        extra_fields.append(("elec_other_kwh", "Electricity not on a smart plug", "kWh", "sum"))
    w = _water()
    for r in w.get("daily", []) if w.get("available") else []:
        rows[r["day"]]["water_l"] = r["l"]
        rows[r["day"]]["water_cost"] = r["total"]
    # Half-hourly profile per day (48 slots, local time) for time-of-day views
    hh = {}
    for fuel, key in (("electricity", "elec"), ("gas", "gas")):
        per = defaultdict(lambda: [0.0] * 48)
        for r in con.execute("SELECT local_day, local_slot, kwh FROM consumption WHERE fuel=?", (fuel,)):
            h, m = int(r["local_slot"][:2]), int(r["local_slot"][3:5])
            per[r["local_day"]][h * 2 + m // 30] += r["kwh"]
        hh[key] = [[d] + [round(x, 3) for x in per[d]] for d in sorted(per)]
    days = sorted(d for d in rows if any(k in rows[d] for k in ("elec_kwh", "gas_kwh", "water_l")))
    fields = SERIES_FIELDS + extra_fields
    keys = [f[0] for f in fields]
    return {"plugs": {"devices": [{k: v for k, v in dv.items() if k != "daily"} for dv in ps.get("devices", [])]} if ps.get("available") else None,
            "fields": [{"key": k, "label": l, "unit": u, "agg": a} for k, l, u, a in fields],
            "rows": [[d] + [None if rows[d].get(k) is None else round(rows[d][k], 3) for k in keys] for d in days],
            "hh": hh}


def _events():
    try:
        import heating
        return heating.read_log()
    except Exception:
        return []


def _water():
    try:
        import water
        return water.summary()
    except Exception as e:   # wrong key or bad file: dashboard still builds
        return {"available": False, "error": type(e).__name__}


def build_summary(con, cfg, meta):
    reduction = cfg.getfloat("targets", "reduction_pct", fallback=10.0) / 100.0
    baseline_year = cfg.getint("targets", "baseline_year", fallback=2025)

    billing = {f: [dict(r) for r in con.execute(
        "SELECT * FROM billing WHERE fuel=? ORDER BY period_start", (f,))] for f in FUELS}
    monthly = {f: prorate_to_months(billing[f]) for f in FUELS}

    # Last day with a full day of readings per fuel. Months after it's month-end are "pending".
    last_day = {}
    for f in FUELS:
        r = con.execute("SELECT MAX(local_day) FROM consumption WHERE fuel=?", (f,)).fetchone()[0]
        last_day[f] = r
    billed_to = {f: (billing[f][-1]["period_end"] if billing[f] else None) for f in FUELS}

    def month_complete(f, mk):
        ld = last_day.get(f)
        if not ld:
            return False
        y, m = map(int, mk.split("-"))
        month_end = date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
        return _d(ld) >= month_end

    months = sorted(set(monthly["electricity"]) | set(monthly["gas"]))

    def target(fuel, month):
        override = cfg.get("targets", f"{fuel}_{month}", fallback=None)
        if override:
            return float(override)
        y, m = month.split("-")
        if int(y) <= baseline_year:
            return None
        base = monthly[fuel].get(f"{baseline_year}-{m}")
        return round(base["kwh"] * (1 - reduction), 1) if base else None

    import normalise
    try:
        moved = next((r["date"] for r in __import__("heating").read_log() if r["event"] == "moved_in"), None)
    except Exception:
        moved = None
    norm = normalise.compute(con, cfg, since=moved)
    nmon = defaultdict(lambda: defaultdict(float))
    for d, o in (norm.get("days") or {}).items():
        m = nmon[d[:7]]
        for k in ("gas_kwh_wn", "gas_cost_adj", "elec_kwh_dn", "elec_cost_adj"):
            if k in o:
                m[k] += o[k]
                m[k + "_n"] += 1

    month_rows = []
    for mk in months:
        row = {"month": mk}
        for f in FUELS:
            b = monthly[f].get(mk, {"kwh": 0.0, "pence": 0.0})
            row[f"{f}_kwh"] = round(b["kwh"], 1)
            row[f"{f}_cost"] = round(b["pence"] / 100, 2)
            row[f"{f}_estimated"] = False
            row[f"{f}_pending"] = not month_complete(f, mk)
            row[f"{f}_target"] = target(f, mk)
        nm = nmon.get(mk, {})
        if nm.get("gas_kwh_wn_n"):
            row["gas_kwh_w"] = round(nm["gas_kwh_wn"], 1)
            row["gas_cost_w"] = round(row["gas_cost"] + nm["gas_cost_adj"], 2)
        if nm.get("elec_kwh_dn_n"):
            row["electricity_kwh_d"] = round(nm["elec_kwh_dn"], 1)
            row["electricity_cost_d"] = round(row["electricity_cost"] + nm["elec_cost_adj"], 2)
        month_rows.append(row)

    daily = {}
    for f in FUELS:
        st = {r["day"]: r["pence"] for r in con.execute("SELECT day, pence FROM standing WHERE fuel=?", (f,))}
        daily[f] = [{"day": r["local_day"], "kwh": round(r["kwh"], 2), "cost": round((r["pence"] + st.get(r["local_day"], 0)) / 100, 2)}
                    for r in con.execute("SELECT local_day, SUM(kwh) kwh, SUM(pence) pence FROM consumption "
                                         "WHERE fuel=? GROUP BY local_day ORDER BY local_day", (f,))][-400:]

    # Average day profile, local time, last 28 days
    profile = {}
    for f in FUELS:
        if not last_day.get(f):
            continue
        since = (_d(last_day[f]) - timedelta(days=27)).isoformat()
        slots = {"weekday": defaultdict(list), "weekend": defaultdict(list)}
        for r in con.execute("SELECT local_slot, weekend, kwh FROM consumption WHERE fuel=? AND local_day>=?", (f, since)):
            slots["weekend" if r["weekend"] else "weekday"][r["local_slot"]].append(r["kwh"])
        profile[f] = {k: {slot: round(sum(v) / len(v), 3) for slot, v in sorted(s.items())} for k, s in slots.items()}

    # Last 7 days, half-hourly, local time
    recent = {}
    for f in FUELS:
        if not last_day.get(f):
            continue
        since = (_d(last_day[f]) - timedelta(days=6)).isoformat()
        recent[f] = [{"t": f'{r["local_day"]} {r["local_slot"]}', "kwh": round(r["kwh"], 3)} for r in con.execute(
            "SELECT local_day, local_slot, kwh FROM consumption WHERE fuel=? AND local_day>=? ORDER BY interval_start", (f, since))]

    # Unit costs per month: what was actually paid per kWh, split into energy and standing charge
    costs = {}
    for f in FUELS:
        st = defaultdict(lambda: [0, 0.0])
        for r in con.execute("SELECT day, pence FROM standing WHERE fuel=?", (f,)):
            st[r["day"][:7]][0] += 1
            st[r["day"][:7]][1] += r["pence"]
        rows = []
        for r in con.execute("SELECT substr(local_day,1,7) m, SUM(kwh) kwh, SUM(pence) pence FROM consumption "
                             "WHERE fuel=? GROUP BY m ORDER BY m", (f,)):
            days, sp = st.get(r["m"], [0, 0.0])
            kwh, ep = r["kwh"], r["pence"]
            rows.append({"month": r["m"], "kwh": round(kwh, 1), "energy_p": round(ep, 1), "standing_p": round(sp, 1), "days": days,
                         "unit_p": round(ep / kwh, 3) if kwh else None,
                         "standing_p_day": round(sp / days, 3) if days else None,
                         "all_in_p": round((ep + sp) / kwh, 2) if kwh else None})
        costs[f] = rows

    import weather
    wx = weather.analyse(con, cfg, billing, month_rows)
    import heating
    try:
        heat = heating.analyse(con, cfg)
    except Exception as e:   # never let the heating analysis break the dashboard
        heat = {"available": False, "error": str(e)}

    series = build_series(con, daily, heat, costs, norm)

    return {
        "series": series,
        "normalise": {k: v for k, v in norm.items() if k != "days"},
        "events": _events(),
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "account": meta.get("account", ""),
        "tariffs": meta.get("tariffs", {}),
        "gas_unit": meta.get("gas_unit"),
        "repo": meta.get("repo"),
        "schedule": meta.get("schedule", {}),
        "rates": {f: (meta.get("tariffs", {}).get(f) or {}).get("unit_p") for f in FUELS},
        "reduction_pct": reduction * 100,
        "baseline_year": baseline_year,
        "billed_to": billed_to,
        "last_day": last_day,
        "monthly": month_rows,
        "daily": daily,
        "profile": profile,
        "recent": recent,
        "billing": {f: billing[f] for f in FUELS},
        "fetch_log": [dict(r) for r in con.execute("SELECT ts, job, ok, detail FROM fetch_log ORDER BY rowid DESC")],
        "weather": wx,
        "heating": heat,
        "costs": costs,
        "water": _water(),
    }
