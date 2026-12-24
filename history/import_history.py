"""Backfill xpengmate's TeslaMate database from EVConduit's XPENG history.

What is written, in TeslaMate's own schema:

  cars                 one row, with eid/vid identical to the engine's stable ids
  car_settings         one row with safe defaults
  drives               from xpeng_trips
  positions            from vehicle_positions (the GPS logger), attached to drives
  charging_processes   from xpeng_charging_sessions
  states               derived from observed coverage (online) and its gaps (asleep)
  charges              from the decimated power curve of a session, when it has one

What is deliberately NOT written: `updates` (XPENG history has no version series),
addresses and geofences (no reverse geocoding is run here).

Idempotency: every inserted row is recorded in `xpengmate_import` under its
natural key (`VIN:<start>`), and a re-run merges on that key. A known row stays
and changes only when the source gives it another start or end. A row that the user
deleted is not imported again. Rows of the live logger, the export import and
the gap repair have no key of this importer. A record that repeats one of them is
not imported, and an imported row that repeats one is deleted; its typed cost
moves to that row. Of such rows only an empty cost and empty tyre pressures are filled.
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import logging
import os
import sys
import zipfile
import zlib
from decimal import Decimal
from typing import Any, Iterable, Sequence

import psycopg

import export_enrich
import repair_drive_gaps
from backfill_teslamate import charge_cost
from evconduit import Evconduit
from export_parser import ac_phases

_LOGGER = logging.getLogger("xpengmate.history")

UTC = dt.timezone.utc
TYRE_TOLERANCE = dt.timedelta(hours=1)

#: Two writers time the same drive or charge a bit differently, and neighbours can touch:
#: they recorded the same one when they share this part of the shorter record.
SAME_RECORD_SHARE = 0.5

Window = tuple[dt.datetime, dt.datetime]

#: What `backfill_teslamate` derives from a start or an end, only where it is NULL.
DERIVED_AT_EDGE = {
    "drive": ("position_id", "address_id", "geofence_id", "ideal_range_km", "rated_range_km", "km"),
    "charging_process": ("rated_range_km",),
    "state": (),
}


# -- helpers -------------------------------------------------


def naive_utc(value: Any) -> dt.datetime | None:
    """An ISO timestamp or epoch number as a naive UTC datetime.

    TeslaMate's timestamp columns are `timestamp without time zone` holding UTC.
    Handing Postgres a tz-aware value lets the session timezone move the instant,
    so the conversion happens here, once.
    """
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return dt.datetime.fromtimestamp(float(value), UTC).replace(tzinfo=None)
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return dt.datetime.fromtimestamp(int(text), UTC).replace(tzinfo=None)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(UTC).replace(tzinfo=None)


def as_float(value: Any) -> float | None:
    try:
        if value in (None, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def as_int(value: Any) -> int | None:
    number = as_float(value)
    return None if number is None else int(round(number))


def stable_ids(vin: str) -> tuple[int, int]:
    """The (eid, vid) the engine will report for this VIN.

    Same crc32 scheme as the engine's teslamate_mapping.stable_ids, so a car
    pre-seeded here is the car TeslaMate finds when the provider comes online -
    instead of a second car row.
    """
    def one(salt: str) -> int:
        return (zlib.crc32(f"{salt}:{vin}".encode("utf-8")) & 0x7FFFFFFF) or 1

    return one("eid"), one("vid")


def chunks(items: Sequence[Any], size: int = 500) -> Iterable[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


# -- database ------------------------------------------------


#: The table of each kind of `xpengmate_import` row that has a start and an end.
TABLES = {"drive": "drives", "charging_process": "charging_processes", "state": "states"}

SCHEMA_CONCESSION = """
ALTER TABLE charging_processes ALTER COLUMN position_id DROP NOT NULL
"""

TRACKING_TABLE = """
CREATE TABLE IF NOT EXISTS xpengmate_import (
    kind        text        NOT NULL,
    source_key  text        NOT NULL,
    target_id   bigint,
    imported_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (kind, source_key)
)
"""


class Store:
    def __init__(self, dsn: str, vin: str) -> None:
        self.conn = psycopg.connect(dsn, autocommit=False)
        self.vin = vin
        self.car_id: int | None = None

    def close(self) -> None:
        self.conn.close()

    # -- schema / identity -----------------------------------

    def prepare(self) -> int:
        with self.conn.cursor() as cur:
            # A session lock, so it outlasts the commits; closing the connection releases it.
            # It comes before the DDL: the repair job takes this lock before it touches the same tables.
            cur.execute("SELECT pg_advisory_lock(%s)", (repair_drive_gaps.DRIVES_LOCK_KEY,))
            cur.execute(TRACKING_TABLE)
            cur.execute(repair_drive_gaps.SCHEMA)
            cur.execute(SCHEMA_CONCESSION)
            cur.execute("SELECT id FROM cars WHERE vin = %s", (self.vin,))
            row = cur.fetchone()
            eid, vid = stable_ids(self.vin)
            if row:
                self.car_id = int(row[0])
                _LOGGER.info("Using existing car id %s", self.car_id)
            else:
                cur.execute("INSERT INTO car_settings DEFAULT VALUES RETURNING id")
                settings_id = cur.fetchone()[0]
                now = dt.datetime.now(UTC).replace(tzinfo=None)
                cur.execute(
                    """
                    INSERT INTO cars
                        (eid, vid, vin, name, inserted_at, updated_at, settings_id,
                         display_priority)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        eid,
                        vid,
                        self.vin,
                        os.environ.get("XPENG_CAR_NAME", "XPeng"),
                        now,
                        now,
                        settings_id,
                        1,
                    ),
                )
                self.car_id = int(cur.fetchone()[0])
                _LOGGER.info(
                    "Created car id %s (eid=%s vid=%s)", self.car_id, eid, vid
                )
            self.conn.commit()
        return self.car_id

    # -- tracking --------------------------------------------

    def _tracked(self, kind: str) -> dict[str, int | None]:
        """Row id by source key, for the rows of this car that this importer wrote."""
        prefix = f"{self.vin}:"
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT source_key, target_id FROM xpengmate_import"
                " WHERE kind = %s AND substr(source_key, 1, %s) = %s",
                (kind, len(prefix), prefix),
            )
            return dict(cur.fetchall())

    def _key(self, start: dt.datetime) -> str:
        return f"{self.vin}:{start.isoformat()}"

    def remember(self, kind: str, key: str, target_id: int | None) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO xpengmate_import (kind, source_key, target_id)
                VALUES (%s, %s, %s)
                ON CONFLICT (kind, source_key) DO UPDATE
                    SET target_id = EXCLUDED.target_id, imported_at = now()
                """,
                (kind, key, target_id),
            )

    # -- merge -----------------------------------------------

    def merge(
        self,
        trips: list[dict[str, Any]],
        sessions: list[dict[str, Any]],
        positions: list[dict[str, Any]],
        tyres: list[dict[str, Any]],
        states: list[tuple[dt.datetime, dt.datetime, str]],
    ) -> None:
        """Merge the source's records into the car's history; the caller commits."""
        records = _drive_records(trips)
        drives, _added, _updated = self._merge_windows("drive", records)
        own_positions = self.merge_positions(positions, drives, records)
        self.merge_charging_processes(sessions, own_positions)
        self.import_tyre_pressures(tyres)
        self._merge_windows(
            "state",
            [{"start_date": start, "end_date": end, "state": state} for start, end, state in states if end > start],
        )

    def _merge_windows(
        self, kind: str, records: list[dict[str, Any]]
    ) -> tuple[dict[int, Window], set[int], set[int]]:
        """Merge records with a start and an end into the table of this kind.

        Returns the windows of this importer's rows by id, and the ids it inserted and updated.
        """
        table = TABLES[kind]
        added: set[int] = set()
        updated: set[int] = set()
        with self.conn.cursor() as cur:
            rows = row_windows(cur, table, self.car_id)
            tracked = self._tracked(kind)
            own = {row_id: key for key, row_id in sorted(tracked.items()) if row_id in rows}
            others = {row_id: window for row_id, window in rows.items() if row_id not in own}
            share = 0.0 if kind == "state" else SAME_RECORD_SHARE
            if kind == "state":
                # An offline state of the app says that it had no data, not what the car did.
                cur.execute("SELECT id FROM states WHERE car_id = %s AND state = 'offline'", (self.car_id,))
                for (row_id,) in cur.fetchall():
                    others.pop(row_id, None)
            listed = {self._key(record["start_date"]) for record in records}
            # The gap repair moved an edge of these, so their end is not the source's.
            repaired: set[int] = set()
            if kind == "drive":
                cur.execute("SELECT drive_id FROM xpengmate_drive_repairs WHERE car_id = %s", (self.car_id,))
                repaired = {row[0] for row in cur.fetchall()}

            def drop(row_id: int) -> None:
                key = own.pop(row_id)
                del tracked[key]
                cur.execute(f"DELETE FROM {table} WHERE id = %s", (row_id,))
                cur.execute("DELETE FROM xpengmate_import WHERE kind = %s AND source_key = %s", (kind, key))

            copies: dict[int, list[int]] = {}
            for row_id in own:
                for other, window in others.items():
                    if _overlaps(*rows[row_id], [window], share):
                        copies.setdefault(other, []).append(row_id)
                        break
            for kept, copied in copies.items():
                if kind == "charging_process":
                    cost = self._merged_cost(cur, copied)
                    if cost is not None and self._merged_cost(cur, [kept]) is None:
                        cur.execute("UPDATE charging_processes SET cost = %s WHERE id = %s", (cost, kept))
                for row_id in copied:
                    drop(row_id)
            for record in records:
                start, end = record["start_date"], record["end_date"]
                key = self._key(start)
                row_id = tracked.get(key)
                if key in tracked and (row_id not in own or row_id in repaired):
                    continue
                values = {column: value for column, value in record.items() if value is not None}
                if row_id is not None and rows[row_id][1] == end:
                    filled = [f"{column} = COALESCE({column}, %s)" for column in values]
                    if kind == "charging_process" and self._merged_cost(cur, [row_id]) is None:
                        filled.append("cost = NULL")
                    cur.execute(
                        f"UPDATE {table} SET {', '.join(filled)}"
                        f" WHERE id = %s AND ({' OR '.join(f'{column} IS NULL' for column in values)})",
                        (*values.values(), row_id),
                    )
                    continue
                if _overlaps(start, end, others.values(), share):
                    continue
                stale = [
                    other for other, other_key in own.items()
                    if other_key not in listed and _overlaps(start, end, [rows[other]])
                ]
                if repaired.intersection(stale):
                    continue
                if row_id is None and stale:
                    # The source corrected the start. The row keeps its id, and with it the typed cost.
                    row_id = stale.pop(0)
                    old_key = own[row_id]
                    del tracked[old_key]
                    tracked[key], own[row_id] = row_id, key
                    cur.execute(
                        "UPDATE xpengmate_import SET source_key = %s WHERE kind = %s AND source_key = %s",
                        (key, kind, old_key),
                    )
                if kind == "charging_process" and row_id is not None:
                    values["cost"] = self._merged_cost(cur, [row_id, *stale])
                for other in stale:
                    drop(other)
                if row_id is None:
                    values["car_id"] = self.car_id
                    cur.execute(
                        f"INSERT INTO {table} ({', '.join(values)})"
                        f" VALUES ({', '.join(['%s'] * len(values))}) RETURNING id",
                        tuple(values.values()),
                    )
                    row_id = int(cur.fetchone()[0])
                    self.remember(kind, key, row_id)
                    tracked[key], own[row_id] = row_id, key
                    rows[row_id] = (start, end)
                    added.add(row_id)
                else:
                    moved = [edge for edge, old, new in zip(("start", "end"), rows[row_id], (start, end)) if old != new]
                    derived = {f"{edge}_{name}": None for edge in moved for name in DERIVED_AT_EDGE[kind]}
                    values = {**derived, **values}
                    cur.execute(
                        f"UPDATE {table} SET {', '.join(f'{column} = %s' for column in values)} WHERE id = %s",
                        (*values.values(), row_id),
                    )
                    if kind == "drive":
                        # Measured between the old start and end.
                        cur.execute("DELETE FROM xpengmate_drive_energy WHERE drive_id = %s", (row_id,))
                    rows[row_id] = (start, end)
                    updated.add(row_id)
        _LOGGER.info("Merged %s: %d new, %d with a new start or end, %d in all", table, len(added), len(updated), len(own))
        return {row_id: rows[row_id] for row_id in own}, added, updated

    @staticmethod
    def _merged_cost(cur: Any, process_ids: list[int]) -> Decimal | None:
        """The sum of the costs, or None when no user typed one: the backfill then prices the charge."""
        cur.execute(
            "SELECT cp.cost, g.billing_type, g.cost_per_unit, g.session_fee,"
            " cp.charge_energy_used, cp.charge_energy_added, cp.duration_min"
            " FROM charging_processes cp LEFT JOIN geofences g ON g.id = cp.geofence_id"
            f" WHERE cp.id IN ({', '.join(['%s'] * len(process_ids))}) AND cp.cost IS NOT NULL",
            tuple(process_ids),
        )
        costs = [(Decimal(str(cost)), charge_cost(*billing)) for cost, *billing in cur.fetchall()]
        if all(cost == automatic for cost, automatic in costs):
            return None
        return sum((cost for cost, _automatic in costs), Decimal(0))

    def merge_positions(
        self, points: list[dict[str, Any]], drives: dict[int, Window], records: list[dict[str, Any]]
    ) -> list[tuple[dt.datetime, int]]:
        """Insert the new positions and link them to the drives; returns this importer's (date, id) by date."""
        windows = sorted((start, end, drive_id) for drive_id, (start, end) in drives.items())
        starts = [item[0] for item in windows]
        by_time: list[tuple[dt.datetime, int]] = []
        other_dates: set[dt.datetime] = set()
        inserted = 0
        gained: dict[int, list[dt.datetime]] = {}
        with self.conn.cursor() as cur:
            tracked = self._tracked("position")
            own = set(tracked.values())
            cur.execute("SELECT id, date, drive_id FROM positions WHERE car_id = %s", (self.car_id,))
            for position_id, when, linked in cur.fetchall():
                if position_id not in own:
                    other_dates.add(when)
                    continue
                by_time.append((when, position_id))
                if linked is not None and not (linked in drives and not drives[linked][0] <= when <= drives[linked][1]):
                    continue
                drive_id = _containing_drive(windows, starts, when)
                if drive_id is not None:
                    gained.setdefault(drive_id, []).append(when)
                if drive_id != linked:
                    cur.execute("UPDATE positions SET drive_id = %s WHERE id = %s", (drive_id, position_id))
            for point in points:
                when = naive_utc(point.get("recorded_at"))
                if when is None or when in other_dates or self._key(when) in tracked:
                    continue
                lat = as_float(point.get("latitude"))
                lon = as_float(point.get("longitude"))
                if lat is None or lon is None:
                    continue
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    continue
                drive_id = _containing_drive(windows, starts, when)
                if drive_id is not None:
                    gained.setdefault(drive_id, []).append(when)
                cur.execute(
                    """
                    INSERT INTO positions
                        (date, latitude, longitude, speed, elevation, car_id, drive_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    RETURNING id
                    """,
                    (
                        when,
                        round(lat, 6),
                        round(lon, 6),
                        as_int(point.get("speed_kmh")),
                        as_int(point.get("altitude_m")),
                        self.car_id,
                        drive_id,
                    ),
                )
                position_id = int(cur.fetchone()[0])
                self.remember("position", self._key(when), position_id)
                tracked[self._key(when)] = position_id
                by_time.append((when, position_id))
                inserted += 1
            listed = {record["start_date"]: record for record in records}
            for drive_id, dates in gained.items():
                record = listed.get(drives[drive_id][0])
                for edge, outside, when in (("start", ">", min(dates)), ("end", "<", max(dates))):
                    names = set(DERIVED_AT_EDGE["drive"])
                    if record is None or record[f"{edge}_km"] is not None:
                        names.remove("km")
                    cur.execute(
                        f"UPDATE drives SET {', '.join(f'{edge}_{name} = NULL' for name in sorted(names))}"
                        f" WHERE id = %s AND (SELECT date FROM positions WHERE id = {edge}_position_id) {outside} %s",
                        (drive_id, when),
                    )
        _LOGGER.info("Imported %d positions", inserted)
        by_time.sort()
        return by_time

    def merge_charging_processes(
        self, sessions: list[dict[str, Any]], positions: list[tuple[dt.datetime, int]]
    ) -> None:
        """Merge the sessions, give the new ones a position, and write the missing power curves."""
        own, added, updated = self._merge_windows("charging_process", _charge_records(sessions))
        times = [item[0] for item in positions]
        with self.conn.cursor() as cur:
            for process_id in added:
                position_id = _nearest_position(times, positions, own[process_id][0])
                cur.execute(
                    "UPDATE charging_processes SET position_id = %s WHERE id = %s", (position_id, process_id)
                )
            cur.execute(
                "SELECT c.charging_process_id, count(*) FROM charges c"
                " JOIN charging_processes cp ON cp.id = c.charging_process_id"
                " WHERE cp.car_id = %s GROUP BY c.charging_process_id",
                (self.car_id,),
            )
            samples = dict(cur.fetchall())
        tracked = self._tracked("charging_process")
        without_curve = []
        for session in sessions:
            start = naive_utc(session.get("started_at"))
            process_id = tracked.get(self._key(start)) if start else None
            # The backfill gives a process without samples one synthetic sample.
            if process_id in own and (process_id in updated or samples.get(process_id, 0) <= 1):
                without_curve.append((session, process_id))
        self.insert_charge_samples(without_curve)

    def insert_charge_samples(self, processes: list[tuple[dict[str, Any], int]]) -> None:
        """Replace the samples of each process with its session's power curve.

        EVConduit keeps a decimated copy of the export's 1 Hz charge series on the
        session row (`curve`: parallel arrays of seconds-from-start, pack amp,
        SoC, pack volt, wall-side kW, pack temperature, and the stride). That is
        the only surviving shape of the charge detail after the export zip ages
        out, and it is exactly what TeslaMate's charge graph needs.

        `charges.charge_energy_added` is a running total integrated from the
        wall-side power; TeslaMate's own logger writes the car's cumulative
        figure here. `charger_power`/`charger_voltage`/`charger_actual_current`
        are measured at the pack, which is the only place XPENG reports them.
        """
        inserted = 0
        with self.conn.cursor() as cur:
            for session, process_id in processes:
                curve = session.get("curve")
                if not isinstance(curve, dict):
                    continue
                seconds = curve.get("t") or []
                power = curve.get("input_kw") or []
                soc = curve.get("soc") or []
                volt = curve.get("volt") or []
                amp = curve.get("amp") or []
                if len(seconds) < 2 or len(power) != len(seconds):
                    continue
                start = naive_utc(session.get("started_at"))
                if start is None:
                    continue
                range_start = as_float(session.get("range_start_km"))
                range_end = as_float(session.get("range_end_km"))
                soc_start = as_float(session.get("soc_start"))
                soc_end = as_float(session.get("soc_end"))
                peak = max((as_float(v) or 0.0) for v in power)
                fast = bool(session.get("is_dc_fast")) or peak >= 20
                # TeslaMate classifies a session AC/DC from the mode of
                # charger_phases across its samples; a fast charger has no
                # phases (NULL), an AC session reports at least one phase.
                # Without this every re-sync marked all sessions as DC again.
                phases = None if fast else ac_phases(peak)
                rows: list[tuple[Any, ...]] = []
                cumulative = 0.0
                previous_t: float | None = None
                for index, t_value in enumerate(seconds):
                    try:
                        t_now = float(t_value)
                    except (TypeError, ValueError):
                        continue
                    kw = as_float(power[index])
                    if kw is None:
                        previous_t = t_now
                        continue
                    if previous_t is not None and t_now > previous_t:
                        cumulative += max(0.0, kw) * (t_now - previous_t) / 3600.0
                    previous_t = t_now
                    when = start + dt.timedelta(seconds=t_now)
                    level = as_int(soc[index] if index < len(soc) else None)
                    ideal_range = _interpolate_range(
                        range_start, range_end, soc_start, soc_end, level
                    )
                    if ideal_range is None:
                        continue
                    current = as_int(amp[index]) if index < len(amp) else None
                    rows.append(
                        (
                            when,
                            level,
                            level,
                            round(cumulative, 2),
                            max(0, as_int(kw) or 0),
                            None if current is None else abs(current),
                            as_int(volt[index]) if index < len(volt) else None,
                            phases,
                            ideal_range,
                            ideal_range,
                            fast,
                            process_id,
                        )
                    )
                if len(rows) < 2:
                    continue
                cur.execute("DELETE FROM charges WHERE charging_process_id = %s", (process_id,))
                cur.executemany(
                    """
                    INSERT INTO charges
                        (date, battery_level, usable_battery_level,
                         charge_energy_added, charger_power, charger_actual_current,
                         charger_voltage, charger_phases, ideal_battery_range_km,
                         rated_battery_range_km, fast_charger_present,
                         charging_process_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    """,
                    rows,
                )
                inserted += len(rows)
        _LOGGER.info("Imported %d charge samples", inserted)

    def import_tyre_pressures(self, readings: list[dict[str, Any]]) -> None:
        """Give each position without tyre pressures the hourly TPMS reading nearest to it.

        `positions` is where TeslaMate stores tyre pressures, and the logger
        writes them on every sample. The history importer has one reading per
        clock hour, so a position takes the reading closest to its own time,
        within an hour. A reading that misses every position is not invented into
        one.
        """
        rows = []
        for reading in readings:
            when = naive_utc(reading.get("recorded_at"))
            values = (
                as_float(reading.get("front_left_bar")),
                as_float(reading.get("front_right_bar")),
                as_float(reading.get("rear_left_bar")),
                as_float(reading.get("rear_right_bar")),
            )
            if when and any(value is not None for value in values):
                rows.append((when, *values))
        if not rows:
            return
        rows.sort(key=lambda row: row[0])
        times = [row[0] for row in rows]
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT id, date FROM positions WHERE car_id = %s AND date BETWEEN %s AND %s"
                " AND tpms_pressure_fl IS NULL AND tpms_pressure_fr IS NULL"
                " AND tpms_pressure_rl IS NULL AND tpms_pressure_rr IS NULL",
                (self.car_id, times[0] - TYRE_TOLERANCE, times[-1] + TYRE_TOLERANCE),
            )
            updates = []
            for position_id, when in cur.fetchall():
                index = bisect.bisect_left(times, when)
                nearest = min(rows[max(0, index - 1) : index + 1], key=lambda row: abs(row[0] - when))
                if abs(nearest[0] - when) <= TYRE_TOLERANCE:
                    updates.append((*nearest[1:], position_id))
            if updates:
                cur.executemany(
                    "UPDATE positions SET tpms_pressure_fl = %s, tpms_pressure_fr = %s,"
                    " tpms_pressure_rl = %s, tpms_pressure_rr = %s WHERE id = %s",
                    updates,
                )
        _LOGGER.info("Attached tyre pressures to %d positions", len(updates))


