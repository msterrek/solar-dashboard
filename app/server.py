"""
APsystems solar dashboard for Echo Show (or any browser).

Logs in to the APsystems cloud the same way the AP EasyPower app does (with
your app account name + password), reads the EZ1 inverter and the APmeter,
and serves a full-screen dashboard on http://<server>:8080.

The login method comes from the open-source Home Assistant add-on
"apsystems-easypower-ha" (reverse-engineered from the app). It is not an
official APsystems API, so an app update from APsystems could break it.

Needs: Python 3.9+ and the "cryptography" package.
"""

import base64
import json
import math
import os
import random
import ssl
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# ---------------------------------------------------------------- config

def env(name, default=""):
    return os.environ.get(name, default).strip()

USERNAME = env("APS_USERNAME")
PASSWORD = os.environ.get("APS_PASSWORD", "")
POLL_SECONDS = max(60, int(env("POLL_SECONDS", "180")))
STATS_EVERY_SECONDS = 1800          # inverter month/lifetime totals change slowly
GRID_SIGN = -1 if env("GRID_SIGN", "1") == "-1" else 1   # flip if import/export look reversed
TIMEZONE = env("TZ", "America/Denver")
PORT = int(env("PORT", "8080"))
DATA_DIR = env("DATA_DIR", "/data")
DEMO = env("DEMO", "0").lower() in ("1", "true", "yes")
TITLE = env("DASHBOARD_TITLE", "Solar")
# Rough location, only used to draw sunrise/sunset on the dashboard (default: Denver area)
LATITUDE = float(env("LATITUDE", "39.7"))
LONGITUDE = float(env("LONGITUDE", "-105.0"))
# Only used for the "estimated savings" on the history page
PRICE = float(env("ELECTRICITY_PRICE", "0.15"))
CURRENCY = env("CURRENCY", "$")

BASE = "https://app.api.apsystemsema.com:9223"
APP_ID = "4029817264d4821d0164d4821dd80015"
APP_SECRET = "EZAd2023"
RSA_KEY = (
    "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAgdwBhVodMQ84lYZhDSGO"
    "UDQAks+NMa7WQ83mR1OyHiIWtZ1wWAh4H7fclkdNS3lWCmDH9ldF7Kf6JlEvZTc0"
    "Textv+YMLXO2gdDIoBvg7vlhY4HxOjXUIFQ+s7cWRrmEIgVVnTBLZU1GMC8zld7W"
    "H9v9EYCAqK7rvGJP0STZ/g6BP8RGJKhdpY6b+ndMXRUBYwkqy8m1SDJHm1FeHSLQ"
    "WTaWbP5pz1yrGkkwvx+pib6wli+WE70/uPHp0zXZK5iUwmRQfOkTjDOGJyEE1dqk"
    "fHDTqne5ED81M4fCIEFYhyvnr1rifVJKHCDRGYQpJ0CiffjjH1ZOGSIN4JPG1EEIj"
    "QIDAQAB"
)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
CRED_FILE = os.path.join(DATA_DIR, "credentials.json")   # written by the /setup page


def tz():
    if ZoneInfo:
        try:
            return ZoneInfo(TIMEZONE)
        except Exception:
            pass
    return None


def now():
    return datetime.now(tz())


