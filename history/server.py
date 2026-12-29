"""The history service: configuration, a sync button, and data freshness.

The importer used to be a one-shot container you ran by hand. The XpengMate
settings page needs to configure the EVConduit source, trigger a sync, and see
how old the data is, so the importer now sits behind a small local HTTP API. It
runs only on the compose network, behind a bearer token, and never exposes the
EVConduit credentials it stores (mode 0600).

Two sources, deliberately different in what they can reach:

* ``supabase`` - EVConduit's own database through PostgREST with a service-role
  key. Complete history, including the GPS logger's positions.
* ``api`` - EVConduit's data API with the API key of a normal account. It is
  paged with a cursor, so it gives the full history too.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg

import backfill_temperatures
import battery
import charge_prices
import export_enrich
import export_import
import export_parser
import repair_drive_gaps
import split_charge_energy
from close_orphan_charges import close_orphans

try:
    import aiohttp
    from aiohttp import web
except ImportError:  # pragma: no cover
    aiohttp = None
    web = None

_LOGGER = logging.getLogger("xpengmate.history.server")

CONFIG_PATH = os.environ.get("HISTORY_CONFIG", "/data/config/history.json")
LAST_RUN_PATH = os.environ.get("HISTORY_LAST_RUN", "/data/last_run.json")
LOG_PATH = os.environ.get("HISTORY_LOG", "/data/sync.log")
EXPORT_LOG = os.environ.get("HISTORY_EXPORT_LOG", "/data/exports.log")
EXPORT_LAST_RUN = os.environ.get("HISTORY_EXPORT_LAST_RUN", "/data/export_last_run.json")
EXPORT_UPLOAD_DIR = os.environ.get("HISTORY_EXPORT_DIR", "/data/exports/uploaded")
DATABASE_URL = os.environ.get("XPENGMATE_DATABASE_URL", "")
TOKEN = os.environ.get("XPENGMATE_HISTORY_TOKEN", "")
UPLOAD_TOKEN = os.environ.get("XPENGMATE_HISTORY_UPLOAD_TOKEN", "")
ORPHAN_CLOSE_INTERVAL = float(os.environ.get("HISTORY_ORPHAN_CLOSE_INTERVAL_SECONDS", "600"))
DRIVE_REPAIR_INTERVAL = float(os.environ.get("HISTORY_DRIVE_REPAIR_INTERVAL_SECONDS", "600"))
CAPACITY_INTERVAL = 600
PRICE_INTERVAL = 600
#: After the first pass, a pass looks only at charges that ended in this time.
PRICE_LOOKBACK = timedelta(days=2)

MAX_EXPORT_BYTES = 512 * 1024 * 1024

_TRUE = {"1", "true", "yes", "on"}

# Settings that fall back to the environment when the stored source has no value.
_ENV_SETTINGS = {
    "vin": "XPENG_VIN",
    "usable_battery_kwh": "XPENG_USABLE_BATTERY_KWH",
    "car_name": "XPENG_CAR_NAME",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: str) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: str, payload: dict[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def seed_from_env(config: dict[str, Any]) -> dict[str, Any]:
    """Copy of the config with unset vin, battery size and car name taken from the environment."""
    seeded = dict(config)
    for key, name in _ENV_SETTINGS.items():
        value = os.environ.get(name, "").strip()
        if not seeded.get(key) and value:
            seeded[key] = value
    return seeded


def config_public(config: dict[str, Any]) -> dict[str, Any]:
    """Config as the UI may see it: secrets reduced to a boolean."""
    public = {
        key: value
        for key, value in config.items()
        if key not in ("service_key", "api_key")
    }
    public["service_key_set"] = bool(config.get("service_key"))
    public["api_key_set"] = bool(config.get("api_key"))
    public["configured"] = bool(
        (config.get("mode") == "supabase" and config.get("supabase_url") and config.get("service_key"))
        or (config.get("mode") == "api" and config.get("api_url") and config.get("api_key"))
    )
    return public


# -- freshness -------------------------------------------------


def database_freshness(vin: str) -> dict[str, Any]:
    """Newest and oldest row per table, and the row counts, for one car."""
    if not DATABASE_URL:
        return {"error": "database URL is not configured"}
    result: dict[str, Any] = {"tables": {}, "counts": {}}
    queries = {
        "drives": "select count(*), min(start_date), max(start_date) from drives d join cars c on c.id = d.car_id where c.vin = %s",
        "charges": "select count(*), min(start_date), max(start_date) from charging_processes cp join cars c on c.id = cp.car_id where c.vin = %s",
        "positions": "select count(*), min(date), max(date) from positions p join cars c on c.id = p.car_id where c.vin = %s",
        "states": "select count(*), min(start_date), max(start_date) from states s join cars c on c.id = s.car_id where c.vin = %s",
        "charge_samples": "select count(*), min(c2.date), max(c2.date) from charges c2 join charging_processes cp on cp.id = c2.charging_process_id join cars c on c.id = cp.car_id where c.vin = %s",
    }
    try:
        with psycopg.connect(DATABASE_URL, autocommit=True) as connection:
            with connection.cursor() as cursor:
                for table, sql in queries.items():
                    cursor.execute(sql, (vin,))
                    count, oldest, newest = cursor.fetchone()
                    result["counts"][table] = int(count or 0)
                    result["tables"][table] = {
                        "oldest": oldest.isoformat() if oldest else None,
                        "newest": newest.isoformat() if newest else None,
                        "age_hours": round(
                            (datetime.now(timezone.utc).replace(tzinfo=None) - newest).total_seconds()
                            / 3600,
                            1,
                        )
                        if newest
                        else None,
                    }
                cursor.execute(
                    "select count(*) from xpengmate_import"
                )
                result["tracked_rows"] = int(cursor.fetchone()[0] or 0)
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)
    return result


async def source_freshness(session: "aiohttp.ClientSession", config: dict[str, Any], vin: str) -> dict[str, Any]:
    """How current the source itself is, independent of what has been imported."""
    try:
        if config.get("mode") == "supabase" and config.get("supabase_url"):
            url = config["supabase_url"].rstrip("/") + "/rest/v1/xpeng_trips"
            headers = {
                "apikey": config.get("service_key", ""),
                "Authorization": f"Bearer {config.get('service_key', '')}",
            }
            params = {
                "select": "started_at",
                "vin": f"eq.{vin}",
                "order": "started_at.desc",
                "limit": "1",
            }
            async with session.get(url, headers=headers, params=params, timeout=10) as response:
                rows = await response.json() if response.status == 200 else []
            newest = rows[0].get("started_at") if rows else None
            return {"mode": "supabase", "newest_event": newest}
        if config.get("mode") == "api" and config.get("api_url"):
            # The data API pages oldest-first; one 1000-row page covers this
            # account (354 trips), so the last row is the newest event.
            base = config["api_url"].rstrip("/")
            if not base.endswith("/api/v1/xpeng"):
                base = base + "/api/v1/xpeng"
            url = base + "/trips"
            headers = {
                "Authorization": f"Bearer {config.get('api_key', '')}",
                "Accept": "application/json",
                "User-Agent": "XpengMate/4.4 (+https://github.com/xpengtoolkit/xpengmate)",
            }
            params = {"limit": "1000", "vin": vin}
            async with session.get(
                url, headers=headers, params=params, timeout=20
            ) as response:
                payload = await response.json() if response.status == 200 else {}
            trips = payload.get("data") or []
            newest = trips[-1].get("started_at") if trips else None
            return {"mode": "api", "newest_event": newest, "visible_trips": len(trips)}
        return {"mode": config.get("mode") or "unconfigured"}
    except Exception as exc:  # noqa: BLE001
        return {"mode": config.get("mode") or "unconfigured", "error": str(exc)}


def export_backlog(cursor: Any, vin: str) -> tuple[int | None, int | None]:
    """Drives that wait for an export, and the newest imported ``timer_end`` of the VIN.

    A waiting drive is a closed drive of the VIN's car with no export energy that starts
    at or after the first imported window and lies inside none of them. The count is None when
    the VIN has no import or no car; the end is None without an import.
    """
    cursor.execute(
        "SELECT timer_start, timer_end FROM xpengmate_export_imports"
        " WHERE vin = %s AND timer_start IS NOT NULL AND timer_end IS NOT NULL",
        (vin,),
    )
    timers = cursor.fetchall()
    if not timers:
        return None, None
    covered_until = max(end for _start, end in timers)
    car_id = repair_drive_gaps.find_car(cursor, vin)
    if car_id is None:
        return None, covered_until
    # Drives hold naive UTC; convert the epochs here so the session time zone cannot shift them.
    windows = [
        tuple(datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None) for epoch in timer)
        for timer in timers
    ]
    cursor.execute(
        "SELECT d.start_date, d.end_date FROM drives d"
        " LEFT JOIN xpengmate_drive_energy e ON e.drive_id = d.id"
        " WHERE d.car_id = %s AND d.end_date IS NOT NULL AND e.drive_id IS NULL"
        " AND d.start_date >= %s",
        (car_id, min(start for start, _end in windows)),
    )
    waiting = sum(
        1
        for start, end in cursor.fetchall()
        if not any(low <= start and end <= high for low, high in windows)
    )
    return waiting, covered_until


def _lag_days(newest: str | None) -> float | None:
    if not newest:
        return None
    try:
        text = newest[:-1] + "+00:00" if newest.endswith("Z") else newest
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return round((datetime.now(timezone.utc) - parsed).total_seconds() / 86400, 2)


class HistoryService:
    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[Any] | None = None
        self._export_task: asyncio.Task[Any] | None = None
        self._uploading = False
        self._orphan_task: asyncio.Task[Any] | None = None
        self._repair_task: asyncio.Task[Any] | None = None
        self._price_task: asyncio.Task[Any] | None = None
        self._capacity_task: asyncio.Task[Any] | None = None
        self._capacity_lock = threading.Lock()
        self._usable_unset_logged = False
        self._battery_table_missing_logged = False
        self._no_range_samples_logged = False
        self._drifted_setting_logged: tuple[int, float] | None = None
        self._ha_token_refused = False
        self._config = read_json(CONFIG_PATH)
        self._session: "aiohttp.ClientSession | None" = None

    @property
    def settings(self) -> dict[str, Any]:
        """The stored config with environment defaults for what the user never set."""
        return seed_from_env(self._config)

    @property
    def configured(self) -> bool:
        return config_public(self._config)["configured"]

    # -- lifecycle --------------------------------------------

    async def start(self) -> None:
        self._session = aiohttp.ClientSession()
        if DATABASE_URL and ORPHAN_CLOSE_INTERVAL > 0:
            self._orphan_task = asyncio.create_task(self._close_orphans_forever())
        if DATABASE_URL:
            self._capacity_task = asyncio.create_task(self._keep_capacity_forever())
        if DATABASE_URL and DRIVE_REPAIR_INTERVAL > 0:
            repair_settings = repair_drive_gaps.settings_from_env(os.environ)
            if repair_settings is not None:
                self._repair_task = asyncio.create_task(
                    self._repair_drive_gaps_forever(repair_settings)
                )
        if DATABASE_URL:
            price_settings = charge_prices.settings_from_env(os.environ)
            if price_settings is not None:
                self._price_task = asyncio.create_task(self._price_charges_forever(price_settings))

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        if self._export_task is not None:
            self._export_task.cancel()
        if self._orphan_task is not None:
            self._orphan_task.cancel()
        if self._repair_task is not None:
            self._repair_task.cancel()
        if self._price_task is not None:
            self._price_task.cancel()
        if self._capacity_task is not None:
            self._capacity_task.cancel()
        if self._session is not None:
            await self._session.close()

    async def _close_orphans_forever(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self._close_orphans)
            except Exception:  # noqa: BLE001 - the database may not be up yet
                _LOGGER.warning("orphan closer failed", exc_info=True)
            await asyncio.sleep(ORPHAN_CLOSE_INTERVAL)

    def _close_orphans(self) -> None:
        with psycopg.connect(DATABASE_URL, autocommit=True) as connection:
            with connection.cursor() as cursor:
                close_orphans(cursor)

    async def _keep_capacity_forever(self) -> None:
        while True:
            await asyncio.to_thread(self._keep_capacity)
            await asyncio.sleep(CAPACITY_INTERVAL)

    def _keep_capacity(self) -> None:
        """Keep the capacity row, the efficiency factor and the charge energy split current.

        Runs in a worker thread: in its loop, after an import or a sync, and after a config change.
        """
        if not DATABASE_URL:
            return
        with self._capacity_lock:
            try:
                # PUT /config waits for this, so a database that never answers must not hold it past
                # the 25 s receive timeout of the TeslaMate client.
                with psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=5) as connection:
                    self._split_charge_energy(connection)
            except Exception:  # noqa: BLE001 - the database may not be up yet
                _LOGGER.warning("capacity upkeep or charge energy split failed", exc_info=True)

    def _split_charge_energy(self, connection: Any) -> None:
        settings = self.settings
        setting_kwh = split_charge_energy.parse_usable_kwh(settings.get("usable_battery_kwh"))
        vin = str(settings.get("vin") or "")
        usable_kwh = self._store_usable_kwh(connection, vin, setting_kwh)
        if usable_kwh is None:
            if not self._usable_unset_logged:
                _LOGGER.warning(
                    "no usable battery capacity: the charge energy split is off and drives without"
                    " an export use the range energy; set XPENG_USABLE_BATTERY_KWH or the usable"
                    " battery field of the history card, or import exports of %d drives with a"
                    " measured capacity",
                    battery.MIN_MEASURED_DRIVES,
                )
                self._usable_unset_logged = True
        else:
            self._usable_unset_logged = False
        split_charge_energy.run(connection, vin, usable_kwh)

    def _store_usable_kwh(self, connection: Any, vin: str, setting_kwh: float | None) -> float | None:
        """Keep the ``xpengmate_battery`` row and the efficiency factor; return the capacity for the split.

        While the TeslaMate migrations have not created the table, the view or the source column,
        the split uses the setting and neither is kept.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            with connection.transaction(), connection.cursor() as cursor:
                car_id = repair_drive_gaps.find_car(cursor, vin)
                if car_id is None:
                    return setting_kwh
                usable_kwh = battery.store_usable_kwh(cursor, car_id, setting_kwh, now)
                self._battery_table_missing_logged = False
                self._report_drifted_setting(cursor, car_id, setting_kwh)
                if usable_kwh is not None:
                    if battery.derive_efficiency(cursor, car_id) is not None:
                        self._no_range_samples_logged = False
                    elif not self._no_range_samples_logged:
                        _LOGGER.warning("no observed range/SOC pairs to derive efficiency from")
                        self._no_range_samples_logged = True
                return usable_kwh
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            if not self._battery_table_missing_logged:
                _LOGGER.warning("xpengmate_battery is not migrated yet: waiting for the TeslaMate migration")
                self._battery_table_missing_logged = True
            return setting_kwh

    def _report_drifted_setting(self, cursor: Any, car_id: int, setting_kwh: float | None) -> None:
        """Warn once per car and setting value that is more than ``SETTING_DRIFT`` from the measured capacity."""
        measured_kwh = battery.measured_kwh(cursor, car_id) if setting_kwh is not None else None
        if measured_kwh is None or abs(measured_kwh - setting_kwh) <= battery.SETTING_DRIFT * setting_kwh:
            self._drifted_setting_logged = None
        elif self._drifted_setting_logged != (car_id, setting_kwh):
            _LOGGER.warning(
                "the usable capacity setting of %.1f kWh differs by more than %d%% from the capacity"
                " measured from the exports, %.1f kWh. Keep the setting when it is the capacity of the"
                " pack when new; a stored 87.5 kWh can come from an old default. To use the measured"
                " capacity, clear the usable battery field of the history card and remove"
                " XPENG_USABLE_BATTERY_KWH from .env",
                setting_kwh,
                round(battery.SETTING_DRIFT * 100),
                measured_kwh,
            )
            self._drifted_setting_logged = (car_id, setting_kwh)

    def _stop_using_ha_token(self) -> None:
        """Keep the refused token of the environment from Home Assistant until the service restarts."""
        if not self._ha_token_refused:
            self._ha_token_refused = True
            _LOGGER.error(
                "Home Assistant refused XPENG_HA_TOKEN: the drive gap repair, the temperature backfill"
                " and the charge prices are off until the history service restarts with a valid token"
            )

    async def _repair_drive_gaps_forever(self, repair_settings: dict[str, str]) -> None:
        while not self._ha_token_refused:
            try:
                await asyncio.to_thread(
                    repair_drive_gaps.run,
                    DATABASE_URL,
                    repair_settings,
                    str(self.settings.get("vin") or ""),
                )
            except repair_drive_gaps.TokenRefused:
                self._stop_using_ha_token()
                return
            except Exception:  # noqa: BLE001 - the database or Home Assistant may be down
                _LOGGER.warning("repairing drive gaps failed", exc_info=True)
            await asyncio.sleep(DRIVE_REPAIR_INTERVAL)

    async def _price_charges_forever(self, price_settings: dict[str, str]) -> None:
        since: datetime | None = None
        while not self._ha_token_refused:
            started = datetime.now(timezone.utc).replace(tzinfo=None)
            try:
                await asyncio.to_thread(
                    charge_prices.run,
                    DATABASE_URL,
                    price_settings,
                    str(self.settings.get("vin") or ""),
                    since,
                )
                since = started - PRICE_LOOKBACK
            except charge_prices.TokenRefused:
                self._stop_using_ha_token()
                return
            except Exception:  # noqa: BLE001 - the database or Home Assistant may be down
                _LOGGER.warning("pricing charges failed", exc_info=True)
            await asyncio.sleep(PRICE_INTERVAL)

    # -- handlers ---------------------------------------------

    async def handle_healthz(self, request: "web.Request") -> "web.Response":
        return web.json_response({"ok": True})

    async def handle_status(self, request: "web.Request") -> "web.Response":
        vin = str(self.settings.get("vin") or "")
        last_run = read_json(LAST_RUN_PATH)
        payload: dict[str, Any] = {
            "ok": True,
            "configured": self.configured,
            "config": config_public(self.settings),
            "running": self._task is not None and not self._task.done(),
            "last_run": last_run,
        }
        payload["database"] = await asyncio.to_thread(database_freshness, vin)
        if self._session is not None and self.configured:
            payload["source"] = await source_freshness(self._session, self._config, vin)
            newest_db = (
                payload["database"].get("tables", {}).get("drives", {}).get("newest")
            )
            payload["lag_days"] = {
                "database_vs_now": _lag_days(newest_db),
                "source_vs_now": _lag_days((payload.get("source") or {}).get("newest_event")),
            }
        if last_run.get("started_at"):
            payload["last_run"]["started_at"] = last_run["started_at"]
        return web.json_response(payload)

    async def handle_get_config(self, request: "web.Request") -> "web.Response":
        return web.json_response(config_public(self.settings))

    async def handle_put_config(self, request: "web.Request") -> "web.Response":
        try:
            update = await request.json()
        except ValueError:
            return web.json_response({"error": "invalid JSON"}, status=400)
        if not isinstance(update, dict):
            return web.json_response({"error": "body must be an object"}, status=400)
        mode = update.get("mode")
        if mode not in (None, "supabase", "api"):
            return web.json_response({"error": "mode must be supabase or api"}, status=400)
        allowed = {
            "mode",
            "supabase_url",
            "service_key",
            "api_url",
            "api_key",
            "vin",
            "export_zip",
            "usable_battery_kwh",
            "car_name",
        }
        unknown = set(update) - allowed
        if unknown:
            return web.json_response(
                {"error": f"unknown settings: {', '.join(sorted(unknown))}"}, status=400
            )
        usable = update.get("usable_battery_kwh")
        if isinstance(usable, str):
            usable = update["usable_battery_kwh"] = usable.strip()
        if usable not in (None, "") and split_charge_energy.parse_usable_kwh(usable) is None:
            return web.json_response(
                {"error": "usable_battery_kwh must be a positive number of kWh, or blank"}, status=400
            )
        for url_key, secret_key in (("api_url", "api_key"), ("supabase_url", "service_key")):
            # The stored key belongs to the stored address.
            url = str(update.get(url_key) or "").strip().rstrip("/")
            stored_url = str(self._config.get(url_key) or "").strip().rstrip("/")
            if (
                url
                and url != stored_url
                and self._config.get(secret_key)
                and not str(update.get(secret_key) or "").strip()
            ):
                return web.json_response(
                    {"error": f"{url_key} is new: enter {secret_key} for it too"}, status=400
                )
        capacity_keys = ("usable_battery_kwh", "vin")
        before = [self.settings.get(key) for key in capacity_keys]
        for key, value in update.items():
            if value in (None, ""):
                # A blank secret keeps the stored one; a blank capacity clears it.
                if key == "usable_battery_kwh":
                    self._config.pop(key, None)
                continue
            self._config[key] = value
        write_json(CONFIG_PATH, self._config)
        _LOGGER.info("history configuration updated: %s", sorted(update))
        if [self.settings.get(key) for key in capacity_keys] != before:
            await asyncio.to_thread(self._keep_capacity)
        return web.json_response({"ok": True, "config": config_public(self.settings)})

    def _busy_reason(self) -> str | None:
        """Why a sync or an export upload cannot start now; None when both can."""
        if self._task is not None and not self._task.done():
            return "a sync is already running"
        if self._uploading or (self._export_task is not None and not self._export_task.done()):
            return "an import is already running"
        return None

    async def handle_sync(self, request: "web.Request") -> "web.Response":
        if not self.configured:
            return web.json_response(
                {"error": "history source is not configured"}, status=409
            )
        busy = self._busy_reason()
        if busy:
            return web.json_response({"error": busy}, status=409)
        self._task = asyncio.create_task(self._run_import())
        return web.json_response({"ok": True, "started": True})

    # -- export zips ------------------------------------------

    async def handle_exports_status(self, request: "web.Request") -> "web.Response":
        exports: dict[str, Any] = {
            "imports": [], "drives_without_export": None, "export_covered_until": None,
        }
        error = None
        if DATABASE_URL:
            try:
                exports = await asyncio.to_thread(
                    self._read_exports, str(self.settings.get("vin") or "")
                )
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
        payload: dict[str, Any] = {
            "ok": True,
            "running": self._export_task is not None and not self._export_task.done(),
            "busy": self._busy_reason() is not None,
            "vin_set": bool(self.settings.get("vin")),
            "last_run": read_json(EXPORT_LAST_RUN),
            **exports,
            "upload_dir": EXPORT_UPLOAD_DIR,
        }
        if error:
            payload["error"] = error
        return web.json_response(payload)

    def _read_exports(self, vin: str) -> dict[str, Any]:
        with psycopg.connect(DATABASE_URL, autocommit=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT filename, vin, timer_start, timer_end, samples, drives,
                           charges, tyre_hours, imported_at
                    FROM xpengmate_export_imports
                    ORDER BY imported_at DESC
                    LIMIT 100
                    """
                )
                rows = cursor.fetchall()
                try:
                    drives_without_export, export_covered_until = export_backlog(cursor, vin)
                except Exception:  # noqa: BLE001
                    _LOGGER.warning("export backlog count failed", exc_info=True)
                    drives_without_export = export_covered_until = None
        imports = [
            {
                "filename": row[0],
                "vin": row[1],
                "timer_start": row[2],
                "timer_end": row[3],
                "samples": row[4],
                "drives": row[5],
                "charges": row[6],
                "tyre_hours": row[7],
                "imported_at": row[8].isoformat() if row[8] else None,
            }
            for row in rows
        ]
        return {
            "imports": imports,
            "drives_without_export": drives_without_export,
            "export_covered_until": export_covered_until,
        }

    async def handle_export_upload(self, request: "web.Request") -> "web.Response":
        if not self.settings.get("vin"):
            return web.json_response(
                {"error": "set the VIN in the history source first"}, status=409
            )
        busy = self._busy_reason()
        if busy:
            return web.json_response({"error": busy}, status=409)
        self._uploading = True
        try:
            os.makedirs(EXPORT_UPLOAD_DIR, exist_ok=True)
            staged: list[tuple[str, str]] = []
            try:
                reader = await request.multipart()
                while True:
                    part = await reader.next()
                    if part is None:
                        break
                    if not part.filename:
                        continue
                    filename = os.path.basename(part.filename)
                    if not filename.lower().endswith(".zip"):
                        return web.json_response(
                            {"error": f"{filename} is not a .zip export"}, status=400
                        )
                    target = os.path.join(EXPORT_UPLOAD_DIR, filename)
                    if any(target == done for _, done in staged):
                        return web.json_response(
                            {"error": "the upload holds the same file name twice"}, status=400
                        )
                    staged.append((target + ".part", target))
                    size = 0
                    with open(staged[-1][0], "wb") as handle:
                        while True:
                            chunk = await part.read_chunk(1024 * 1024)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > MAX_EXPORT_BYTES:
                                return web.json_response(
                                    {"error": f"{filename} is larger than {MAX_EXPORT_BYTES // 1024**2} MB"},
                                    status=413,
                                )
                            handle.write(chunk)
                    _LOGGER.info("received export %s (%d bytes)", filename, size)
                # A cut-off upload raises before this point, so no .zip appears for it.
                for partial, target in staged:
                    problem = await asyncio.to_thread(
                        export_parser.zip_problem, partial, str(self.settings["vin"])
                    )
                    if problem:
                        _LOGGER.warning("refused export %s: %s", os.path.basename(target), problem)
                        return web.json_response(
                            {"error": f"{os.path.basename(target)}: {problem}"}, status=422
                        )
                for partial, target in staged:
                    os.replace(partial, target)
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("export upload failed", exc_info=True)
                return web.json_response({"error": str(exc)}, status=400)
            finally:
                for partial, _ in staged:
                    if os.path.exists(partial):
                        os.unlink(partial)
            saved = [target for _, target in staged]
            if not saved:
                return web.json_response({"error": "no files in the upload"}, status=400)

            self._export_task = asyncio.create_task(self._run_uploaded_export_import(saved))
            return web.json_response(
                {"ok": True, "started": True, "files": [os.path.basename(p) for p in saved]}
            )
        finally:
            self._uploading = False

    async def _run_uploaded_export_import(self, uploaded: list[str]) -> None:
        pending = await asyncio.to_thread(self._pending_export_zips)
        paths = uploaded + [path for path in pending if path not in uploaded]
        started = _now()
        write_json(EXPORT_LAST_RUN, {"started_at": started, "ok": None, "files": paths})
        settings = self.settings
        environment = dict(os.environ)
        environment.update(
            {
                "XPENGMATE_DATABASE_URL": DATABASE_URL,
                "XPENG_VIN": str(settings.get("vin") or ""),
                "PYTHONUNBUFFERED": "1",
            }
        )
        log = open(EXPORT_LOG, "a", encoding="utf-8", buffering=1)
        log.write(f"\n=== export import started {started} ===\n")
        summary: dict[str, Any] = {}
        ok = False
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "export_import.py",
                *paths,
                cwd=os.path.dirname(os.path.abspath(__file__)),
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            stdout, _ = await process.communicate()
            text = stdout.decode("utf-8", errors="replace")
            log.write(text)
            ok = process.returncode == 0
            for line in text.splitlines():
                if line.startswith("EXPORT_IMPORT_SUMMARY "):
                    try:
                        summary = json.loads(line[len("EXPORT_IMPORT_SUMMARY "):])
                    except ValueError:
                        summary = {}
            if ok:
                # The backfill derives the efficiency factor from the capacity row.
                await asyncio.to_thread(self._keep_capacity)
                # The imported rows start without TeslaMate's derived columns.
                await self._run_backfill(environment, log, "export import")
        except Exception as exc:  # noqa: BLE001
            log.write(f"export import failed to start: {exc}\n")
        finally:
            log.close()
        write_json(
            EXPORT_LAST_RUN,
            {
                "started_at": started,
                "finished_at": _now(),
                "ok": ok,
                "files": [os.path.basename(p) for p in paths],
                "summary": summary,
                "log_tail": _tail(EXPORT_LOG, 6000),
            },
        )
        _LOGGER.info("export import finished ok=%s", ok)

    # -- the importer -----------------------------------------

    def _pending_export_zips(self) -> list[str]:
        """Export zips in the upload directory that were never imported or not under the current energy rules.

        A zip counts as imported when its name or its content is recorded, as the importer
        skips a zip by its sha256; only a zip with an unrecorded name is hashed. A zip that
        cannot be read or imported is left out with a warning, so it starts no import of its own.
        """
        if not DATABASE_URL or not os.path.isdir(EXPORT_UPLOAD_DIR):
            return []
        try:
            with psycopg.connect(DATABASE_URL, autocommit=True) as connection:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT filename, sha256, energy_rules FROM xpengmate_export_imports")
                    current = [
                        (name, sha) for name, sha, rules in cursor.fetchall() if rules >= export_enrich.ENERGY_RULES
                    ]
        except Exception:  # noqa: BLE001 - a missing table or column means nothing imported under the current rules
            current = []
        names = {name for name, _sha in current}
        shas = {sha for _name, sha in current}
        pending = []
        for name in sorted(os.listdir(EXPORT_UPLOAD_DIR)):
            path = os.path.join(EXPORT_UPLOAD_DIR, name)
            if not name.lower().endswith(".zip") or name in names:
                continue
            try:
                sha = export_import.file_sha256(path)
            except OSError as exc:
                _LOGGER.warning("export zip %s is not imported, it cannot be read: %s", name, exc)
                continue
            if sha not in shas:
                pending.append(path)
        return export_parser.usable_zips(pending, str(self.settings.get("vin") or ""))

    async def _run_temperature_backfill(
        self, environment: dict[str, str], log: Any
    ) -> None:
        """Give historical positions/averages the outside temperature.

        Only possible when a Home Assistant URL/token is configured: the values
        come from HA's long-term statistics for the outside-temperature sensor.
        """
        if not environment.get("XPENG_HA_URL") or not environment.get("XPENG_HA_TOKEN"):
            return
        if self._ha_token_refused:
            log.write("=== temperature backfill skipped: Home Assistant refused the token ===\n")
            return
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "backfill_temperatures.py",
                cwd=os.path.dirname(os.path.abspath(__file__)),
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            code = await process.wait()
            log.write(f"=== temperature backfill finished ({code}) ===\n")
            if code == backfill_temperatures.TOKEN_REFUSED_EXIT:
                self._stop_using_ha_token()
            elif code != 0:
                _LOGGER.warning("temperature backfill failed with %s", code)
        except Exception as exc:  # noqa: BLE001
            log.write(f"temperature backfill failed to start: {exc}\n")

    async def _run_backfill(self, environment: dict[str, str], log: Any, after: str) -> None:
        log.write(f"=== backfill after {after} ===\n")
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "backfill_teslamate.py",
                "--no-geocode",
                cwd=os.path.dirname(os.path.abspath(__file__)),
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            code = await process.wait()
            log.write(f"=== backfill finished ({code}) ===\n")
            if code != 0:
                _LOGGER.warning("backfill after %s failed with %s", after, code)
        except Exception as exc:  # noqa: BLE001
            log.write(f"backfill failed to start: {exc}\n")

    async def _run_export_import(
        self, paths: list[str], environment: dict[str, str], log: Any
    ) -> None:
        log.write(f"=== export import: {len(paths)} pending zip(s) ===\n")
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "export_import.py",
                *paths,
                cwd=os.path.dirname(os.path.abspath(__file__)),
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            code = await process.wait()
            log.write(f"=== export import finished ({code}) ===\n")
            if code != 0:
                _LOGGER.warning("export import after sync failed with %s", code)
        except Exception as exc:  # noqa: BLE001
            log.write(f"export import failed to start: {exc}\n")

    async def _run_import(self) -> None:
        mode = self._config.get("mode") or "supabase"
        settings = self.settings
        environment = dict(os.environ)
        environment.update(
            {
                "XPENGMATE_DATABASE_URL": DATABASE_URL,
                "XPENG_VIN": str(settings.get("vin") or ""),
                "XPENG_CAR_NAME": str(settings.get("car_name") or "XPeng"),
                "XPENG_EXPORT_ZIP": str(self._config.get("export_zip") or ""),
                "PYTHONUNBUFFERED": "1",
            }
        )
        if mode == "supabase":
            environment.update(
                {
                    "SUPABASE_URL": str(self._config.get("supabase_url") or ""),
                    "SUPABASE_SERVICE_ROLE_KEY": str(self._config.get("service_key") or ""),
                }
            )
            command = [sys.executable, "import_history.py"]
        else:
            environment.update(
                {
                    "EVCONDUIT_API_URL": str(self._config.get("api_url") or ""),
                    "EVCONDUIT_API_KEY": str(self._config.get("api_key") or ""),
                }
            )
            command = [sys.executable, "api_import.py"]
        started = _now()
        write_json(LAST_RUN_PATH, {"started_at": started, "ok": None, "mode": mode})
        log = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        log.write(f"\n=== sync started {started} ({mode}) ===\n")
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=os.path.dirname(os.path.abspath(__file__)),
                env=environment,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            code = await process.wait()
            ok = code == 0
            if ok:
                # Any export zip dropped in the upload directory (including a
                # manual download) is imported here, so its state spans, tyres
                # and SoC/range enrichment are applied even when EVConduit
                # already covers the drives and charges.
                pending = await asyncio.to_thread(self._pending_export_zips)
                if pending:
                    await self._run_export_import(pending, environment, log)
                await asyncio.to_thread(self._keep_capacity)
                # Re-imported rows start without TeslaMate's derived columns
                # (charger phases, rated ranges), so the sync is only
                # complete once the backfill has run over the fresh data.
                await self._run_backfill(environment, log, "sync")
                await self._run_temperature_backfill(environment, log)
        except Exception as exc:  # noqa: BLE001
            log.write(f"sync failed to start: {exc}\n")
            ok = False
        finally:
            log.close()
        finished = _now()
        write_json(
            LAST_RUN_PATH,
            {
                "started_at": started,
                "finished_at": finished,
                "ok": ok,
                "mode": mode,
                "log_tail": _tail(LOG_PATH, 4000),
            },
        )
        _LOGGER.info("history sync finished ok=%s", ok)


def _tail(path: str, limit: int) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            data = handle.read()
    except OSError:
        return ""
    return data[-limit:]


def build_app(service: HistoryService) -> "web.Application":
    app = web.Application(client_max_size=MAX_EXPORT_BYTES)
    app.router.add_get("/healthz", service.handle_healthz)
    app.router.add_get("/status", service.handle_status)
    app.router.add_get("/exports", service.handle_exports_status)
    app.router.add_post("/exports", service.handle_export_upload)
    app.router.add_get("/config", service.handle_get_config)
    app.router.add_put("/config", service.handle_put_config)
    app.router.add_post("/sync", service.handle_sync)

    @web.middleware
    async def auth(request: web.Request, handler: Any) -> Any:
        if TOKEN and request.path != "/healthz":
            header = request.headers.get("Authorization", "")
            scheme, _, value = header.partition(" ")
            presented = value.strip().encode() if scheme.lower() == "bearer" else b""
            accepted = hmac.compare_digest(presented, TOKEN.encode())
            if (
                not accepted
                and UPLOAD_TOKEN
                and request.path == "/exports"
                and request.method in ("GET", "POST")
            ):
                accepted = hmac.compare_digest(presented, UPLOAD_TOKEN.encode())
            if not accepted:
                return web.json_response({"error": "invalid_token"}, status=401)
        return await handler(request)

    app.middlewares.append(auth)
    return app


async def async_main() -> int:
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    service = HistoryService()
    await service.start()
    app = build_app(service)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    port = int(os.environ.get("HISTORY_PORT", "8100"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    _LOGGER.info("history service listening on %s", port)
    await asyncio.Event().wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))
