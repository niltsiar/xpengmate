# XpengMate

> This repository is a modified copy of [XpengMate](https://github.com/xpengtoolkit/xpengmate), maintained for personal use.
> It is not the original XpengMate or TeslaMate.

**A self-hosted data logger and history browser for an XPENG — a rebranded,
XPENG-native fork of [TeslaMate](https://github.com/teslamate-org/teslamate).**

XpengMate keeps everything that makes TeslaMate useful — its database schema,
web app, MQTT/Home Assistant integration and Grafana dashboards — and replaces
the Tesla data path with an XPENG one:

* a **live engine** (Python) reads the
  [xpengtoolkit](https://github.com/xpengtoolkit/xpengtoolkit) Home Assistant
  integration, through its Tesla-compatible provider (0.6.16+) or its entities,
  and serves TeslaMate over Tesla's own "fleet provider" API;
* an optional **history import** pulls drives, charging sessions, states and GPS
  positions from [EVConduit](https://evconduit.com) — by API key for a normal
  account, or from its database for an operator;
* **XPENG GDPR export files** (rolling 30-day zips) can be uploaded in the app,
  merged, deduplicated and enriched into the history, so an owner with no
  EVConduit account still gets historical drives and charging sessions.

Nothing about the car is invented: a field XPENG does not report is stored as
`NULL`, not as zero, and the UI says so.

![XpengMate Home dashboard](docs/screenshots/grafana-home.png)

## What you get

* **Live logging** from the car: positions, state (online/asleep/offline),
  battery/range, charging sessions and drive summaries, at the cadence the
  XPENG platform exposes (MQTT telemetry through the provider).
* **Historical import** of drives, charges, GPS traces and states (EVConduit),
  or of drives/charges/tyres/states from XPENG's export zips.
* **Drive energy from the best source available**: measured from an export,
  else from the SoC drop and the usable capacity, else from the range drop (see
  [Energy sources](#energy-sources)).
* **TeslaMate's dashboards**, rebranded and 24 provisioned: Overview, Drives,
  Drive Stats, Charges, Charging Stats, Battery Health, Efficiency, Locations,
  Mileage, States, Timeline, Database Information and the reports folders.
* **A settings page** at `/xpengmate` in the app for the live source,
  history credentials/sync and export
  uploads — no SSH required for day-to-day changes.
* **Home Assistant integration** via MQTT (same topics as TeslaMate) plus a
  branded app UI, logo and Grafana theme.
* **EVConduit-optional**: the stack works with live data + export files alone;
  EVConduit just adds historical GPS/backfill.

## How it fits together

```
    xpengtoolkit integration                    EVConduit (API key or DB)
              |                                          |
              v                                          v
   engine :8201  (Tesla provider API)        history :8100 (import + freshness)
   - provider relay (recommended)             - EVConduit API/Postgres import
   - or HA entity websocket                   - XPENG export-zip import
                                              - derived-column backfill
              |                                          |
              +------------------+-----------------------+
                                 v
                 xpengmate app :4100  (TeslaMate Phoenix app)
                                 |
                 +---------------+----------------+
                 v                                v
          Grafana :3003                   MQTT -> Home Assistant
```

Deeper detail — provider contract, the one schema concession, the live-source
alternatives — is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quick start

```bash
git clone https://github.com/niltsiar/xpengmate
cd xpengmate
cp .env.example .env
chmod 600 .env
# fill in ENCRYPTION_KEY (openssl rand -hex 32), DATABASE_PASS,
# GRAFANA_DATABASE_PASS, GRAFANA_ADMIN_PASSWORD, GRAFANA_RENDERER_TOKEN,
# XPENG_PROVIDER_TOKEN (openssl rand -hex 24),
# RELEASE_COOKIE (openssl rand -hex 24), XPENG_VIN,
# XPENG_PROVIDER_UPSTREAM_URL and XPENG_PROVIDER_UPSTREAM_TOKEN
mkdir -p data/engine

DOCKER_BUILDKIT=1 docker-compose build     # BuildKit is required (COPY --chmod)
docker-compose up -d
docker-compose ps
```

Open `http://<host>:4100`, sign in, and the car appears once a live source or an
import has written data.

| Port | Service |
|---|---|
| 4100 | XpengMate web app (sign-in, `/xpengmate` settings, dashboards in Grafana) |
| 3003 | Grafana (admin password from `.env`) |
| 8201 | Engine's Tesla-compatible provider API (loopback; the app talks to it) |
| 8100 | History service (loopback; import, sync, freshness, export uploads) |

```bash
curl http://localhost:8201/healthz     # engine: {"ok": true, ...}
curl -I http://localhost:4100/         # app
./scripts/smoke-test.sh                # assertions for engine, app, history, Grafana
```

## Live data: two ways

XPENG allows **one live session per account**. The xpengtoolkit integration in
Home Assistant holds it, and XpengMate reads the integration.

| Source | How | When to use |
|---|---|---|
| `provider` *(recommended)* | The xpengtoolkit 0.6.16+ integration's own Tesla-compatible provider is enabled in Home Assistant (port 8200); XpengMate relays it, swapping in the provider token. | You already run the xpengtoolkit integration and want one owner of the XPENG session. |
| `ha` | The engine subscribes to `state_changed` over Home Assistant's websocket and reconstructs the telemetry tree from the integration's entities. Charges need the sensor `sensor.<prefix>_charge_session_energy`. | Fallback when the provider option is not enabled. |

```yaml
# provider relay (recommended)
XPENG_SOURCE=provider
XPENG_PROVIDER_UPSTREAM_URL=http://<ha-host>:8200
XPENG_PROVIDER_UPSTREAM_TOKEN=<provider token>

# or HA entity websocket
XPENG_SOURCE=ha
XPENG_HA_URL=http://<ha-host>:8123
XPENG_HA_TOKEN=<long-lived read-only token>
XPENG_HA_ENTITY_PREFIX=xpeng_123456
```

With the `ha` source, a drive or a charge whose newest data is older than 10
minutes is reported as offline, and TeslaMate ends the drive 15 minutes after its
last data. A shorter gap, such as a restart of Home Assistant, ends neither. When
Home Assistant refuses the token, each reader of the engine sends it only once
per start.

The relay forwards TeslaMate's read routes and the streaming websocket to the
integration's provider, answers the token endpoint locally, and adds three
pieces of XPENG-specific enrichment:

* the **outside temperature** comes from a Home Assistant sensor when configured;
* the `XOS` firmware prefix is stripped so version changes are recorded once
  (not as fake updates);
* **charge telemetry is made insertable**: TeslaMate stores `charger_power`,
  `charger_voltage`, `charger_actual_current` and the phase/current fields as
  integers and rejects fractional JSON with "is invalid", which used to throw
  away every sample of a live charge (the session finished as
  `Charging / Stopped / 0.00 kWh`). The relay rounds them to whole numbers (a
  missing value stays missing) before forwarding, so charge curves and session
  energy record again;
* a **parked car is reported as asleep**: the provider keeps saying "online" and
  its own threshold is two hours, so the relay watches the integration's
  `sensor.<prefix>_polling_status` (`Active` = awake, `Silent` or `Escalated` =
  parked and quiet) and returns the Tesla "vehicle unavailable" response while asleep,
  which is what makes TeslaMate enter its normal sleep/suspend behaviour.
  The relay also reads the integration's odometer and battery: a drive can hold
  XPENG's single telemetry session, which leaves `polling_status`
  `Silent`/`Parked` through the whole drive while the passive cloud polls still
  move those entities — a moving odometer or a battery step therefore wakes the
  logger for the next 45 minutes instead of losing the drive.
  Configure with `XPENG_SLEEP_STATUS_URL`, `XPENG_SLEEP_STATUS_TOKEN` and
  `XPENG_SLEEP_STATUS_ENTITY`; without it the fallback is
  `XPENG_ASLEEP_AFTER` seconds of telemetry silence (default 900), as it is after
  10 minutes without an answer from Home Assistant. The status
  URL/token must point at the **same Home Assistant as the provider** — if it
  points at another host, that host's "Silent" can put the logger to sleep while
  the real provider still has fresh data (the engine logs a warning when the
  hosts differ).

## Settings in the app

`/xpengmate` is the configuration page; changes are applied by restarting the
engine (a few seconds).

* **Live source** - pick provider/HA, enter the provider URL and token,
  and use "Test source" before saving. A new URL needs its token
  again: a stored token goes only to the address it was stored for.
* **History from EVConduit** — configure the source, "Sync now", and read data
  age: per-table row counts, newest row per table and the lag to the EVConduit
  source. See the credential table below.
* **XPENG data export files** — upload up to 12 zips at once (normal multipart
  form, with feedback listing the selected files); the result reports new
  files, duplicates, added/extended/covered drives and charges, and explains
  when nothing new was needed.

## History from EVConduit

The history service imports drives, charging sessions, GPS positions, tyre
pressures and states, and reports how stale the source is. Two credential sets:

| Who you are | What to enter | What you get |
|---|---|---|
| **Normal EVConduit account** | API base URL + your **EVConduit API key** (profile page) | the full history through the versioned, cursor-paged `/api/v1/xpeng` API: trips, charging sessions, GPS positions, tyre pressures, charge curves and online/asleep spans. This is the recommended mode. |
| **Self-hosting EVConduit** | the EVConduit **Supabase URL + service-role key** | the complete history; operator credential that bypasses RLS — treat as a password, rotate/scope it |
| **No EVConduit** | leave unconfigured | live logging plus XPENG export-file imports; no historical GPS before live logging began |

* Every imported row is tracked in `xpengmate_import` under its start time, so a
  re-run adds what is new and keeps the rest, also a charge cost that you typed.
  An imported row changes only when the source gives it another start or end. A record
  that repeats a drive, charge or state from the live logger or from an export is
  not imported. When an older sync imported such a copy, the next sync deletes the
  copy and moves a cost that you typed to the other row. An imported row that you
  deleted does not come back.
* A sync writes everything in one transaction. When the source or the database
  fails, the history stays as it was.
* Positions are only real GPS points from the owner's logger; XPENG sends no
  elevation, so the app adds the elevation of the terrain.
* Daily sync: `ops/xpengmate-history.cron` (a systemd timer sits beside it) POSTs
  to the history service, which has no schedule of its own. Any export zip in
  the upload directory that has not been imported yet is imported during that
  sync too, so its online/asleep spans, tyre pressures and SoC/odometer/range
  enrichment are applied even when EVConduit already covers the drives and
  charges.
* One history service serves one car, the car of its VIN. It deletes the
  `xpengmate_battery` rows of other cars (see [Energy sources](#energy-sources)).
* When you remove the history service, its `xpengmate_battery` row stays, and
  TeslaMate then never recalculates `cars.efficiency` for that car. Delete the
  row:

  ```bash
  docker-compose exec database psql -U xpengmate xpengmate -c "DELETE FROM xpengmate_battery;"
  ```

## Importing XPENG data exports

![XPENG export import](docs/screenshots/export-import.png)

XPENG's GDPR exports are rolling 30-day windows, so "upload a handful" is the
normal workflow. The app parses the three 1 Hz datasets and merges windows:

* drives (speed-integrated distance, odometer, SoC bounds, peak power), charging
  sessions (energy at the wall and into the pack, SoC/range bounds), hourly tyre
  pressures and online/asleep spans;
* two records that overlap → the longer wins; two halves cut at a window edge →
  stitched with distance/energy summed; nothing is double counted;
* records already covered by richer sources (live logger/EVConduit) are skipped;
* export SoC/odometer/range and the pack power of drive positions are joined
  onto existing GPS positions, and each drive gets the energy it used and
  recovered (pack voltage x current), the SoC at its start and end, and the
  share of its duration that the export covers. A drive gets measured energy
  only when the export covers at least 90% of it;
* files are remembered by content hash, so re-uploading inserts nothing twice;
  the zip is still read and enriched again;
* each imported file stores the version of the energy rules it was enriched
  with. A zip imported under older rules is enriched again once, by the next
  sync or upload, so its drives get the stored SoC and coverage. This applies
  only to zips in the upload directory (`HISTORY_EXPORT_DIR`). A zip imported
  with `export_import.py` from another directory is not enriched again; import
  it again to enrich it.

Deliberately **not** imported: positions. The export has no coordinates, and the
importer will not invent them. A zero-row result is normal when the windows are
already covered — the card says so.

## Requesting the XPENG export from the settings page

The *Request from XPENG* section of the export card on `/xpengmate` asks
XPENG for the 30-day data export itself. Enter the XPENG account email and
password and click the button. The `dataact` service logs in to the XPENG Data
Act portal, requests the export, waits until it is ready, downloads the zip and
uploads it through the import path above. The section shows the current step.

Requirements:

* The car owner's XPENG account. Other accounts do not see the car.
* The slider solver image (`ghcr.io/xpengtoolkit/xpeng-slider-solver`), which
  the compose profile starts beside `dataact`.
* HTTPS in front of the app, for example a reverse proxy that sets
  `X-Forwarded-Proto`. The form appears only when you open the page over
  HTTPS, so the password never crosses the network in clear. Over plain HTTP
  the page shows "Open this page over HTTPS to request the export."

Enable it in `.env`, then start the stack with `COMPOSE_PROFILES=dataact` or
`docker compose --profile dataact up -d`:

```
XPENGMATE_DATAACT_TOKEN=...            # openssl rand -hex 32
XPENGMATE_HISTORY_UPLOAD_TOKEN=...     # openssl rand -hex 32
SOLVER_TOKEN=...                       # openssl rand -hex 32
XPENGMATE_DATAACT_URL=http://dataact:8300
```

Without `XPENGMATE_DATAACT_URL` the section is hidden.

* The service never stores the password, the session or the download link.
  It also keeps them out of its logs.
* After a failed login the service refuses a new request for 15 minutes.
* If the upload to history fails, the service keeps the zip. For example,
  the card says "history is still busy; the zip is kept". The next request
  uploads that zip first, before any login and even during the 15-minute
  cooldown. The form still asks for the password, but no login happens.
  A zip that history cannot use, because it is damaged or of another car, is
  deleted, and the card gives the reason.

## Filling TeslaMate's derived columns

`history/backfill_teslamate.py` (run inside the history container) completes the
columns TeslaMate normally derives live: drive/charge rated ranges (from the
exports, positions or SoC), `charger_phases` so AC/DC is not "everything DC",
the rated range of each charge sample, copied from its ideal range (Battery
Health takes the maximum range at 100% SoC from them), `cars.efficiency`
(only when the history service has a usable capacity; see [Energy sources](#energy-sources)),
`positions.drive_id`, and start/end/charge addresses via Nominatim (cached, 1
req/s, `--no-geocode` to skip; `NOMINATIM_API_HOST` in `.env` names your own
server). It reads every uploaded zip and is idempotent:

```bash
docker exec xpengmate_history_1 python backfill_teslamate.py
```

## Repairing drive gaps

The live data can start minutes into a drive, so the logger can miss its first
kilometres or a whole short drive. With `XPENG_HA_URL`, `XPENG_HA_TOKEN`,
`XPENG_ODOMETER_ENTITY` (e.g. `sensor.xpeng_123456_odometer`) and
`XPENG_LOCATION_ENTITY` (e.g. `device_tracker.xpeng_123456_location`) in `.env`,
the history service compares the odometer history of Home Assistant with the
recorded drives every 10 minutes and adds the missing kilometres. The optional
`XPENG_RANGE_ENTITY` and `XPENG_BATTERY_ENTITY` (e.g. `sensor.xpeng_123456_range`,
`sensor.xpeng_123456_battery`) give the repaired ends their range and battery
level.

When Home Assistant refuses the token, the service logs one error and does not
send it again until it restarts, because Home Assistant can ban the address.

## Charge prices from Home Assistant

A geofence has one fixed price per kWh. For a tariff that changes with the hour,
or for solar energy, the history service can take the price from a sensor of
Home Assistant instead. Set these in `.env`, with `XPENG_HA_URL` and
`XPENG_HA_TOKEN`:

- `XPENG_PRICE_ENTITY`: a sensor with the price of one kWh, in the currency of
  your costs, for example the price sensor of your electricity provider. It needs
  long-term statistics in Home Assistant (`state_class: measurement`).
- `XPENG_PRICE_GEOFENCE`: the name of the geofence where you charge at home. It
  needs a price per kWh.

See the new costs first. After you set the variables and before you restart the
service, this prints them and changes no cost:

```bash
docker compose run --rm history python charge_prices.py --dry-run
```

Within about two hours after a charge ends, its cost becomes the average price of
the sensor during the charge, times the energy, plus the session fee. The service
also does this for older charges, as far back as the statistics go. A charge
without statistics keeps the fixed price. The average is by time, so it is less
exact for a charge with long pauses.

A cost that you typed stays when it differs by more than 10% (and 0.02) from the
cost at the fixed price. The service finds the charges to price by that fixed
price, so keep the price of the geofence as it was when you turn this on. When you
correct the sensor and its statistics, the costs that came from it follow.

A plain tariff sensor counts your own solar energy at the price of the grid. If
you charge from solar, use a sensor that includes it, such as a template sensor:

```yaml
template:
  - sensor:
      - name: Car charge price
        unit_of_measurement: EUR/kWh
        state_class: measurement
        availability: >
          {{ is_number(states('sensor.car_charger_power')) and is_number(states('sensor.grid_power')) }}
        state: >
          {% set car = [states('sensor.car_charger_power') | float, 1] | max %}
          {% set grid = [states('sensor.grid_power') | float, 0] | max %}
          {% set share = [grid / car, 1] | min %}
          {{ (share * states('sensor.tariff') | float
              + (1 - share) * states('sensor.feed_in_tariff') | float) | round(5) }}
```

`sensor.grid_power` is positive when you buy energy.

## Outside temperature

The provider's own weather value is replaced by a Home Assistant sensor when
`.env` names one in `XPENG_OUTSIDE_TEMP_ENTITY`, with `XPENG_HA_URL` and
`XPENG_HA_TOKEN`. TeslaMate stores it per position, so drive/charge
temperature averages and the *Temperature – Driving Efficiency* panel follow
that sensor instead. No sensor configured → the provider's value is kept.

After a sync, the history service fills the outside temperature of imported
positions, drives and charges from the hourly statistics of Home Assistant. It
reads the sensor of `XPENG_OUTSIDE_TEMP_ENTITY` in `.env`, with `XPENG_HA_URL`
and `XPENG_HA_TOKEN`; without the three it fills nothing.

## Energy sources

The database view `xpengmate_drive_kwh` holds the net energy of each drive. For
each drive it takes the first source that exists:

| Source | Net drive energy | Needs |
|---|---|---|
| `measured` | pack voltage x current from an export: discharged minus regenerated | an uploaded export that covers at least 90% of the drive |
| `soc` | SoC drop x usable capacity | a usable capacity (set, or measured from the exports), and a SoC at the start and end of the drive |
| `range` | range drop x `cars.efficiency` | a range at the start and end of the drive, and an efficiency factor |

XPENG cars show Dynamic range by default. Dynamic range adapts to your recent
consumption, so it is not linear in the battery energy, and the range drop x
efficiency factor misreads the consumption. The WLTP, CLTC and NEDC range types
are linear, so the `range` source works with them. The `measured` and `soc`
sources do not depend on the range type.

**Per-drive consumption.** The view has two energy columns. `net_kwh` is the
energy of every drive, and the totals read it. `net_kwh_known` is NULL for a
`soc` drive with a SoC drop below 3%, because the integer SoC is too coarse for
one drive, and for a `range` drive with a range drop of 0. The per-drive
consumption of Drives, Trip, Timeline and the drive details reads
`net_kwh_known`, so those drives show no value.

**Coverage** is the share of the drive duration that the export covers. A drive
gets measured energy at a coverage of 90% or more. The energy of the drive time
outside the covered share is not counted. On the exports of one G6 that time
was less than 2 s per drive. The battery capacity of Battery Health uses only
measured drives with a coverage of 98% or more.

**Usable capacity.** Set the usable capacity of the pack when new, from its
specification, in the *Usable battery (kWh)* field of the history card on
`/xpengmate`, or as `XPENG_USABLE_BATTERY_KWH` in `.env`. There is no default:
the VIN does not tell the pack, and one model ships with packs of different
sizes. The field accepts a point or a comma as the decimal separator. It shows
the value the history service uses: the stored value, else
`XPENG_USABLE_BATTERY_KWH`. A save of the card stores the shown value, so a
later change of `XPENG_USABLE_BATTERY_KWH` applies only after you clear the
field. A blank field clears the stored value, and `XPENG_USABLE_BATTERY_KWH`
then applies when it is set. Without a setting, the history service uses the
capacity measured from the exports, once 10 drives with a measured capacity
exist: the "Usable (now)" of Battery Health, sum(net energy) x 100 / sum(SoC
drop) over the latest 100 of those drives. The history service keeps the
capacity in the table `xpengmate_battery` with the source `setting` or
`measured`, and deletes the row when it has neither. Battery Health shows only
a `setting` row as "Usable (new)". Without the row, the view has no `soc`
source, the history service does not write the efficiency factor or split the
charge energy, and a drive without an export gets its energy from the `range`
source, which Dynamic range makes wrong. The history service logs a warning
while no capacity applies.

A setting beats the measured capacity. When the measured capacity of 10 or more
drives differs from the setting by more than 5%, the history service logs a
warning with both values, once for each car and setting value. Keep the setting when it
is the usable capacity of your pack when new. A stored 87.5 kWh can come from
an old default. To use the measured capacity, clear the field of the history
card and remove `XPENG_USABLE_BATTERY_KWH` from `.env`.

**Efficiency factor.** While the history service has a usable capacity, it
owns `cars.efficiency`. It is the usable capacity divided by the median full
range. The full range of a position is its range x 100 / SoC. The median reads
the latest 5000 positions with a SoC of 15% or more and a range, and skips a
full range that is not between 100 and 1200 km. TeslaMate's own recalculation
then skips that car. Without a usable capacity, TeslaMate derives the factor
from the charges.

**Installs without the history service**, such as the Nix module, have no
`xpengmate_battery` row and no measured energy. The `range` source is the only
one there, and TeslaMate derives the efficiency factor. Battery Health then
takes "Usable (now)" from the charges.

## Dashboards

TeslaMate's dashboards, rebranded and extended:

* **24 provisioned dashboards** in folders `XpengMate`, `XpengMate Internal` and
  `XpengMate Reports`; the datasource display name is `XpengMate` while its uid
  deliberately stays `TeslaMate` so every panel reference keeps working.
* **Home** dashboard: the supplied XPENG line-up photo with the XpengMate
  wordmark, `XPENG · drives, charges, battery and GPS history` tagline and a
  *"A fork of TeslaMate"* credit, beside the dashboard list.
* **Energy** in kWh/100km: net = drive energy from `xpengmate_drive_kwh` /
  distance; gross = net x the charging-loss factor (the energy drawn from the
  charger per kWh added to the battery, so gross is at or above net). The
  Overview, Drives, Drive Stats, Statistics, Trip, Timeline, Charging Stats and
  Efficiency dashboards read the same drive energy. Their cost and consumption
  queries that walk the event stream use the drive energy for drives and the SoC
  drop for parked gaps.
* **Battery Health**: "Usable (new)" is the usable capacity setting, unless the
  *Custom Battery Capacity (kWh) when new* box holds a value above 0 (default
  0). A measured capacity is never "Usable (new)", so it stays empty until the
  setting or the box gives a value. Without any usable capacity in the history
  service and without that value, it is the median of charge energy added / SoC
  rise. "Usable (now)" is the discharge-side capacity: the measured drive energy
  per 100% SoC drop, over the latest 100 measured drives with a SoC drop of at
  least 5% and a coverage of at least 98%. One such drive is enough for a
  value. Without one, and only when the history service has no usable capacity,
  it is the charge energy added per 100% SoC rise over the latest 100 charges
  with a rise of at least 5%. With a usable capacity, the history service
  calculates the charge energy from the SoC rise, so the charges cannot give
  the capacity, and the panel shows no value until an uploaded export gives a
  measured drive. It does not use the range estimate of the car.
* **Vampire Drain** reads the parked energy as SoC drop x usable capacity. It
  falls back to range drop x efficiency factor when the history service has no
  usable capacity.
* **Charges** shows the AC/DC split from `charger_phases` (86 AC / 19 DC on the
  reference car). The EVConduit import writes the phase itself (AC = 1, DC =
  NULL) and every sync runs the derived-column backfill afterwards, so the split
  survives re-imports instead of degrading to "everything DC" and the **Locations** page groups drives by geocoded address
  (2 states, 12 cities, Sydney/Taree/Forster/Gold Coast…).
* The **Firmware** stat reads the latest `updates` version with the `XOS `
  prefix stripped (currently `5.9.5.8909`), so a source change cannot look like
  two updates for one firmware.

## Verification status

Measured on the reference car (XPENG G6 RWD):

| Check | Result |
|---|---|
| Engine provider contract (token, products, vehicle_data, websocket) | offline test suite passes |
| Live logging through the xpengtoolkit 0.6.16 provider relay | upstream healthy, stream connected, positions written |
| Parked-car sleep detection | relay reports `asleep` from `polling_status: silent`; TeslaMate logs `Start / :asleep`, state row written; wakes on `Active` or on odometer/battery movement (the passive cloud polls that continue through a drive) |
| Sign-in through the engine | `Starting logger for 'XPENG 123456'`, `Real online detected` |
| History imported (EVConduit, 2026-08-13 → 2026-10-17) | 343 drives, 25,995 positions, 104 charges, 22,957 charge samples, 645 states |
| Export enrichment (positions with SoC/odometer/range) | ~93% of imported positions |
| Derived columns backfill | 328 drives with rated ranges, 85 AC / 19 DC sessions |
| Locations | 2 states (NSW 95 + QLD 4), 12 cities, top destinations populated |
| Outside temperature | relay answers 19.0 °C from `sensor.xpeng_123456_weather_at_vehicle` |
| Firmware | 5.9.5.8909 (single update row) |
| Live path end to end (`XPENG_SIMULATE` replay) | 292 km drive opened/closed, charge opened, 1,279 positions |

## What is approximate

These follow from what XPENG exposes, not from how the fork is wired:

* **Charge energy**: "used" is the car's own session energy at its inlet. "Added" is
  estimated from the battery levels and the usable capacity by the history service.
  A charge imported from an export or from the XPENG history keeps the measured
  energies it was imported with. When the car reports a charge late, the energy
  before the report still counts, but the start time is that of the report. The
  engine must have seen a drive or a charge since its last restart for this.
* **Outside temperature** without a configured sensor is the weather at the car,
  not an ambient sensor reading.
* **Drive power** is `0` while driving (XPENG does not expose motor power to the
  integration); charging power is real.
* **Elevation, ascent, descent** come from terrain data at the GPS positions of a
  drive. Drives from the export zips have no positions, so they have none.
* **AC vs DC** is inferred from charger phases/peak power.
* **Battery capacity** is a computed estimate (± few kWh), not a BMS reading.
* **Drive energy** from the `soc` and `range` sources is an estimate. Only the
  `measured` source comes from pack voltage and current.

## Repository layout

```
elixir/            TeslaMate (Phoenix app), rebranded + XPENG settings/controller
grafana/           TeslaMate's dashboards, rebranded, plus the XPENG hero image
engine/            XPENG engine: provider relay, HA source,
                   settings API; Tesla-compatible provider on :8201
history/           EVConduit/export import, derived-column backfill, freshness API
dataact/           optional export request service (compose profile `dataact`)
docs/              architecture, screenshots
scripts/           deploy + smoke-test helpers
docker-compose.yml the whole stack
```

## Upstream, licence and attribution

XpengMate is a **fork of [TeslaMate](https://github.com/teslamate-org/teslamate)**,
© the TeslaMate contributors, distributed under the **AGPL-3.0-or-later** (see
[LICENSE](LICENSE) and [NOTICE](NOTICE)); modified files are marked as modified
by this fork. TeslaMate's schema, Phoenix app, MQTT topics and Grafana dashboards
remain the work of that project — the XPENG data engine, history import and
rebranding are this fork's additions. "TeslaMate" and "XPENG" are used only to
describe the origin/compatibility; XpengMate is not affiliated with Tesla or
XPENG.

The engine vendors code from [xpengtoolkit](https://github.com/xpengtoolkit/xpengtoolkit)
(AGPL-3.0-or-later); the exact revision is pinned in
[engine/VENDOR.md](engine/VENDOR.md). Historical data may come from
[EVConduit](https://evconduit.com) under that service's terms.