def log(*args):
    print(now().strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


def f(x, default=None):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- state (survives restarts)

class State:
    def __init__(self):
        self.data = {
            "devices": None,      # {"system_id", "inverters": [{id, capacity}], "meter": id}
            "day": "",            # date the samples belong to
            "samples": [],        # [["HH:MM", solar W, home W, grid W], ...]
            "day_base": None,     # meter totals at the first sample of the day
            "month_base": None,   # {"month": "YYYY-MM", "iE":..., "eE":..., "since": "YYYY-MM-DD"}
            "stats": {},          # per inverter: month / lifetime totals
            "stats_at": 0,
            "snapshot": None,
            "error": None,
            "next_poll": None,
        }
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as fh:
                self.data.update(json.load(fh))
        except FileNotFoundError:
            pass
        except Exception as e:
            log("Could not read state:", e)

    def save(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh)
            os.replace(tmp, STATE_FILE)
        except Exception as e:
            log("Could not save state:", e)


STATE = State()


# ---------------------------------------------------------------- daily history (kept forever)

HISTORY_FILE = os.path.join(DATA_DIR, "history.json")


class History:
    """One entry per day: totals plus a 15-minute power curve."""

    def __init__(self):
        self.lock = threading.Lock()
        self.days = {}
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as fh:
                self.days = json.load(fh).get("days", {})
        except FileNotFoundError:
            pass
        except Exception as e:
            log("Could not read history:", e)
        fixed = 0
        for d, e in self.days.items():
            measured = integrate_kwh(e.get("curve") or [], max_gap_min=30)
            if measured > (e.get("produced") or 0) + 0.02:
                e["produced"] = round(measured, 3)
                fixed += 1
        if fixed:
            log("Repaired solar total of %d saved day(s) from their power curve" % fixed)
            self.save()

    def save(self):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            tmp = HISTORY_FILE + ".tmp"
            with self.lock, open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"days": self.days}, fh, separators=(",", ":"))
            os.replace(tmp, HISTORY_FILE)
        except Exception as e:
            log("Could not save history:", e)

    def update(self, day, snap, samples):
        with self.lock:
            self.days[day] = summarize_day(snap, samples)
        self.save()

    def summary(self):
        with self.lock:
            return [dict({k: v for k, v in e.items() if k != "curve"}, date=d) for d, e in sorted(self.days.items())]

    def day(self, date):
        with self.lock:
            e = self.days.get(date)
            return dict(e, date=date) if e else None


def downsample(samples, minutes=15):
    buckets = {}
    for t, solar, home, grid in samples:
        h, m = t.split(":")
        key = (int(h) * 60 + int(m)) // minutes
        b = buckets.setdefault(key, [[], [], []])
        for i, v in enumerate((solar, home, grid)):
            if v is not None:
                b[i].append(v)
    out = []
    for key in sorted(buckets):
        b = buckets[key]
        avg = [round(sum(x) / len(x), 1) if x else None for x in b]
        out.append(["%02d:%02d" % divmod(key * minutes, 60)] + avg)
    return out


def integrate_kwh(rows, idx=1, max_gap_min=20):
    """kWh from [time, solar, home, grid] rows (trapezoid rule, skips long gaps)."""
    total, last = 0.0, None
    for r in rows:
        if r[idx] is None:
            continue
        h, m = r[0].split(":")
        t = int(h) * 60 + int(m)
        if last and 0 < t - last[0] <= max_gap_min:
            total += (r[idx] + last[1]) / 2 * (t - last[0]) / 60 / 1000
        last = (t, r[idx])
    return total


def summarize_day(snap, samples):
    t = dict(snap.get("today") or {})
    measured = integrate_kwh(samples)
    if measured > (t.get("produced") or 0) + 0.02:
        t["produced"] = round(measured, 3)
    peak, peak_time = 0.0, None
    for row in samples:
        if row[1] is not None and row[1] > peak:
            peak, peak_time = row[1], row[0]
    return {
        "produced": t.get("produced"), "consumed": t.get("consumed"),
        "imported": t.get("imported"), "exported": t.get("exported"),
        "peak": peak, "peak_time": peak_time,
        "partial": bool(snap.get("today_since")),
        "curve": downsample(samples),
    }


HISTORY = History()


# ---------------------------------------------------------------- APsystems app-cloud client

class ApiError(Exception):
    pass


class Offline(Exception):
    """Device is asleep / not reporting (code 1001), normal at night."""


def _crypto():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    return serialization, padding, Cipher, algorithms, modes


def _rsa(text):
    serialization, padding, _, _, _ = _crypto()
    key = serialization.load_der_public_key(base64.b64decode(RSA_KEY))
    return base64.b64encode(key.encrypt(text.encode(), padding.PKCS1v15())).decode()


def _aes_hex(text, key, iv):
    _, _, Cipher, algorithms, modes = _crypto()
    data = text.encode()
    data += b"\x00" * (16 - len(data) % 16)
    enc = Cipher(algorithms.AES(key.encode()), modes.CBC(iv.encode()[:16])).encryptor()
    return (enc.update(data) + enc.finalize()).hex()


