#!/usr/bin/env python3
"""Pull a domestic Octopus account's smart meter data and tariff rates.

  python3 octopus_fetch.py --test     # check key + account, print what was found

Everything is discovered from the account number: meter points, meter serials, and the
tariff agreements (so a tariff change or meter swap needs no config change).
Cost per half hour = kWh x the unit rate valid at that moment (inc. VAT), plus the daily
standing charge, so it handles Flexible price-cap changes, Agile, Tracker, Go etc.
"""
import argparse
import re
import base64
import bisect
import json
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import energy

TIMEOUT = 60


class ApiError(Exception):
    def __init__(self, msg, status=None, new_url=None):
        super().__init__(msg)
        self.status, self.new_url = status, new_url


def safe(e):
    """Error text without URLs, account or meter numbers (for public logs)."""
    msg = re.sub(r"https?://\S+", "<url>", str(e))
    msg = re.sub(r"\bA-[0-9A-F]{8}\b", "<id>", msg)
    return re.sub(r"\b(?=[A-Z0-9]*\d)[A-Z0-9]{6,}\b", "<id>", msg)  # MPAN/MPRN/serials


def _request(url, headers=None, tries=3):
    """GET JSON. Retries network blips, and follows Octopus's DOMAIN_MIGRATED (HTTP 410) redirect."""
    import time
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(url, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            new_url = None
            try:
                for err in json.loads(body).get("errors") or []:
                    new_url = new_url or (err.get("extensions") or {}).get("newUrl")
            except ValueError:
                pass
            if e.code >= 500 and attempt < tries - 1:
                last = ApiError(f"HTTP {e.code} for {url.split('?')[0]}", e.code)
                time.sleep(5 * (attempt + 1))
                continue
            raise ApiError(f"HTTP {e.code} for {url.split('?')[0]}: {body[:300]}", e.code, new_url)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = ApiError(f"Cannot reach {url.split('?')[0]}: {getattr(e, 'reason', e)}")
            if attempt < tries - 1:
                time.sleep(5 * (attempt + 1))
    raise last


def _dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def _iso(d):
    return d.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class Octopus:
    def __init__(self, cfg):
        o = cfg["octopus"]
        self.base = o.get("api_base", "https://api.octopus.energy").rstrip("/")
        self.key = o.get("api_key", "").strip()
        self.account = o.get("account_number", "").strip()
        if not self.key:
            raise ApiError("No API key. Set the OCTOPUS_API_KEY secret.")
        if not self.account:
            raise ApiError("No account number. Set the OCTOPUS_ACCOUNT secret.")

    def rest(self, path, params=None, auth=True):
        headers = {}
        if auth:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{self.key}:".encode()).decode()
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        results = []
        while url:
            try:
                page = _request(url, headers)
            except ApiError as e:
                if e.status != 410 or not e.new_url:
                    raise
                # Octopus moved the API: switch host for this and every later call
                new = urllib.parse.urlsplit(e.new_url)
                old = urllib.parse.urlsplit(url)
                self.base = f"{new.scheme}://{new.netloc}"
                print(f"  Octopus API moved to {new.netloc}; following")
                url = urllib.parse.urlunsplit((new.scheme, new.netloc, new.path or old.path, new.query or old.query, ""))
                page = _request(url, headers)
            if "results" not in page:
                return page
            results.extend(page["results"])
            url = page.get("next")
        return results

    # ---- account discovery
    def discover(self):
        acct = self.rest(f"/v1/accounts/{self.account}/")
        props = acct.get("properties") or []
        live = [p for p in props if not p.get("moved_out_at")] or props
        points = []
        for p in live:
            for mp in p.get("electricity_meter_points") or []:
                if mp.get("is_export"):
                    continue
                points.append({"fuel": "electricity", "point": mp["mpan"],
                               "serials": [m["serial_number"] for m in mp.get("meters") or [] if m.get("serial_number")],
                               "agreements": mp.get("agreements") or []})
            for mp in p.get("gas_meter_points") or []:
                points.append({"fuel": "gas", "point": mp["mprn"],
                               "serials": [m["serial_number"] for m in mp.get("meters") or [] if m.get("serial_number")],
                               "agreements": mp.get("agreements") or []})
        return points

    # ---- consumption
    def consumption(self, fuel, point, serial, period_from):
        kind = "electricity-meter-points" if fuel == "electricity" else "gas-meter-points"
        rows = self.rest(f"/v1/{kind}/{point}/meters/{serial}/consumption/",
                         {"period_from": period_from, "page_size": 25000, "order_by": "period"})
        return [{"start": _iso(_dt(r["interval_start"])), "kwh": float(r["consumption"])} for r in rows]

    # ---- tariff rates
    def _rate_list(self, fuel, tariff_code, kind, period_from):
        product = "-".join(tariff_code.split("-")[2:-1])
        tariffs = "electricity-tariffs" if fuel == "electricity" else "gas-tariffs"
        rows = self.rest(f"/v1/products/{product}/{tariffs}/{tariff_code}/{kind}/",
                         {"period_from": period_from, "page_size": 1500}, auth=False)
        # Some tariffs list separate direct-debit and non-direct-debit prices; use direct debit when present
        dd = [r for r in rows if r.get("payment_method") in (None, "DIRECT_DEBIT")]
        return [{"from": _dt(r["valid_from"]) if r.get("valid_from") else datetime(2000, 1, 1, tzinfo=timezone.utc),
                 "to": _dt(r["valid_to"]) if r.get("valid_to") else datetime(2100, 1, 1, tzinfo=timezone.utc),
                 "p": float(r["value_inc_vat"])} for r in (dd or rows)]

    def rates(self, fuel, agreements, since):
        """Unit-rate and standing-charge timelines across all agreements, clipped to each agreement."""
        unit, standing, info = [], [], []
        for a in agreements:
            code = a.get("tariff_code")
            if not code:
                continue
            a_from = _dt(a["valid_from"]) if a.get("valid_from") else datetime(2000, 1, 1, tzinfo=timezone.utc)
            a_to = _dt(a["valid_to"]) if a.get("valid_to") else datetime(2100, 1, 1, tzinfo=timezone.utc)
            if a_to <= since:
                continue
            pf = _iso(max(a_from, since))
            u = []
            for kind in ("standard-unit-rates", "day-unit-rates"):
                try:
                    u = self._rate_list(fuel, code, kind, pf)
                except ApiError:
                    u = []
                if u:
                    break
            s = self._rate_list(fuel, code, "standing-charges", pf)
            for lst, out in ((u, unit), (s, standing)):
                for r in lst:
                    lo, hi = max(r["from"], a_from), min(r["to"], a_to)
                    if lo < hi:
                        out.append((lo, hi, r["p"]))
            info.append({"tariff_code": code, "from": a.get("valid_from"), "to": a.get("valid_to")})
        unit.sort()
        standing.sort()
        return Timeline(unit), Timeline(standing), info


def _compact(spans, since, limit=400):
    """Rate changes from `since` on, merging repeats. Half-hourly tariffs (Agile) are too many
    to list and return None; the monthly averages cover those."""
    out = []
    for lo, hi, p in spans:
        if hi <= since:
            continue
        lo = max(lo, since)
        if out and abs(out[-1]["p"] - p) < 1e-9 and out[-1]["_hi"] >= lo:
            out[-1]["_hi"] = hi
            continue
        out.append({"from": lo.isoformat()[:10], "p": round(p, 4), "_hi": hi})
    if len(out) > limit:
        return None
    for o in out:
        o["to"] = None if o["_hi"].year >= 2100 else o["_hi"].isoformat()[:10]
        del o["_hi"]
    return out


class Timeline:
    """Fast lookup of the rate in force at a given moment."""

    def __init__(self, spans):
        self.spans = spans
        self.starts = [s[0] for s in spans]

    def at(self, t):
        i = bisect.bisect_right(self.starts, t) - 1
        while i >= 0:
            lo, hi, p = self.spans[i]
            if lo <= t < hi:
                return p
            if hi <= t:
                return None
            i -= 1
        return None

    def current(self):
        return self.at(datetime.now(timezone.utc))


# ---------------------------------------------------------------- jobs

def _gas_is_m3(rows, cfg):
    unit = cfg.get("octopus", "gas_unit", fallback="auto").lower()
    if unit in ("m3", "kwh"):
        return unit == "m3", f"set in config ({unit})"
    daily = defaultdict(float)
    for r in rows:
        daily[energy.to_local(r["start"]).date()] += r["kwh"]
    if not daily:
        return False, "no data"
    vals = sorted(daily.values())
    p90 = vals[int(len(vals) * 0.9) - 1] if len(vals) >= 10 else max(vals)
    # A heated home uses 30-100 kWh/day of gas on cold days, which is 3-9 m3.
    return p90 < 15, f"auto: busiest days around {p90:.1f} units/day"


def fetch_all(cfg, con):
    """Fetch everything into con. Returns metadata for the page."""
    meta = {"tariffs": {}, "gas_unit": None}
    since = datetime.fromisoformat(cfg.get("octopus", "history_start", fallback="2023-01-01")).replace(tzinfo=timezone.utc)
    api = Octopus(cfg)
    meta["account"] = api.account
    points = api.discover()
    energy.log_fetch(con, "account", True, f"{len(points)} meter points")
    # Never print meter numbers or the account number: Actions logs are public on a public repo
    print("  account: " + ", ".join(f"{sum(1 for p in points if p['fuel']==f)} {f} meter point(s)" for f in energy.FUELS))

    for fuel in energy.FUELS:
        fps = [p for p in points if p["fuel"] == fuel]
        if not fps:
            energy.log_fetch(con, f"{fuel}", False, "no meter point on the account")
            continue
        # consumption: keep the largest reading per half hour across serials (handles meter swaps and duplicates)
        best = {}
        for p in fps:
            for n, serial in enumerate(p["serials"], 1):
                try:
                    rows = api.consumption(fuel, p["point"], serial, _iso(since))
                    print(f"  {fuel} meter {n}: {len(rows)} half-hour readings")
                    energy.log_fetch(con, f"consumption {fuel} meter {n}", True, f"{len(rows)} readings")
                except ApiError as e:
                    print(f"  {fuel} meter {n}: {safe(e)}")
                    energy.log_fetch(con, f"consumption {fuel} meter {n}", False, safe(e))
                    continue
                for r in rows:
                    if r["start"] not in best or r["kwh"] > best[r["start"]]["kwh"]:
                        best[r["start"]] = r
        rows = sorted(best.values(), key=lambda r: r["start"])
        if not rows:
            raise ApiError(f"no {fuel} readings came back (see the lines above)")

        if fuel == "gas":
            is_m3, why = _gas_is_m3(rows, cfg)
            meta["gas_unit"] = {"m3": is_m3, "why": why}
            if is_m3:
                factor = cfg.getfloat("octopus", "gas_volume_correction", fallback=1.02264) * \
                         cfg.getfloat("octopus", "gas_calorific_value", fallback=39.5) / 3.6
                for r in rows:
                    r["kwh"] *= factor
            print(f"  gas unit: {'m3, converted to kWh' if is_m3 else 'kWh'}")

        agreements = [a for p in fps for a in p["agreements"]]
        try:
            unit, standing, info = api.rates(fuel, agreements, since)
            energy.log_fetch(con, f"rates {fuel}", True, ", ".join(i["tariff_code"] for i in info))
        except ApiError as e:
            unit, standing, info = Timeline([]), Timeline([]), []
            energy.log_fetch(con, f"rates {fuel}", False, safe(e))
            print(f"  {fuel} rates: {safe(e)}")
        missing = 0
        for r in rows:
            p = unit.at(_dt(r["start"]))
            if p is None:
                missing += 1
                p = 0.0
            r["pence"] = r["kwh"] * p
        if missing:
            energy.log_fetch(con, f"rates {fuel}", False, f"{missing} half hours had no matching unit rate")
        energy.insert_consumption(con, fuel, rows)

        days = sorted({energy.to_local(r["start"]).date() for r in rows})
        st_rows = []
        for d in days:
            midday = datetime(d.year, d.month, d.day, 12, tzinfo=energy.LONDON)
            st_rows.append((d.isoformat(), standing.at(midday.astimezone(timezone.utc)) or 0.0))
        energy.insert_standing(con, fuel, st_rows)

        cur = info[-1]["tariff_code"] if info else None
        first = _dt(rows[0]["start"])
        meta["tariffs"][fuel] = {"code": cur, "unit_p": unit.current(), "standing_p": standing.current(),
                                 "unit_spans": _compact(unit.spans, first), "standing_spans": _compact(standing.spans, first),
                                 "history": info}
    energy.build_monthly_billing(con)
    return meta


def fetch_weather(con, cfg):
    import weather
    start = min(cfg.get("octopus", "history_start", fallback="2023-01-01"),
                cfg.get("weather", "normal_from", fallback="2006-01-01"))
    end = (date.today() - timedelta(days=1)).isoformat()
    try:
        rows = weather.fetch(cfg, start, end)
        n = energy.upsert_weather(con, rows)
        print(f"  weather: {n} days")
        energy.log_fetch(con, "weather", True, f"{n} days")
    except Exception as e:  # weather is optional
        print(f"  weather: failed ({e})")
        energy.log_fetch(con, "weather", False, e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()
    cfg = energy.load_config()
    if args.test:
        try:
            api = Octopus(cfg)
            for p in api.discover():
                print(p["fuel"], p["point"], "meters:", p["serials"])
                for a in p["agreements"]:
                    print("   tariff", a.get("tariff_code"), a.get("valid_from"), "->", a.get("valid_to"))
        except ApiError as e:
            print(e)
            return 2
        return 0
    con = energy.connect()
    meta = fetch_all(cfg, con)
    print(json.dumps(meta, default=str, indent=1)[:2000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
