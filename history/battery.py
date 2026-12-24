"""The car's usable battery capacity and the kWh per km factor derived from it.

``xpengmate_battery`` holds the usable capacity of the car that this service serves:
the setting (source ``setting``) or, without one, the capacity measured from the
export drives (source ``measured``). Its table is created by the TeslaMate migration.
``cars.efficiency`` is that capacity over the median full range, the range x 100 / SoC
of the car's latest positions.

The queries use only plain columns, so they run on PostgreSQL and on SQLite.
"""

from __future__ import annotations

import logging
import statistics
from datetime import datetime, timezone
from typing import Any

_LOGGER = logging.getLogger("xpengmate.history.battery")

#: Positions below this SoC give no full-range sample.
MIN_SOC = 15
#: The median reads at most this many of the latest positions.
MAX_SAMPLES = 5000
#: A full range outside this open interval (km) is not a sample.
PLAUSIBLE_FULL_RANGE_KM = (100, 1200)
#: The measured capacity needs at least this many drives with a ``capacity_kwh``.
MIN_MEASURED_DRIVES = 10
#: A setting further than this share of it from the measured capacity is reported.
SETTING_DRIFT = 0.05


def _first(cursor: Any, sql: str, params: tuple[Any, ...] = ()) -> Any:
    cursor.execute(sql, params)
    row = cursor.fetchone()
    return row[0] if row else None


def measured_kwh(cursor: Any, car_id: int) -> float | None:
    """Battery Health's Usable (now) of the car from ``xpengmate_capacity_now``.

    None until the view counts ``MIN_MEASURED_DRIVES`` drives.
    """
    cursor.execute("SELECT capacity_kwh, drives FROM xpengmate_capacity_now WHERE car_id = %s", (car_id,))
    row = cursor.fetchone()
    return float(row[0]) if row and row[1] >= MIN_MEASURED_DRIVES else None


def store_usable_kwh(cursor: Any, car_id: int, setting_kwh: float | None, now: datetime) -> float | None:
    """Keep ``xpengmate_battery`` to one row, the capacity of the car; return that capacity.

    The row holds the setting, else the measured capacity (``measured_kwh``). With neither,
    the car has no row and None is returned. Rows of other cars are deleted.
    The car's row is written only when its value or source changes.
    """
    cursor.execute("DELETE FROM xpengmate_battery WHERE car_id <> %s", (car_id,))
    usable_kwh, source = setting_kwh, "setting"
    if usable_kwh is None:
        usable_kwh, source = measured_kwh(cursor, car_id), "measured"
    if usable_kwh is None:
        cursor.execute("DELETE FROM xpengmate_battery WHERE car_id = %s", (car_id,))
        return None
    cursor.execute("SELECT usable_kwh, source FROM xpengmate_battery WHERE car_id = %s", (car_id,))
    if cursor.fetchone() != (usable_kwh, source):
        cursor.execute(
            "INSERT INTO xpengmate_battery (car_id, usable_kwh, source, updated_at) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (car_id) DO UPDATE SET usable_kwh = EXCLUDED.usable_kwh,"
            " source = EXCLUDED.source, updated_at = EXCLUDED.updated_at",
            (car_id, usable_kwh, source, now),
        )
    return usable_kwh


def median_full_range_km(cursor: Any, car_id: int) -> float | None:
    """The median full range (km) of the car's latest positions; None without a plausible sample.

    A sample is the preferred range x 100 / SoC of a position with a SoC of ``MIN_SOC`` or more.
    """
    column = (
        "ideal_battery_range_km"
        if _first(cursor, "SELECT preferred_range FROM settings LIMIT 1") == "ideal"
        else "rated_battery_range_km"
    )
    cursor.execute(
        f"SELECT {column} * 100.0 / battery_level FROM positions"
        f" WHERE car_id = %s AND battery_level >= %s AND {column} IS NOT NULL"
        # The condition of the partial index on date; a position has both ranges or none.
        " AND ideal_battery_range_km IS NOT NULL"
        " ORDER BY date DESC LIMIT %s",
        (car_id, MIN_SOC, MAX_SAMPLES),
    )
    low, high = PLAUSIBLE_FULL_RANGE_KM
    samples = [float(value) for (value,) in cursor.fetchall() if low < value < high]
    return statistics.median(samples) if samples else None


def derive_efficiency(cursor: Any, car_id: int) -> float | None:
    """Set ``cars.efficiency`` to the car's usable kWh over its median full range; return it.

    None, with no write, when the car has no ``xpengmate_battery`` row or no plausible sample.
    Charge ranges are not read. The row is written only on a change.
    """
    usable_kwh = _first(cursor, "SELECT usable_kwh FROM xpengmate_battery WHERE car_id = %s", (car_id,))
    if usable_kwh is None:
        return None
    full_range = median_full_range_km(cursor, car_id)
    if full_range is None:
        return None
    efficiency = round(usable_kwh / full_range, 6)
    if _first(cursor, "SELECT efficiency FROM cars WHERE id = %s", (car_id,)) != efficiency:
        cursor.execute(
            "UPDATE cars SET efficiency = %s, updated_at = %s WHERE id = %s",
            (efficiency, datetime.now(timezone.utc).replace(tzinfo=None), car_id),
        )
        _LOGGER.info("cars.efficiency = %.4f kWh/km (full range %.0f km)", efficiency, full_range)
    return efficiency
