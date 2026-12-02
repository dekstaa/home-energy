# Home energy dashboard

Same dashboard as the NEC one, for a home Octopus account. It runs entirely on GitHub:

- **GitHub Actions** fetches your smart meter readings, tariff rates and local weather twice a day (07:17 and 15:17 UTC).
- **GitHub Pages** hosts the page. The data is **encrypted** with your dashboard password before it's published, so anyone who finds the link sees only a password box.
- Nothing is stored in the repo except code. Every run rebuilds all of the history from Octopus.

## One-time setup

1. **Secrets.** In the repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:

   | Name | Value |
   |---|---|
   | `OCTOPUS_API_KEY` | your `sk_live_...` key (octopus.energy → Personal details → Developer settings → API access) |
   | `OCTOPUS_ACCOUNT` | your account number, `A-XXXXXXXX` |
   | `DASHBOARD_PASSWORD` | any password; you type this to open the page |
   | `HOME_LAT`, `HOME_LON` | optional: your location to 2 decimal places, for the weather data. The default is Rotherham |

2. **Pages.** Go to **Settings → Pages → Build and deployment → Source** and choose **GitHub Actions**.
3. **First run.** Go to **Actions → Update energy dashboard → Run workflow**. It takes about 2 minutes.
4. Open `https://<your-username>.github.io/home-energy/`, enter the password and tick "Remember on this device".

## Day to day

- It updates itself. Your laptop doesn't need to be on.
- **Update now** opens the GitHub page with the **Run workflow** button.
- If a run fails (for example, Octopus rejects the key), GitHub emails you, and the last good dashboard stays up.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. The workflow re-enables itself on each run to stop that.

## How costs are worked out

Each half hour's kWh is multiplied by the unit rate in force at that moment on your tariff, and the daily standing charge is added. Both include VAT. This works for Flexible (rates change each quarter with the price cap), Agile, Tracker, Go and fixed tariffs. Tariff changes and meter swaps are picked up from the account automatically.

**Gas units:** smart gas meters report in m³ (SMETS2) or kWh (SMETS1). The fetcher works out which from the numbers and converts m³ to kWh using a calorific value of 39.5. If the gas figures look about 11 times too big or too small, set `gas_unit = m3` or `kwh` in `config.ini`.

## Settings (`config.ini`, no secrets)

- `[targets]`: each month's target is the same month in `baseline_year`, minus `reduction_pct`. Override a single month with, for example, `gas_2027-01 = 1500`.
- `[octopus] history_start`: how far back to fetch.
- `[weather]`: the default location and the degree-day bases.

## Run it locally (optional)

```
pip install -r requirements.txt
set OCTOPUS_API_KEY=sk_live_...
set OCTOPUS_ACCOUNT=A-XXXXXXXX
set DASHBOARD_PASSWORD=anything
python octopus_fetch.py --test     # check the key: lists meters and tariffs
python build.py
python -m http.server -d dist 8050 # then open http://localhost:8050
```

## Files

| File | Purpose |
|---|---|
| `octopus_fetch.py` | Octopus API: account discovery, half-hourly consumption, tariff rates |
| `weather.py` | Open-Meteo temperatures, degree-days and the weather model (unchanged from NEC) |
| `energy.py` | storage, monthly totals, targets, profiles |
| `build.py` | runs everything, encrypts the data, writes `dist/` |
| `web/index.html` | the dashboard (decrypts in the browser) |
| `.github/workflows/update.yml` | the schedule and the Pages deploy |
