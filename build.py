#!/usr/bin/env python3
"""Fetch everything, build the dashboard data, encrypt it and write the site to dist/.

  python3 build.py                 # what GitHub Actions runs
  python3 build.py --plain         # local testing only: writes unencrypted data too

Needs env vars OCTOPUS_API_KEY, OCTOPUS_ACCOUNT, DASHBOARD_PASSWORD.
"""
import argparse
import base64
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone

import energy
import octopus_fetch

PBKDF2_ITER = 600_000  # OWASP 2023 recommendation for PBKDF2-SHA256


def site_salt():
    """Fixed per site, so a browser can keep the derived key instead of the password.
    Salts don't need to be secret, only unique."""
    import hashlib
    return hashlib.sha256(("home-energy:" + os.environ.get("GITHUB_REPOSITORY", "local")).encode()).digest()[:16]


def encrypt(payload: bytes, password: str) -> dict:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    salt, iv = site_salt(), os.urandom(12)
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITER).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, payload, None)
    b64 = lambda b: base64.b64encode(b).decode()
    return {"v": 1, "kdf": "PBKDF2-SHA256", "iter": PBKDF2_ITER, "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)}


def schedule(cfg):
    now = datetime.now(timezone.utc)
    times = energy.cfg_list(cfg, "schedule", "runs_utc") or ["07:17"]
    cands = []
    for day in (0, 1):
        for t in times:
            hh, mm = map(int, t.split(":"))
            c = (now + timedelta(days=day)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if c > now:
                cands.append(c)
    return {"next_run": min(cands).isoformat(timespec="minutes"), "runs_utc": times}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plain", action="store_true", help="also write unencrypted data.json (local testing only)")
    ap.add_argument("--out", default=os.path.join(energy.BASE_DIR, "dist"))
    args = ap.parse_args()

    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not password and not args.plain:
        print("DASHBOARD_PASSWORD is not set. Refusing to publish unencrypted data.")
        return 2

    cfg = energy.load_config()
    con = energy.connect()
    print(f"[{datetime.now():%Y-%m-%d %H:%M}] update starting")
    octopus_fetch.fetch_weather(con, cfg)
    weather_ok = bool(energy.last_weather_day(con))
    try:
        meta = octopus_fetch.fetch_all(cfg, con)
        ok = True
        energy.log_fetch(con, "update complete", True, "")
    except octopus_fetch.ApiError as e:
        print(f"  octopus: {octopus_fetch.safe(e)}")
        energy.log_fetch(con, "octopus", False, octopus_fetch.safe(e))
        meta, ok = {}, False

    import hive_data
    try:
        n = hive_data.into_db(con)
        print(f"  hive indoor: {n} readings" if n else "  hive indoor: none (no HIVE_DATA_KEY or no file)")
        energy.log_fetch(con, "hive indoor", True, f"{n} readings")
    except Exception as e:   # wrong key or corrupt file: carry on without indoor data
        print(f"  hive indoor: could not decrypt ({type(e).__name__})")
        energy.log_fetch(con, "hive indoor", False, type(e).__name__)

    meta["repo"] = os.environ.get("GITHUB_REPOSITORY")
    meta["schedule"] = schedule(cfg)
    summary = energy.build_summary(con, cfg, meta)
    payload = json.dumps(summary, separators=(",", ":")).encode()

    if os.path.exists(args.out):
        shutil.rmtree(args.out)
    shutil.copytree(os.path.join(energy.BASE_DIR, "web"), args.out)
    with open(os.path.join(args.out, ".nojekyll"), "w"):
        pass
    if password:
        with open(os.path.join(args.out, "data.enc.json"), "w") as fh:
            json.dump(encrypt(payload, password), fh)
    if args.plain:
        with open(os.path.join(args.out, "data.json"), "wb") as fh:
            fh.write(payload)
    n = {f: len(summary["daily"][f]) for f in energy.FUELS}
    print(f"  wrote {args.out} ({len(payload)//1024} KB data, days: {n})")
    # If Octopus could not be read, fail the run: GitHub emails you, and the deploy step is
    # skipped so the last good dashboard stays up instead of an empty one.
    if not weather_ok:
        print("  weather missing: not publishing, the last good dashboard stays up")
    return 0 if (ok and weather_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
