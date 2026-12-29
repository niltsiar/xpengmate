"""Split each charge's energy into energy used and energy added.

The engine sends the car's own session energy (``charge_capacity``) as
``charge_energy_added`` on every charge sample. That is the energy at the car's
inlet, which TeslaMate calls energy used. The energy added to the battery is
known only from the battery levels: (end - start) / 100 x the usable capacity
that the history service keeps in ``xpengmate_battery`` (the setting, else the
capacity measured from the export drives).

For each completed charging process of the car that this job has not handled:

* with a ``charge_energy_added`` (the car's inlet energy): ``charge_energy_used``
  takes that value and ``charge_energy_added`` takes the battery-level estimate,
  or stays as it is when a battery level is NULL,
* without one: ``charge_energy_added`` takes the battery-level estimate and
  ``charge_energy_used`` (TeslaMate's own V x I integration) stays.

A car that was silent reports its charge late: the engine then starts the charge at 0,
and the next value jumps. Such a process also gets its battery level and ranges at the
start from before the charge.

A process imported from an export or from the XPENG history (``xpengmate_import``)
already holds the battery energy in ``charge_energy_added`` and the inlet energy in
``charge_energy_used``. It is left out while it has a ``charge_energy_added``.

Each handled process is a row in ``xpengmate_charge_energy_fixes`` with the
capacity it was split with, so a rerun changes nothing. When the capacity differs
from that one by more than ``RESPLIT_TOLERANCE``, or that one is unknown, the pass
sets ``charge_energy_added`` again from the battery levels. ``charge_energy_used``
stays, so the inlet energy is kept.

``xpengmate_charge_energy_job`` is created on the first pass that finds the car,
also while no capacity applies. Processes that ended before it was created keep
the values they were imported with.

The queries use only plain columns, so they run on PostgreSQL and on SQLite.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any

from import_history import TRACKING_TABLE
from repair_drive_gaps import find_car

_LOGGER = logging.getLogger("xpengmate.history.split_charge_energy")

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS xpengmate_charge_energy_job (
        created_at  timestamp  NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS xpengmate_charge_energy_fixes (
        charging_process_id  bigint            PRIMARY KEY,
        car_id               bigint            NOT NULL,
        handled_at           timestamp         NOT NULL,
        usable_kwh           double precision
    )
    """,
)

#: A handled process is split again when the capacity moves by more than this share.
RESPLIT_TOLERANCE = 0.01
#: A charge that starts with a larger step of the counter was reported late.
LATE_START_KWH = 0.5


