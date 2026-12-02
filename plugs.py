"""Smart plug data (Tapo P110 exports), encrypted at data/plugs.enc.json.

Import with tools/import_tapo.py: it reads the Energy Usage.xls (Day = hourly for 7 days,
Month = daily for ~2 months, Year = monthly) and merges into what is already stored, so each new
export extends the history. Same key as the other private data (HIVE_DATA_KEY).
"""
import base64, json, os, re

import energy

PATH = os.path.join(energy.BASE_DIR, "data", "plugs.enc.json")
AAD = b"plugs"


def slug(name):
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _key():
    k = os.environ.get("HIVE_DATA_KEY", "").strip()
    return base64.b64decode(k) if k else None


def load(key=None):
    key = key or _key()
    if not key or not os.path.exists(PATH):
        return {"devices": {}}
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    blob = json.load(open(PATH))
    return json.loads(AESGCM(key).decrypt(base64.b64decode(blob["iv"]), base64.b64decode(blob["ct"]), AAD))


def save(key, data):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(data, separators=(",", ":")).encode(), AAD)
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH, "w") as fh:
        json.dump({"v": 1, "iv": base64.b64encode(iv).decode(), "ct": base64.b64encode(ct).decode()}, fh)


def summary():
    try:
        data = load()
    except Exception as e:
        return {"available": False, "error": type(e).__name__}
    devs = []
    for name, d in sorted(data.get("devices", {}).items()):
        daily = d.get("daily", {})
        monthly = dict(d.get("monthly", {}))
        for day, v in daily.items():     # daily data beats monthly where both exist
            monthly.setdefault(day[:7], None)
        months = sorted(m for m, v in d.get("monthly", {}).items() if v)
        hourly = sorted(d.get("hourly", {}).items())
        devs.append({"name": name, "key": "plug_" + slug(name) + "_kwh", "daily": daily, "monthly": d.get("monthly", {}),
                     "hourly": hourly[-24 * 14:], "first": months[0] if months else (min(daily) if daily else None),
                     "note": d.get("note", "")})
    return {"available": bool(devs), "devices": devs}