class Client:
    RELOGIN_CODES = (2006, 3000, 3001, 3002, 3003, 3004, 5000)

    def __init__(self, username, password):
        self.username = username
        self.password = password
        self.token = None
        self.user_id = None
        self.ctx = ssl.create_default_context()

    def _http(self, method, url, data=None, auth=True):
        headers = {"Accept": "application/json", "Accept-Language": "en",
                   "User-Agent": "solar-dashboard/2.0"}
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if auth and self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30, context=self.ctx) as r:
                return json.loads(r.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as e:
            raise ApiError("HTTP %s from APsystems" % e.code)
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLError) and self.ctx.verify_mode != ssl.CERT_NONE:
                log("APsystems certificate could not be verified - continuing without check")
                self.ctx = ssl._create_unverified_context()
                return self._http(method, url, data, auth)
            raise ApiError("Cannot reach APsystems cloud: %s" % e.reason)
        except ValueError:
            raise ApiError("APsystems sent an unreadable answer")

    def login(self):
        aes_key = os.urandom(16).hex()
        version = "%016d" % int(random.random() * 10**16)
        body = self._http("POST", BASE + "/api/token/generateToken/user/loginEncrypt", data={
            "app_id": APP_ID, "app_secret": APP_SECRET,
            "key": _rsa(aes_key), "version": _rsa(version),
            "username": _aes_hex(self.username, aes_key, version),
            "password": _aes_hex(self.password, aes_key, version),
        }, auth=False)
        if body.get("code") != 0:
            self.token = None
            if body.get("code") == 2006:
                raise ApiError("Login refused: check APS_USERNAME (account name, not e-mail) "
                               "and APS_PASSWORD")
            raise ApiError("Login failed (code %s)" % body.get("code"))
        self.token = body["data"]["access_token"]
        self.user_id = body["data"]["user_id"]
        log("Logged in to APsystems cloud")

    def get(self, path, retry=True):
        if not self.token:
            self.login()
        body = self._http("GET", BASE + "/aps-api-web/" + path)
        code = body.get("code")
        if retry and code in self.RELOGIN_CODES:
            self.login()
            return self.get(path, retry=False)
        if code == 1001:
            raise Offline(path)
        if code != 0:
            raise ApiError("APsystems code %s on %s" % (code, path.split("/")[-2]))
        return body.get("data") or {}


CLIENT = Client(USERNAME, PASSWORD)


# ---------------------------------------------------------------- polling

def discover():
    if not CLIENT.user_id:
        CLIENT.login()
    user = CLIENT.get("api/v2/user/ezUser/%s" % CLIENT.user_id)
    systems = user.get("systemInfo") or []
    if isinstance(systems, dict):
        systems = [systems]
    if not systems:
        raise ApiError("No system found in this APsystems account")
    sid = systems[0]["system_id"]
    devs = CLIENT.get("api/v2/device/ezInverter/inverterList/%s" % sid).get("inverter") or []
    inverters, meter = [], None
    for d in devs:
        if str(d.get("type", "")).upper() == "SEM" or str(d.get("inverter_dev_id", "")).startswith("M"):
            meter = meter or d["inverter_dev_id"]
        else:
            inverters.append({"id": d["inverter_dev_id"], "capacity": f(d.get("factoryPower"), 0) or 0})
    if not inverters and not meter:
        raise ApiError("No EZ1 or APmeter found in this account")
    STATE.data["devices"] = {"system_id": sid, "inverters": inverters, "meter": meter}
    log("Devices: inverters %s, meter %s" % ([i["id"] for i in inverters], meter))