def parse_usable_kwh(value: Any) -> float | None:
    """The configured usable capacity, or None when it is unset or not a positive number.

    A comma is read as the decimal separator. A JSON boolean is not a number.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
    try:
        kwh = float(value)
    except (TypeError, ValueError):
        return None
    return kwh if math.isfinite(kwh) and kwh > 0 else None


def soc_energy_kwh(start_level: Any, end_level: Any, usable_kwh: float) -> float | None:
    """Energy added to the battery from the battery levels; None when a level is NULL."""
    if start_level is None or end_level is None:
        return None
    return round(max(0, end_level - start_level) / 100 * usable_kwh, 2)


def _first(cursor: Any, sql: str, params: tuple[Any, ...] = ()) -> Any:
    cursor.execute(sql, params)
    row = cursor.fetchone()
    return row[0] if row else None


def _battery_before(cursor: Any, car_id: int, process_id: int, start: datetime) -> dict[str, Any]:
    """For a charge that was reported late, the lowest battery since the drive or charge before it."""
    cursor.execute(
        "SELECT DISTINCT charge_energy_added FROM charges"
        " WHERE charging_process_id = %s AND charge_energy_added IS NOT NULL ORDER BY charge_energy_added LIMIT 2",
        (process_id,),
    )
    counters = [row[0] for row in cursor.fetchall()]
    if len(counters) < 2 or counters[0] != 0 or counters[1] <= LATE_START_KWH:
        return {}
    cursor.execute(
        "SELECT battery_level, rated_battery_range_km, ideal_battery_range_km FROM positions p"
        " WHERE car_id = %s AND battery_level IS NOT NULL AND date < %s"
        " AND date >= (SELECT max(end_date) FROM charging_processes WHERE car_id = %s AND end_date <= %s)"
        " AND NOT EXISTS (SELECT 1 FROM drives d WHERE d.car_id = p.car_id AND d.end_date > p.date AND d.end_date <= %s)"
        " ORDER BY battery_level, date DESC LIMIT 1",
        (car_id, start, car_id, start, start),
    )
    row = cursor.fetchone() or ()
    columns = ("start_battery_level", "start_rated_range_km", "start_ideal_range_km")
    return {column: value for column, value in zip(columns, row) if value is not None}


def start_job(cursor: Any, now: datetime) -> datetime:
    """Create the job tables and row when missing; return the end date from which charges are split."""
    for statement in (*SCHEMA, TRACKING_TABLE):
        cursor.execute(statement)
    # A table from before the column lacks it; its rows count as split with an unknown capacity.
    cursor.execute("SELECT * FROM xpengmate_charge_energy_fixes LIMIT 0")
    if "usable_kwh" not in (column[0] for column in cursor.description):
        cursor.execute("ALTER TABLE xpengmate_charge_energy_fixes ADD COLUMN usable_kwh double precision")
    since = _first(cursor, "SELECT created_at FROM xpengmate_charge_energy_job ORDER BY created_at LIMIT 1")
    if since is None:
        cursor.execute("INSERT INTO xpengmate_charge_energy_job (created_at) VALUES (%s)", (now,))
        since = now
    return since


def split_charge_energy(
    cursor: Any, car_id: int, usable_kwh: float, now: datetime
) -> list[dict[str, Any]]:
    """Handle the car's completed charging processes; return what was changed."""
    since = start_job(cursor, now)
    handled = []
    cursor.execute(
        "SELECT p.id, p.start_battery_level, p.end_battery_level FROM charging_processes p"
        " INNER JOIN xpengmate_charge_energy_fixes f ON f.charging_process_id = p.id"
        " WHERE p.car_id = %s AND (f.usable_kwh IS NULL OR abs(f.usable_kwh - %s) > %s * f.usable_kwh)"
        " ORDER BY p.id",
        (car_id, usable_kwh, RESPLIT_TOLERANCE),
    )
    for process_id, start_level, end_level in cursor.fetchall():
        estimate = soc_energy_kwh(start_level, end_level, usable_kwh)
        if estimate is not None:
            cursor.execute(
                "UPDATE charging_processes SET charge_energy_added = %s WHERE id = %s", (estimate, process_id)
            )
            _LOGGER.info(
                "split energy of charging process %s of car %s again at %s kWh: charge_energy_added=%s",
                process_id,
                car_id,
                usable_kwh,
                estimate,
            )
            handled.append({"id": process_id, "car_id": car_id, "charge_energy_added": estimate})
        cursor.execute(
            "UPDATE xpengmate_charge_energy_fixes SET usable_kwh = %s WHERE charging_process_id = %s",
            (usable_kwh, process_id),
        )
    cursor.execute(
        "SELECT id, start_date, charge_energy_added, start_battery_level, end_battery_level"
        " FROM charging_processes p"
        " WHERE car_id = %s AND end_date IS NOT NULL AND end_date >= %s"
        " AND NOT EXISTS (SELECT 1 FROM xpengmate_charge_energy_fixes f"
        " WHERE f.charging_process_id = p.id)"
        " AND NOT (charge_energy_added IS NOT NULL AND EXISTS (SELECT 1 FROM xpengmate_import i"
        " WHERE i.kind IN ('export-charge', 'charging_process') AND i.target_id = p.id))"
        " ORDER BY id",
        (car_id, since),
    )
    for process_id, start, car_value, start_level, end_level in cursor.fetchall():
        fields: dict[str, Any] = {}
        before = _battery_before(cursor, car_id, process_id, start)
        if before and start_level is not None and before["start_battery_level"] < start_level:
            fields.update(before)
            start_level = before["start_battery_level"]
        estimate = soc_energy_kwh(start_level, end_level, usable_kwh)
        if car_value is not None:
            fields["charge_energy_used"] = car_value
        if estimate is not None:
            fields["charge_energy_added"] = estimate
        if fields:
            cursor.execute(
                f"UPDATE charging_processes SET {', '.join(f'{column} = %s' for column in fields)}"
                " WHERE id = %s",
                (*fields.values(), process_id),
            )
        cursor.execute(
            "INSERT INTO xpengmate_charge_energy_fixes (charging_process_id, car_id, handled_at, usable_kwh)"
            " VALUES (%s, %s, %s, %s)",
            (process_id, car_id, now, usable_kwh),
        )
        if fields:
            _LOGGER.info(
                "split energy of charging process %s of car %s: %s",
                process_id,
                car_id,
                ", ".join(f"{column}={value}" for column, value in fields.items()),
            )
            handled.append({"id": process_id, "car_id": car_id, **fields})
    return handled


def run(connection: Any, vin: str, usable_kwh: float | None) -> list[dict[str, Any]]:
    """One pass in one transaction, so a process is never changed without its record.

    Without a capacity, the pass only starts the job.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with connection.transaction():
        with connection.cursor() as cursor:
            car_id = find_car(cursor, vin)
            if car_id is None:
                _LOGGER.info("charge energy split found no car: set XPENG_VIN")
                return []
            if usable_kwh is None:
                start_job(cursor, now)
                return []
            return split_charge_energy(cursor, car_id, usable_kwh, now)
