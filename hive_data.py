"""Encrypted store of Hive indoor temperature readings: data/hive_indoor.enc.json.

Format inside (after AES-256-GCM decryption with HIVE_DATA_KEY): JSON list of [unix_seconds, temp_c].
"""
import base64, json, os

import energy

PATH = os.path.join(energy.BASE_DIR, "data", "hive_indoor.enc.json")


def key_from_env():
    k = os.environ.get("HIVE_DATA_KEY", "").strip()
    return base64.b64decode(k) if k else None


def load(key):
    if not key or not os.path.exists(PATH):
        return []
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    blob = json.load(open(PATH))
    pt = AESGCM(key).decrypt(base64.b64decode(blob["iv"]), base64.b64decode(blob["ct"]), b"hive-indoor")
    return json.loads(pt)


def save(key, rows):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(rows, separators=(",", ":")).encode(), b"hive-indoor")
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    with open(PATH, "w") as fh:
        json.dump({"v": 1, "iv": base64.b64encode(iv).decode(), "ct": base64.b64encode(ct).decode()}, fh)


def into_db(con):
    """Load readings into the indoor table. Returns count (0 if no key or file)."""
    rows = load(key_from_env())
    con.execute("CREATE TABLE IF NOT EXISTS indoor (ts INTEGER PRIMARY KEY, local_day TEXT, temp REAL)")
    from datetime import datetime, timezone
    with con:
        con.executemany("INSERT OR REPLACE INTO indoor VALUES (?,?,?)",
                        [(ts, datetime.fromtimestamp(ts, timezone.utc).astimezone(energy.LONDON).date().isoformat(), t)
                         for ts, t in rows])
    return len(rows)