def poll_once():
    if not STATE.data.get("devices"):
        discover()
    dev = STATE.data["devices"]
    n = now()
    day, month, hhmm = n.strftime("%Y-%m-%d"), n.strftime("%Y-%m"), n.strftime("%H:%M")

    # --- inverter(s)
    solar, solar_today, inv_online, channels = 0.0, 0.0, False, []
    for inv in dev["inverters"]:
        try:
            rt = CLIENT.get("api/v2/data/device/ezInverter/realTime/%s" % inv["id"])
            solar += f(rt.get("power"), 0)
            channels += [f(rt.get("power1"), 0), f(rt.get("power2"), 0)]
            solar_today += f(rt.get("energy"), 0)
            inv_online = True
        except Offline:
            pass
    stats = STATE.data.get("stats") or {}
    if time.time() - STATE.data.get("stats_at", 0) > STATS_EVERY_SECONDS or not stats:
        for inv in dev["inverters"]:
            try:
                st = CLIENT.get("api/v2/data/device/ezInverter/statistic/%s" % inv["id"])
                stats[inv["id"]] = {k: f(st.get(k)) for k in ("todayEnergy", "monthEnergy", "lifetimeEnergy")}
            except Offline:
                pass
        STATE.data["stats"], STATE.data["stats_at"], STATE.data["stats_day"] = stats, time.time(), day
    # Today's production can only go up during a day. After sunset the cloud
    # reports the inverter's "energy today" as 0, which must not wipe the total.
    prev = STATE.data.get("snapshot") or {}
    prev_today = ((prev.get("today") or {}).get("produced") or 0.0) if prev.get("day") == day else 0.0
    stats_today = sum((s.get("todayEnergy") or 0) for s in stats.values())         if stats and time.time() - STATE.data.get("stats_at", 0) < 3600 and STATE.data.get("stats_day") == day else 0.0
    solar_today = max(solar_today, prev_today, stats_today)

    # --- meter
    meter = None
    if dev.get("meter"):
        try:
            m = CLIENT.get("api/v2/data/device/ezInverter/realTime/%s" % dev["meter"])
            meter = {
                "grid": GRID_SIGN * f(m.get("p"), 0),
                "voltage": f(m.get("v1")), "current": f(m.get("c1")),
                "frequency": f(m.get("f")), "pf": f(m.get("pf")),
                "import_total": f(m.get("iE")), "export_total": f(m.get("eE")),
            }
            if GRID_SIGN == -1:
                meter["import_total"], meter["export_total"] = meter["export_total"], meter["import_total"]
        except Offline:
            pass

    # --- new day / month bookkeeping
    if STATE.data["day"] != day:
        STATE.data["day"], STATE.data["samples"], STATE.data["day_base"] = day, [], None
    if meter and meter["import_total"] is not None:
        if not STATE.data.get("day_base"):
            STATE.data["day_base"] = {"iE": meter["import_total"], "eE": meter["export_total"] or 0,
                                      "since": hhmm}
        mb = STATE.data.get("month_base")
        if not mb or mb.get("month") != month:
            STATE.data["month_base"] = {"month": month, "iE": meter["import_total"],
                                        "eE": meter["export_total"] or 0, "since": day}

    grid = meter["grid"] if meter else None
    home = max(0.0, solar + grid) if grid is not None else None
    samples = STATE.data["samples"]
    samples.append([hhmm, round(solar, 1), None if home is None else round(home, 1),
                    None if grid is None else round(grid, 1)])

    # --- today's energy
    imported = exported = None
    base = STATE.data.get("day_base")
    if meter and base:
        imported = max(0.0, meter["import_total"] - base["iE"])
        exported = max(0.0, (meter["export_total"] or 0) - base["eE"])
    consumed = solar_today + imported - exported if imported is not None else None

    # --- footer
    month_solar = sum((s.get("monthEnergy") or 0) for s in stats.values()) if stats else None
    life_solar = sum((s.get("lifetimeEnergy") or 0) for s in stats.values()) if stats else None
    footer = []
    if month_solar is not None:
        note = ""
        mb = STATE.data.get("month_base")
        if meter and mb:
            bought = meter["import_total"] - mb["iE"]
            note = "%.0f kWh from grid%s" % (bought, "" if mb["since"].endswith("-01") else
                                            " since " + mb["since"][5:].replace("-", "/"))
        footer.append({"k": "Solar this month", "v": month_solar, "note": note})
    if life_solar is not None:
        footer.append({"k": "Solar lifetime", "v": life_solar, "note": ""})
    if meter and meter["import_total"] is not None:
        footer.append({"k": "Meter: bought total", "v": meter["import_total"],
                       "note": "%.1f kWh sent" % (meter["export_total"] or 0)})

    STATE.data["snapshot"] = {
        "mode": "meter" if dev.get("meter") else "inverter",
        "day": day,
        "capacity": sum(i["capacity"] for i in dev["inverters"]) or 800,
        "now": {"time": hhmm, "solar": solar, "home": home, "grid": grid},
        "inverter_online": inv_online,
        "channels": channels,
        "meter": meter,
        "curve": {"time": [s[0] for s in samples], "solar": [s[1] for s in samples],
                  "home": [s[2] for s in samples], "grid": [s[3] for s in samples]},
        "today": {"produced": solar_today, "consumed": consumed,
                  "imported": imported, "exported": exported},
        # grid kWh today only count from the first reading of the day
        "today_since": base["since"] if base and base["since"] > "00:15" else None,
        "footer": footer,
        "fetched_at": n.isoformat(),
    }
    STATE.data["error"] = None
    STATE.save()
    HISTORY.update(day, STATE.data["snapshot"], samples)
    log("solar %.0fW  home %sW  grid %sW" % (solar, "-" if home is None else "%.0f" % home,
                                              "-" if grid is None else "%.0f" % grid))


