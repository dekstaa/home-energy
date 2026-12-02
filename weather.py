"""Outdoor temperature, degree-days and weather normalisation.

Temperatures: Open-Meteo (free, no key). Daily mean temperature at the site.
Degree-days (mean-temperature method):
    HDD = max(0, heating_base - Tmean)   how much heating the weather demanded
    CDD = max(0, Tmean - cooling_base)   how much cooling the weather demanded
Energy signature, fitted on billing periods:
    kWh = base_per_day * days + per_HDD * HDD + per_CDD * CDD
Expected-for-weather = the model applied to a month's actual weather. Actual / expected
tells you whether the site used more or less than the weather alone explains.
"""
import calendar
import json
import urllib.parse
import urllib.request
from datetime import date, timedelta

ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
RECENT = "https://api.open-meteo.com/v1/forecast"


def _get(url, params, tries=4):
    import time
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(url + "?" + urllib.parse.urlencode(params), timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(10 * (attempt + 1))


def fetch(cfg, start, end):
    """Daily temps from start..end inclusive (YYYY-MM-DD). Archive for history, forecast API for the last fortnight."""
    lat, lon = cfg.get("weather", "latitude", fallback="53.36"), cfg.get("weather", "longitude", fallback="-1.22")
    base = {"latitude": lat, "longitude": lon, "timezone": "Europe/London",
            "daily": "temperature_2m_mean,temperature_2m_min,temperature_2m_max"}
    rows = {}

    def add(data):
        d = data.get("daily") or {}
        for i, day in enumerate(d.get("time", [])):
            t = d["temperature_2m_mean"][i]
            if t is not None and start <= day <= end:
                rows[day] = {"day": day, "tmean": t, "tmin": d["temperature_2m_min"][i], "tmax": d["temperature_2m_max"][i]}

    add(_get(ARCHIVE, dict(base, start_date=start, end_date=end)))
    if end >= (date.today() - timedelta(days=14)).isoformat():
        add(_get(RECENT, dict(base, past_days=14, forecast_days=1)))
    return sorted(rows.values(), key=lambda r: r["day"])


# ---------------------------------------------------------------- maths (stdlib only)

def _solve(a, b):
    """Gaussian elimination for a small square system."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                m[r] = [x - f * y for x, y in zip(m[r], m[c])]
    return [m[i][n] / m[i][i] for i in range(n)]


MIN_DEGREE_DAYS = 30  # a term needs at least this many degree-days in the window to be fitted


def _fit(periods, terms):
    """Least squares on totals: kwh = sum(coef * feature). Drops terms that come out negative
    or that the weather in the window gives too little signal to estimate."""
    terms = [t for t in terms if t == "days" or sum(p[t] for p in periods) >= MIN_DEGREE_DAYS]
    while terms:
        x = [[p[t] for t in terms] for p in periods]
        y = [p["kwh"] for p in periods]
        ata = [[sum(r[i] * r[j] for r in x) for j in range(len(terms))] for i in range(len(terms))]
        aty = [sum(r[i] * yy for r, yy in zip(x, y)) for i in range(len(terms))]
        coef = _solve(ata, aty)
        if coef is None:
            terms.pop()
            continue
        neg = [t for t, c in zip(terms, coef) if c < 0 and t != "days"]
        if neg:
            terms.remove(neg[0])
            continue
        return dict(zip(terms, coef))
    return None


def _r2_per_day(periods, coef):
    w = [p["days"] for p in periods]
    act = [p["kwh"] / p["days"] for p in periods]
    pred = [sum(coef.get(t, 0) * p[t] for t in ("days", "hdd", "cdd")) / p["days"] for p in periods]
    mean = sum(a * wi for a, wi in zip(act, w)) / sum(w)
    ss_tot = sum(wi * (a - mean) ** 2 for a, wi in zip(act, w))
    ss_res = sum(wi * (a - b) ** 2 for a, b, wi in zip(act, pred, w))
    return 1 - ss_res / ss_tot if ss_tot else None


def _add_months(d, n):
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


# ---------------------------------------------------------------- analysis

def analyse(con, cfg, billing, month_rows):
    temps = {r["day"]: r["tmean"] for r in con.execute("SELECT day, tmean FROM weather WHERE tmean IS NOT NULL")}
    if not temps:
        return {"available": False}
    hb = cfg.getfloat("weather", "heating_base_c", fallback=15.5)
    cb = cfg.getfloat("weather", "cooling_base_c", fallback=18.0)
    model_months = cfg.getint("weather", "model_months", fallback=12)

    def dd(day):
        t = temps.get(day)
        return None if t is None else (max(0.0, hb - t), max(0.0, t - cb), t)

    def span(start, end):
        d, out = date.fromisoformat(start), {"days": 0, "covered": 0, "hdd": 0.0, "cdd": 0.0, "tsum": 0.0}
        e = date.fromisoformat(end)
        while d < e:
            out["days"] += 1
            v = dd(d.isoformat())
            if v:
                out["covered"] += 1
                out["hdd"] += v[0]
                out["cdd"] += v[1]
                out["tsum"] += v[2]
            d += timedelta(days=1)
        out["tmean"] = out["tsum"] / out["covered"] if out["covered"] else None
        return out

    # Monthly weather
    monthly = {}
    for r in month_rows:
        y, m = map(int, r["month"].split("-"))
        first = date(y, m, 1)
        s = span(first.isoformat(), _add_months(first, 1).isoformat())
        monthly[r["month"]] = {"tmean": None if s["tmean"] is None else round(s["tmean"], 1),
                               "hdd": round(s["hdd"], 1), "cdd": round(s["cdd"], 1),
                               "complete": s["covered"] == s["days"], "days": s["days"]}

    models, points = {}, {}
    terms = {"gas": ("days", "hdd"), "electricity": ("days", "hdd", "cdd")}
    for fuel, rows in billing.items():
        periods = []
        for r in rows:
            s = span(r["period_start"], r["period_end"])
            if s["days"] >= 5 and s["covered"] == s["days"] and r["kwh"] > 0:
                periods.append({"start": r["period_start"], "end": r["period_end"], "kwh": r["kwh"],
                                "days": s["days"], "hdd": s["hdd"], "cdd": s["cdd"], "tmean": s["tmean"]})
        if not periods:
            continue
        last_end = date.fromisoformat(max(p["end"] for p in periods))
        cutoff = _add_months(last_end, -model_months).isoformat()
        window = [p for p in periods if p["end"] > cutoff]
        if len(window) < 4:
            window = periods
        coef = _fit(window, terms[fuel])
        if not coef:
            continue
        r2 = _r2_per_day(window, coef)
        models[fuel] = {
            "base_per_day": round(coef.get("days", 0), 2), "per_hdd": round(coef.get("hdd", 0), 2),
            "per_cdd": round(coef.get("cdd", 0), 2), "r2": None if r2 is None else round(r2, 3), "n": len(window),
            "reliable": r2 is not None and r2 >= cfg.getfloat("weather", "min_r2", fallback=0.5),
            "from": min(p["start"] for p in window), "to": max(p["end"] for p in window)}
        in_window = {(p["start"], p["end"]) for p in window}
        points[fuel] = [{"start": p["start"], "end": p["end"], "tmean": round(p["tmean"], 1),
                         "kwh_day": round(p["kwh"] / p["days"], 1), "in_model": (p["start"], p["end"]) in in_window,
                         "exp_day": round((coef.get("days", 0) * p["days"] + coef.get("hdd", 0) * p["hdd"]
                                           + coef.get("cdd", 0) * p["cdd"]) / p["days"], 1)} for p in periods]
        for mk, w in monthly.items():
            if w["complete"]:
                w[f"exp_{fuel}"] = round(coef.get("days", 0) * w["days"] + coef.get("hdd", 0) * w["hdd"]
                                         + coef.get("cdd", 0) * w["cdd"], 1)

    return {"available": True, "heating_base_c": hb, "cooling_base_c": cb, "model_months": model_months,
            "latest_day": max(temps), "first_day": min(temps),
            "models": models, "monthly": monthly, "points": points}