def _drive_records(trips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The columns of `drives` that the source delivers, per trip."""
    records = []
    for trip in trips:
        start = naive_utc(trip.get("started_at"))
        end = naive_utc(trip.get("ended_at"))
        if start is None or end is None or end <= start:
            continue
        duration = as_int(trip.get("duration_seconds"))
        records.append(
            {
                "start_date": start,
                "end_date": end,
                "distance": as_float(trip.get("distance_km")),
                "duration_min": round(duration / 60) if duration else None,
                "start_km": as_float(trip.get("odometer_start")),
                "end_km": as_float(trip.get("odometer_end")),
                "speed_max": as_int(trip.get("max_speed_kmh")),
            }
        )
    return records


def _charge_records(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The columns of `charging_processes` that the source delivers, per session."""
    records = []
    for session in sessions:
        start = naive_utc(session.get("started_at"))
        end = naive_utc(session.get("ended_at"))
        if start is None or end is None:
            continue
        duration = as_int(session.get("duration_seconds"))
        records.append(
            {
                "start_date": start,
                "end_date": end,
                "charge_energy_added": as_float(session.get("energy_dc_kwh")),
                "charge_energy_used": as_float(session.get("energy_input_kwh")),
                "start_battery_level": as_int(session.get("soc_start")),
                "end_battery_level": as_int(session.get("soc_end")),
                "duration_min": round(duration / 60) if duration else None,
                "start_ideal_range_km": as_float(session.get("range_start_km")),
                "end_ideal_range_km": as_float(session.get("range_end_km")),
            }
        )
    return records


def _interpolate_range(
    range_start: float | None,
    range_end: float | None,
    soc_start: float | None,
    soc_end: float | None,
    level: int | None,
) -> float | None:
    """The range implied by this sample's SoC, between two measured endpoints.

    `charges.ideal_battery_range_km` is NOT NULL in TeslaMate, so a sample
    without a range cannot be written at all. EVConduit records the range only
    at the session's ends; between them it moves with SoC, so the interpolation
    is a straight line between two real measurements. When either end is missing
    the answer is None and the sample is skipped rather than made up.
    """
    if range_start is None or range_end is None:
        return None
    if soc_start is None or soc_end is None or soc_start == soc_end:
        return round(range_start, 2)
    if level is None:
        return None
    fraction = (level - soc_start) / (soc_end - soc_start)
    fraction = min(1.0, max(0.0, fraction))
    return round(range_start + (range_end - range_start) * fraction, 2)


# -- geometry/time helpers -----------------------------------


def row_windows(cursor: Any, table: str, car_id: int) -> dict[int, Window]:
    """The car's (start, end) by row id.

    The app has at most one open row per car, its latest. So an open row lasts until the
    car's next row, which shows that the app lost track of it, else until now.
    """
    cursor.execute(
        f"SELECT id, start_date, end_date FROM {table} WHERE car_id = %s ORDER BY start_date, id", (car_id,)
    )
    rows = cursor.fetchall()
    following = [row[1] for row in rows[1:]] + [dt.datetime.now(UTC).replace(tzinfo=None)]
    return {
        row_id: (start, end or max(start, next_start))
        for (row_id, start, end), next_start in zip(rows, following)
    }


def _overlaps(start: dt.datetime, end: dt.datetime, windows: Iterable[Window], share: float = 0.0) -> bool:
    """Whether a window shares time with the span: at least ``share`` of the shorter one, and more than a boundary."""
    for other_start, other_end in windows:
        common = min(end, other_end) - max(start, other_start)
        if common > dt.timedelta(0) and common >= share * min(end - start, other_end - other_start):
            return True
    return False


def _containing_drive(
    windows: list[tuple[dt.datetime, dt.datetime, int]],
    starts: list[dt.datetime],
    when: dt.datetime,
) -> int | None:
    index = bisect.bisect_right(starts, when) - 1
    if index < 0:
        return None
    start, end, drive_id = windows[index]
    if start <= when <= end:
        return drive_id
    return None


def _nearest_position(
    times: list[dt.datetime],
    positions: list[tuple[dt.datetime, int]],
    when: dt.datetime,
    tolerance: dt.timedelta = dt.timedelta(hours=6),
) -> int | None:
    if not times:
        return None
    index = bisect.bisect_left(times, when)
    candidates = []
    if index < len(times):
        candidates.append(positions[index])
    if index > 0:
        candidates.append(positions[index - 1])
    best: tuple[dt.datetime, int] | None = None
    for candidate in candidates:
        if best is None or abs(candidate[0] - when) < abs(best[0] - when):
            best = candidate
    if best is None or abs(best[0] - when) > tolerance:
        return None
    return best[1]


def derive_states(
    trips: list[dict[str, Any]],
    sessions: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    merge_gap: dt.timedelta = dt.timedelta(minutes=10),
) -> list[tuple[dt.datetime, dt.datetime, str]]:
    """Online where there is evidence of activity, asleep across the gaps.

    The evidence is: a drive happened, a charge happened, or the GPS logger
    wrote a point. Intervals closer than `merge_gap` are one online stretch; the
    space between two stretches is asleep. `offline` is never emitted - the data
    cannot distinguish "asleep" from "not observed".
    """
    spans: list[tuple[dt.datetime, dt.datetime]] = []
    for trip in trips:
        start, end = naive_utc(trip.get("started_at")), naive_utc(trip.get("ended_at"))
        if start and end and end > start:
            spans.append((start, end))
    for session in sessions:
        start, end = naive_utc(session.get("started_at")), naive_utc(session.get("ended_at"))
        if start and end and end > start:
            spans.append((start, end))
    for point in positions:
        when = naive_utc(point.get("recorded_at"))
        if when:
            spans.append((when, when + dt.timedelta(seconds=30)))
    if not spans:
        return []
    spans.sort()
    merged: list[tuple[dt.datetime, dt.datetime]] = [spans[0]]
    for start, end in spans[1:]:
        last_start, last_end = merged[-1]
        if start - last_end <= merge_gap:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))

    intervals: list[tuple[dt.datetime, dt.datetime, str]] = []
    for index, (start, end) in enumerate(merged):
        intervals.append((start, end, "online"))
        if index + 1 < len(merged):
            next_start = merged[index + 1][0]
            if next_start > end:
                intervals.append((end, next_start, "asleep"))
    return intervals