def poller():
    backoff = POLL_SECONDS
    while True:
        try:
            poll_once()
            backoff = POLL_SECONDS
            delay = POLL_SECONDS
        except ApiError as e:
            STATE.data["error"] = str(e)
            log("Error:", e)
            if "Login refused" in str(e):
                delay = 3600  # don't hammer the login with a wrong password
            else:
                delay = backoff
                backoff = min(backoff * 2, 1800)
                STATE.data["devices"] = None  # re-discover next time
        except Exception as e:
            STATE.data["error"] = "Unexpected error: %s" % e
            traceback.print_exc()
            delay = 600
        STATE.data["next_poll"] = (now() + timedelta(seconds=delay)).isoformat()
        time.sleep(delay)


# ---------------------------------------------------------------- demo data

def demo_snapshot():
    """Realistic fake day so the dashboard can be tried without logging in."""
    n = now()
    if os.environ.get("DEMO_AT"):  # e.g. "13:20", for screenshots
        hh, mm = os.environ["DEMO_AT"].split(":")
        n = n.replace(hour=int(hh), minute=int(mm))
    times, solar, home, grid = [], [], [], []
    e_prod = e_imp = 0.0
    t = n.replace(hour=0, minute=0, second=0, microsecond=0)
    rnd = random.Random(n.strftime("%Y%m%d"))
    while t <= n:
        h = t.hour + t.minute / 60
        sun = max(0.0, math.sin(math.pi * (h - 7.5) / 9.5)) if 7.5 <= h <= 17 else 0.0
        p = round(560 * sun * (0.8 + 0.2 * rnd.random()), 1)
        c = 170 + 60 * rnd.random() + (900 * rnd.random() if 7 <= h < 8 or 18 <= h < 20 else 0) \
            + (1400 if 12 <= h < 13 else 0)
        c = round(c, 1)
        if p > c:  # zero export: inverter throttles down to what the house uses
            p = c
        g = round(c - p, 1)
        times.append(t.strftime("%H:%M")); solar.append(p); home.append(c); grid.append(g)
        e_prod += p * 3 / 60 / 1000
        e_imp += g * 3 / 60 / 1000
        t += timedelta(minutes=3)
    return {
        "mode": "meter", "day": n.strftime("%Y-%m-%d"), "capacity": 600,
        "now": {"time": times[-1], "solar": solar[-1], "home": home[-1], "grid": grid[-1]},
        "inverter_online": solar[-1] > 0,
        "channels": [round(solar[-1] * 0.82, 1), round(solar[-1] * 0.18, 1)],
        "meter": {"grid": grid[-1], "voltage": 121.9, "current": 2.2, "frequency": 60.0,
                  "pf": 0.4, "import_total": 82.7, "export_total": 0.04},
        "curve": {"time": times, "solar": solar, "home": home, "grid": grid},
        "today": {"produced": e_prod, "consumed": e_prod + e_imp, "imported": e_imp, "exported": 0.0},
        "today_since": None,
        "footer": [
            {"k": "Solar this month", "v": 14.2, "note": "61 kWh from grid"},
            {"k": "Solar lifetime", "v": 38.6, "note": ""},
            {"k": "Meter: bought total", "v": 82.7, "note": "0.0 kWh sent"},
        ],
        "fetched_at": now().isoformat(),
    }


# ---------------------------------------------------------------- login storage + setup page

_poller_started = threading.Lock()


def load_saved_login():
    try:
        with open(CRED_FILE, "r", encoding="utf-8") as fh:
            c = json.load(fh)
        return c.get("username", ""), c.get("password", "")
    except FileNotFoundError:
        return "", ""
    except Exception as e:
        log("Could not read saved login:", e)
        return "", ""


def save_login(username, password):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CRED_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # owner-only file
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"username": username, "password": password}, fh)
    os.replace(tmp, CRED_FILE)


