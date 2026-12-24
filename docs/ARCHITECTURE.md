# XpengMate architecture

XpengMate is [TeslaMate](https://github.com/teslamate-org/teslamate) wired to log
an XPENG instead of a Tesla, plus a history importer that backfills the months the
car was never logged live.

```
        xpengtoolkit integration                 historical feed
           (Home Assistant)                (EVConduit / export files)
                 |                                    |
                 v                                    v
    +---------------------+               +--------------------------+
    |  engine (Python)    |               |  history importer        |
    |  live source        |               |  trips/charges/positions |
    |  Tesla provider API |               |  -> xpengmate Postgres   |
    +----------+----------+               +------------+-------------+
               |  HTTP (TESLA_API_HOST, TOKEN)         | SQL
               v                                       v
    +--------------------------------------------------------------+
    |  xpengmate (Elixir fork of TeslaMate)                         |
    |  car state machine -> positions, drives, charges, updates     |
    +----------+---------------------------------------------------+
               | MQTT                        | Postgres
               v                             v
         Home Assistant                 Grafana dashboards
```

## Why two processes

TeslaMate's car logger is a state machine that turns a stream of vehicle state
into drives, charging sessions, positions and state changes. The hard XPENG work
is elsewhere: the login, the MQTT session and its credentials. The XPENG Home
Assistant integration owns that work, and has been measured against the live car.

The engine reads the integration and speaks TeslaMate's own "third-party API
provider" protocol to the fork. The fork therefore stays close to upstream:
its diff is branding, the history importer's schema concession, configuration,
and the battery energy tables, view and efficiency guard described in
[Who writes the energy data](#who-writes-the-energy-data).

## Where live telemetry comes from

XPENG allows **one session per account**, and the xpengtoolkit integration in Home
Assistant holds it, with its login and renewal. The engine has two sources that
read the integration:

* **`XPENG_SOURCE=provider`** (the default) relays the integration's own provider
  (xpengtoolkit 0.6.16+). The engine forwards `/api/1/...` and the streaming
  websocket with the integration's token, so no translation happens.
* **`XPENG_SOURCE=ha`** is the fallback when the provider option is not enabled.
  The engine subscribes to the `state_changed` events of the integration over Home
  Assistant's websocket and rebuilds XPENG's telemetry tree. Home Assistant sends
  one event per entity, so the engine collects the events for about a second and
  publishes them as one frame.

Both feed the same local endpoint, so TeslaMate cannot tell them apart.

The `ha` source takes its data time from the integration's `last_data_update`, and
serves that time in the polled and streamed timestamps of a drive or a charge. A sleeping car is reported
asleep rather than "freshly heard". An entity that is `unavailable` or `unknown`
keeps its last value while the age of the data grows, so a restart of Home Assistant
ends no drive or charge. When the last frame says driving or charging and is older
than 10 minutes, the car is `offline`: TeslaMate then ends the drive 15 minutes
after the last frame, and keeps a charge open until the car is back.

Without a complete source configuration, the engine serves the car as `offline`,
logs what is missing, and keeps the settings API reachable
(`XPENG_ALLOW_OFFLINE=true`).

## The provider contract

TeslaMate 4.x can be pointed at any server that answers, in Tesla's shapes:

| Route | Purpose |
|---|---|
| `POST {TESLA_AUTH_PATH}/token` | the sign-in click; returns `access_token` + integer `expires_in` |
| `GET /api/1/products` | vehicle list |
| `GET /api/1/vehicles/:id` | one vehicle |
| `GET /api/1/vehicles/:id/vehicle_data` | all five state blocks |
| `GET /streaming/` | websocket telemetry (`data:subscribe_oauth` in, `data:update` out) |
| `GET /healthz` | diagnostics, no token |

Units are Tesla's, not XPENG's: **miles**, **mph**, **°C**, **bar**. TeslaMate
converts them again when it writes the database, so sending km would be a silent
1.609x error in every dashboard. `teslamate_mapping.py` owns those rules and the
tests pin them.

## Updates

* **Car software updates**: TeslaMate writes an `updates` row when
  `vehicle_state.car_version` changes. The engine sends the XOS version of the
  integration there, so the Updates dashboard and the Grafana updates
  dashboard show XPENG XOS transitions.
* **XpengMate's own update check** points at `niltsiar/xpengmate` (tags `xm-<version>`) instead of
  `teslamate-org/teslamate`, so the footer does not advertise upstream releases.

## What the history importer writes

The importer reads EVConduit's parsed XPENG tables
(`xpeng_trips`, `xpeng_charging_sessions`, `vehicle_positions`,
`xpeng_tyre_pressures`) and writes rows into xpengmate's Postgres in TeslaMate's
own schema. It is honest about what it does not know:

* **Drives** carry distance, duration, max speed and the odometer pair. Elevation
  is `NULL`, never 0 - an XPENG export has no altitude and 0 would claim a flat
  drive.
* **Charging sessions** carry the two energies EVConduit computes (into the pack,
  and drawn at the wall), start/end SoC and duration. Cost is `NULL`.
* **Positions** come only from a real GPS logger (`vehicle_positions`); XPENG's
  data export contains no coordinates at all. A drive without a position has no
  map, which is the truth.
* **States** are derived from observed coverage: online while the logger or an
  event says the car was up, asleep across the gaps. `offline` is never invented.

### The one schema concession

`charging_processes.position_id` is `NOT NULL` in upstream TeslaMate because its
live logger always has the position a charge started at. A historical charge from
an export has no coordinates, so the importer drops that `NOT NULL` rather than
fabricating a latitude and longitude. Everything else keeps upstream's shape.

## Who writes the energy data

* The Elixir migration `20261206120000_create_xpengmate_drive_kwh` owns the fork
  tables `xpengmate_drive_energy` and `xpengmate_battery` and the view
  `xpengmate_drive_kwh`. The history service runs no DDL on them. Until they
  exist, the history loop and the backfill skip the steps that use them, and
  the export import keeps a zip pending and tries it again at the next sync.
* `xpengmate_drive_energy`: the export import of the history service
  (`export_enrich.py`) writes one row for each drive that an export covers for
  90% of its duration or more. An export that covers less of a drive than the
  stored row does not replace that row.
* `xpengmate_battery`: the history service keeps one row, the usable capacity
  of the car of its VIN: the setting, else the capacity measured from the
  exports. It deletes that row when it has neither, and the rows of other cars.
  It keeps the row, the efficiency factor and the charge energy split in its
  capacity loop (every 10 minutes), after each export import or sync
  and before its backfill, and after a change of the usable capacity or the VIN.
* `cars.efficiency`: for a car with an `xpengmate_battery` row, the history
  service writes it, in its loop and in the backfill: the usable capacity over
  the median full range (range x 100 / SoC) of the latest positions.
  `recalculate_efficiency` in `elixir/lib/teslamate/log.ex` skips that car. For
  a car without the row, TeslaMate derives it from the charges, as upstream does.

## The settings API and the history service

`/xpengmate` in the app is backed by two local services, plus an optional third:

* the **engine settings API** (port 8202, compose network only, provider token):
  reads status and the (secret-free) configuration, writes the runtime source
  configuration, probes a provider or HA URL, and restarts the engine to apply a change;
* the **history service** (port 8100): stores the EVConduit source
  configuration, runs the importer as a subprocess on request, and answers
  freshness questions from the database (`counts`, newest row per table, lag to
  the source). It keeps its configuration and log on its own volume, mode 0600;
* the optional **dataact service** (port 8300, compose network only, compose
  profile `dataact`, its own token): logs in to the XPENG Data Act portal with
  the owner's account, requests the 30-day export, downloads the zip and
  uploads it to the history service. It solves the login slider through a
  separate solver container and never stores the password.

## Scheduled sync, export enrichment and the simulated live test

* **Daily sync**: `ops/xpengmate-history.cron` (or the systemd timer beside it)
  POSTs to the history service at 03:30 and appends to `history-sync.log`. The import is idempotent, so a failed or repeated run
  converges.
* **Export enrichment**: EVConduit's GPS logger records where the car was but
  not how full it was; XPENG's data export is the mirror image. When
  *Export zip directory* on the settings page names a zip (or a directory, newest zip wins), the importer
  joins them by exact second and fills `positions.battery_level`, `odometer`,
  `ideal/est_battery_range_km`, then re-derives each drive's start/end range.
  On the reference car that covered 24,150 of 25,249 positions (95.6%).
* **EVConduit data API (`mode=api`)**: `history/xpeng_api.py` consumes the
  versioned, cursor-paged `/api/v1/xpeng` surface (trips, charges, positions,
  tyre pressures, charge curves, state spans) with a per-key rate limit; the
  importer pages every collection to the end, so an API key now gets the full
  history without database access or manual export downloads.
* **Derived-column backfill**: `backfill_teslamate.py` fills the TeslaMate
  columns the historical import leaves empty (rated ranges, charger phases,
  positions.drive_id, geocoded addresses) from the exports, positions and
  Nominatim, so the energy/capacity/location panels have data. It sets
  `cars.efficiency` from the range and SoC of the positions, only for a car with
  an `xpengmate_battery` row.
* **Outside temperature**: the engine replaces
  `climate_state.outside_temp` with a configurable Home Assistant sensor, which
  TeslaMate then stores per position.
* **Sleep detection**: the relay maps the integration's
  `sensor.<prefix>_polling_status` (`Active`/`Silent`) onto Tesla's asleep
  semantics - `state: asleep` on the vehicle object and the Tesla
  `408 vehicle unavailable` response for `vehicle_data` - so TeslaMate enters its
  normal asleep/suspended cycle instead of staying online while parked. A drive
  can hold XPENG's single telemetry session and leave the polling status
  `Silent`/`Parked` for its whole length, so the sibling odometer and battery
  entities are a second arousal signal: a step in either keeps the car online
  for `awake_hold` (45 min) instead of losing the drive. Falls back to
  `XPENG_ASLEEP_AFTER` seconds of telemetry silence.
* **XPENG data exports**: `/xpengmate` uploads zips to the history service,
  `export_parser.py` streams the three 1 Hz CSVs into drives/charges/tyres/states
  and `merge_exports/1` reconciles overlapping 30-day windows; `export_import.py`
  inserts only what no other source already covers, records each file by sha256,
  and joins the export's SoC/odometer/range onto existing GPS positions.
* **Proof of the live path without XPENG**: `history/make_sim_frames.py` turns a
  real drive and a real charge from EVConduit into a replay file, and the
  engine's `XPENG_SIMULATE` mode pushes it through the same provider API a live
  connection uses. A throwaway stack (`scripts/sim/docker-compose.yml`) then logs
  it like a live car - on the reference run TeslaMate opened a drive, closed it
  at 292.31 km, and opened a charging process, all from the replay.

## Live vs historical overlap

The EVConduit sync and the export import never describe the same drive or charge
twice. A record that shares at least half of the shorter one with a row of the live
logger or of an export is not imported. States may not overlap at all. Each imported
row is recorded in `xpengmate_import` under its start time. A re-run fills its empty
columns, and changes it only when the source moved its start or its end.