# -- entry point ---------------------------------------------


def join_export(store: Store, export_zip: str) -> None:
    """Fill battery, odometer and range of the positions from the newest zip of a file or directory."""
    if not export_zip:
        return
    try:
        matched = export_enrich.enrich(store, export_zip)
    except (FileNotFoundError, zipfile.BadZipFile) as error:
        _LOGGER.warning("the export zips are not joined onto the positions: %s", error)
        return
    _LOGGER.info("Export joined onto %d positions", matched)


def run(args: argparse.Namespace) -> int:
    dsn = args.database_url or os.environ.get("XPENGMATE_DATABASE_URL", "")
    supabase_url = args.supabase_url or os.environ.get("SUPABASE_URL", "")
    service_key = args.service_key or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    vin = args.vin or os.environ.get("XPENG_VIN", "")
    export_zip = args.export_zip or os.environ.get("XPENG_EXPORT_ZIP", "")
    if not dsn:
        print("XPENGMATE_DATABASE_URL is required", file=sys.stderr)
        return 2
    if not vin:
        print("XPENG_VIN is required", file=sys.stderr)
        return 2

    api = Evconduit(supabase_url, service_key)
    trips = api.trips(vin)
    sessions = api.charging_sessions(vin)
    positions = api.positions(vin)
    tyres = api.tyre_pressures(vin)
    store = Store(dsn, vin)
    try:
        store.prepare()
        store.merge(trips, sessions, positions, tyres, derive_states(trips, sessions, positions))
        store.conn.commit()
        join_export(store, export_zip)
        _LOGGER.info("History import complete")
    finally:
        store.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default="")
    parser.add_argument("--supabase-url", default="")
    parser.add_argument("--service-key", default="")
    parser.add_argument("--vin", default="")
    parser.add_argument(
        "--export-zip",
        default="",
        help="XPENG GDPR data export zip: fills SoC/odometer/range on positions",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