def has_login():
    return bool(CLIENT.username and CLIENT.password)


def start_poller():
    if _poller_started.acquire(blocking=False):
        threading.Thread(target=poller, daemon=True).start()


SETUP_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Solar setup</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#0f0f0e;color:#f0efec;font:18px "Segoe UI",Roboto,Arial,sans-serif}
form,.box{background:#1a1a19;border-radius:16px;padding:32px 36px;width:min(420px,90vw)}
h1{font-size:24px;margin:0 0 6px}p{color:#c3c2b7;font-size:15px;line-height:1.45;margin:0 0 18px}
label{display:block;font-size:14px;color:#c3c2b7;margin:14px 0 6px}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #3a3a37;
background:#0f0f0e;color:#f0efec;font-size:17px}
button{margin-top:22px;width:100%;padding:13px;border:0;border-radius:10px;background:#3987e5;
color:#fff;font-size:17px;font-weight:600;cursor:pointer}.err{color:#e66767;margin-top:14px}</style>
</head><body>{BODY}</body></html>"""

SETUP_FORM = """<form method="post" action="/setup"><h1>Connect to APsystems</h1>
<p>Log in once with your AP EasyPower app account. The login is stored only on this server,
in a file that only the dashboard can read.</p>
<label for="u">Account name (not your e-mail)</label><input id="u" name="username" autocomplete="username" required>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Save and connect</button>%s</form>"""

SETUP_DONE = """<div class="box"><h1>%s</h1><p>%s</p><p><a style="color:#3987e5" href="/">Open the dashboard</a></p></div>"""


def html_escape(t):
    return (t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


# ---------------------------------------------------------------- web server

def demo_history():
    """Two months of made-up days for DEMO mode."""
    rnd = random.Random(42)
    days = {}
    today = now().date()
    for i in range(60, 0, -1):
        d = today - timedelta(days=i)
        sunny = max(0.15, min(1.0, rnd.gauss(0.65, 0.25)))
        prod = round(2.6 * sunny, 2)
        cons = round(6.5 + rnd.random() * 3, 2)
        curve = []
        for q in range(96):
            h = q / 4
            sun = max(0.0, math.sin(math.pi * (h - 7.5) / 9.5)) if 7.5 <= h <= 17 else 0.0
            p = round(min(560 * sun * sunny * (0.85 + 0.15 * rnd.random()), 600), 1)
            c = round(180 + 80 * rnd.random() + (700 if 18 <= h < 20 else 0), 1)
            p = min(p, c)
            curve.append(["%02d:%02d" % divmod(q * 15, 60), p, c, round(c - p, 1)])
        peak = max(curve, key=lambda r: r[1])
        days[d.isoformat()] = {"produced": prod, "consumed": cons, "imported": round(cons - prod, 2),
                               "exported": 0.0, "peak": peak[1], "peak_time": peak[0], "partial": False,
                               "curve": curve}
    return days


_DEMO_HISTORY = None


def history_payload():
    global _DEMO_HISTORY
    if DEMO:
        if _DEMO_HISTORY is None:
            _DEMO_HISTORY = demo_history()
        days = [dict({k: v for k, v in e.items() if k != "curve"}, date=d) for d, e in sorted(_DEMO_HISTORY.items())]
        snap = demo_snapshot()
        c = snap["curve"]
        rows = [list(r) for r in zip(c["time"], c["solar"], c["home"], c["grid"])]
        days.append(dict({k: v for k, v in summarize_day(snap, rows).items() if k != "curve"}, date=snap["day"]))
    else:
        days = HISTORY.summary()
    stats = STATE.data.get("stats") or {}
    lifetime = sum((s.get("lifetimeEnergy") or 0) for s in stats.values()) if stats else None
    return {"days": days, "price": PRICE, "currency": CURRENCY,
            "lifetime_solar": 38.6 if DEMO else lifetime, "today": now().strftime("%Y-%m-%d")}


def history_day(date):
    if DEMO:
        if _DEMO_HISTORY is None:
            history_payload()
        if date == now().strftime("%Y-%m-%d"):
            snap = demo_snapshot()
            rows = list(zip(snap["curve"]["time"], snap["curve"]["solar"], snap["curve"]["home"], snap["curve"]["grid"]))
            return dict(summarize_day(snap, [list(r) for r in rows]), date=date)
        e = _DEMO_HISTORY.get(date)
        return dict(e, date=date) if e else None
    return HISTORY.day(date)


def payload():
    if DEMO:
        snap, nxt, err = demo_snapshot(), (now() + timedelta(seconds=POLL_SECONDS)).isoformat(), None
    else:
        snap, nxt, err = STATE.data.get("snapshot"), STATE.data.get("next_poll"), STATE.data.get("error")
    if snap and snap.get("day") != now().strftime("%Y-%m-%d"):
        snap = dict(snap)
        snap["stale_day"] = True
    return {"title": TITLE, "demo": DEMO, "lat": LATITUDE, "lon": LONGITUDE, "needs_setup": not DEMO and not has_login(),
            "snapshot": snap, "next_poll": nxt, "error": err,
            "poll_seconds": POLL_SECONDS, "server_time": now().isoformat()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/history.csv":
            rows = ["date,produced_kwh,home_used_kwh,from_grid_kwh,to_grid_kwh,peak_w,peak_time,partial_day"]
            for e in history_payload()["days"]:
                rows.append(",".join("" if v is None else (("%.3f" % v) if isinstance(v, float) else str(v)) for v in (
                    e["date"], e.get("produced"), e.get("consumed"), e.get("imported"), e.get("exported"),
                    e.get("peak"), e.get("peak_time"), e.get("partial"))))
            body = ("\r\n".join(rows) + "\r\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="solar-history.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/history":
            self.send(200, json.dumps(history_payload()).encode(), "application/json")
        elif path == "/api/history/day":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            d = history_day((q.get("date") or [""])[0])
            self.send(200 if d else 404, json.dumps(d).encode(), "application/json")
        elif path == "/api/data":
            self.send(200, json.dumps(payload()).encode(), "application/json")
        elif path == "/health":
            self.send(200, b"ok", "text/plain")
        elif path == "/setup":
            if has_login():
                body = SETUP_DONE % ("Already connected", "The login is saved. To change it, delete "
                                     "credentials.json in the app's data folder and restart the app.")
            else:
                body = SETUP_FORM % ""
            self.send(200, SETUP_PAGE.replace("{BODY}", body).encode(), "text/html; charset=utf-8")
        elif path in ("/", "/index.html"):
            with open(os.path.join(STATIC_DIR, "index.html"), "rb") as fh:
                self.send(200, fh.read(), "text/html; charset=utf-8")
        else:
            self.send(404, b"not found", "text/plain")

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/setup" or DEMO:
            return self.send(404, b"not found", "text/plain")
        if has_login():
            return self.send(403, b"already set up", "text/plain")
        length = min(int(self.headers.get("Content-Length") or 0), 4096)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        username = (form.get("username") or [""])[0].strip()
        password = (form.get("password") or [""])[0]
        test = Client(username, password)
        try:
            test.login()
        except Exception as e:
            text = "Wrong account name or password." if "Login refused" in str(e) else str(e)
            msg = '<p class="err">%s</p>' % html_escape(text)
            return self.send(200, SETUP_PAGE.replace("{BODY}", SETUP_FORM % msg).encode(), "text/html; charset=utf-8")
        save_login(username, password)
        CLIENT.username, CLIENT.password = username, password
        CLIENT.token, CLIENT.user_id = test.token, test.user_id
        STATE.data["error"] = None
        log("Login saved via setup page")
        start_poller()
        body = SETUP_DONE % ("Connected", "Your login is saved. The first readings appear within a minute.")
        self.send(200, SETUP_PAGE.replace("{BODY}", body).encode(), "text/html; charset=utf-8")


def main():
    if not DEMO and (not USERNAME or not PASSWORD):
        saved_user, saved_pass = load_saved_login()
        if saved_user and saved_pass:
            CLIENT.username, CLIENT.password = saved_user, saved_pass
            log("Using login saved by the setup page")
    if DEMO:
        log("DEMO mode - generated data, no APsystems login")
    elif not has_login():
        STATE.data["error"] = "Not connected yet - open /setup to log in"
        log("No login yet: open http://<this-server>:<port>/setup to connect")
    else:
        try:
            _crypto()
        except ImportError:
            raise SystemExit("The 'cryptography' package is missing: pip install cryptography")
        start_poller()
    log("Dashboard on http://0.0.0.0:%d" % PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
