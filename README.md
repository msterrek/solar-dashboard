# ☀️ Solar Dashboard for APsystems EZ1 + APmeter

A good-looking, touch-friendly, full-screen dashboard for the **APsystems EZ1**
plug-in microinverter and the **APsystems APmeter** (zero-export meter).
It was made for the **Amazon Echo Show** (there is no APsystems Alexa app), but
it works in any browser: a tablet on the wall, a spare phone, your PC.

![Live view](docs/screenshots/live.png)

* No Home Assistant needed.
* No local mode needed: it reads the same **APsystems cloud** the AP EasyPower
  phone app uses, so it works wherever the app works.
* Runs as one small Docker container (ZimaOS, CasaOS, Synology, Raspberry Pi, any PC).
* Nothing is changed on your inverter or meter; it only reads.

*(Screenshots use the built-in demo data.)*

## What you see

### Live
Animated energy flow between **Solar → Home ← Grid**: the dots flow faster and
the lines get thicker as more power moves. Rings show how much of the inverter's
maximum is in use and how much of your home runs on sun right now. Next to it: a
sun arc with sunrise, sunset and daylight left, today's production with a mini
curve, and how much of today's energy came from your panels.

### Today
Produced, used, bought, sent and peak power for today, plus a large smooth power
chart. Touch or drag across it to read solar, home and grid at any minute. A bar
shows the solar / grid mix.

![Today view](docs/screenshots/today.png)

### History
Every day the dashboard records is kept: total solar, average per day, best day,
how much of your home ran on solar, and an estimated saving. Bar chart for 30
days, 90 days or by month. Tap any bar to see that day (or month) in detail,
including its power curve.

![History view](docs/screenshots/history.png)

### Details
Grid voltage and frequency gauges (120 V/60 Hz and 230 V/50 Hz grids), power per
panel input with a hint when one is much lower (shade, angle, loose connector),
grid current and power factor, and solar and meter totals.

![Details view](docs/screenshots/details.png)

### Made for an always-on screen
Swipe between views; it goes back to **Live** after 90 seconds, dims at night
(22:00 – 06:00) and shifts a few pixels every few minutes against burn-in. You
can open a view directly with `#live`, `#today`, `#history` or `#details` at the
end of the address.

Without an APmeter it still works: you get the solar side and history, and the
home/grid parts show "needs APmeter".

## Does it work for my system?

Yes, it is not tied to one person's devices. After you log in, it asks the
APsystems cloud which devices are on **your** account and picks them up
automatically:

* **Inverters:** EZ1 series (EZ1-M, EZ1-LV, EZ1-SM …) in the AP EasyPower app. Several are added together.
* **Meter (optional):** APsystems APmeter ("SEM" meter) on the same account.
* **Not supported:** systems that only use the older EMA app (DS3, QS1, …) and
  are not visible in AP EasyPower.

## Install

You need your **AP EasyPower account name** (the user name in the app, not your
e-mail) and password. You type them once on the dashboard's own setup page; they
are stored only on your server (`/data/credentials.json`), never in a file you share.

### ZimaOS / CasaOS (easiest)

1. App Store → **Custom Install** → **Import** → paste [`zimaos-install.yml`](zimaos-install.yml).
2. Change `TZ`, `LATITUDE` and `LONGITUDE` to your area (only used for the clock and the sun arc).
3. Install, then open `http://<your-server>:8095/setup` and log in.
4. Open `http://<your-server>:8095` on the Echo Show (see below).

**Updates:** restart the app. It downloads the newest version from this
repository each time it starts (and keeps the last copy if GitHub can't be reached).

### Any Docker host

```sh
git clone https://github.com/msterrek/solar-dashboard.git
cd solar-dashboard
docker compose up -d --build
```

Then open `http://<your-server>:8095/setup`. Settings are in [`docker-compose.yml`](docker-compose.yml).
Update with `git pull && docker compose up -d --build`.

### Without Docker

Python 3.9+ and `pip install cryptography tzdata`, then:

```sh
python app/server.py          # open http://localhost:8080/setup
```

### Try it with fake data

Set `DEMO=1` (no login needed) to see all four views filled with sample data.

## On the Echo Show

1. Say "Alexa, open Silk" (or "open browser").
2. Go to `http://<your-server>:8095`.
3. Bookmark it. The page is built for 1280 × 800 (Echo Show 10) and scales to other screens.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `TZ` | `America/Denver` | Your time zone |
| `LATITUDE` / `LONGITUDE` | `39.7` / `-105.0` | Rough location for sunrise/sunset |
| `POLL_SECONDS` | `180` | How often to read the cloud (minimum 60) |
| `GRID_SIGN` | `1` | Set `-1` if "buying" and "sending" look swapped |
| `ELECTRICITY_PRICE` | `0.15` | Price per kWh, for the savings estimate |
| `CURRENCY` | `$` | Currency sign for savings |
| `DASHBOARD_TITLE` | `Solar` | Name at the top |
| `DEMO` | `0` | `1` = fake data |
| `APS_USERNAME` / `APS_PASSWORD` | – | Optional; instead of the setup page |

## How it works

* `app/server.py`: a small Python server (standard library + `cryptography`).
  It logs in like the app, reads the inverter and meter every few minutes, builds
  today's curve, keeps daily history in `/data/history.json`, and serves the page
  and a JSON API (`/api/data`, `/api/history`).
* `app/static/index.html`: the dashboard, one file, no external libraries and no
  internet requests from the screen.

Notes:

* The cloud updates every few minutes, so this is not second-by-second.
* Today's curve and the history start when you first run the dashboard; earlier
  days are not filled in. "Home used" counts from the first full day.

## Disclaimer

This is an unofficial hobby project, not made by or affiliated with APsystems.
The login method was taken from the open-source Home Assistant integration
[apsystems-easypower-ha](https://github.com/Meyblaubaer/apsystems-easypower-ha),
which reverse-engineered the AP EasyPower app. If APsystems changes their app or
cloud, it may stop working until it is updated.

MIT licensed.
