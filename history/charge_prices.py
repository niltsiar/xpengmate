"""Price the charges at one geofence with a price sensor of Home Assistant.

The live app prices a charge with the fixed price of its geofence. For a tariff that changes, or for
solar energy, this service replaces that cost. The new price per kWh is the average of the sensor over
the charge, from the hourly statistics that Home Assistant keeps without an end date.

Only a cost that the fixed price gave is replaced: see ``FIXED_TOLERANCE``. A charge with an hour that
has no statistics yet keeps its cost, and a later pass tries it again.

    python charge_prices.py [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import psycopg

from backfill_temperatures import TOKEN_REFUSED_EXIT, fetch_hourly_means
from backfill_teslamate import charge_cost
from repair_drive_gaps import TokenRefused, find_car

_LOGGER = logging.getLogger("xpengmate.history.charge_prices")

HOUR = timedelta(hours=1)
#: The energy of a charge can get a small correction after the live app priced it.
FIXED_TOLERANCE = Decimal("0.05")
FIXED_TOLERANCE_MIN = Decimal("0.02")


def settings_from_env(environ: Any) -> dict[str, str] | None:
    """HA access, sensor and geofence name, or None (logged once) when one is unset."""
    names = {
        "ha_url": "XPENG_HA_URL",
        "ha_token": "XPENG_HA_TOKEN",
        "entity": "XPENG_PRICE_ENTITY",
        "geofence": "XPENG_PRICE_GEOFENCE",
    }
    settings = {key: environ.get(name, "").strip() for key, name in names.items()}
    missing = [names[key] for key, value in settings.items() if not value]
    if missing:
        _LOGGER.info("charge prices from Home Assistant are off: set %s", ", ".join(missing))
        return None
    return settings


def average_price(start: datetime, end: datetime, prices: dict[datetime, float]) -> Decimal | None:
    """The time-weighted price from ``start`` to ``end``, or None when an hour has no price."""
    if end <= start:
        return None
    total = 0.0
    hour = start.replace(minute=0, second=0, microsecond=0)
    while hour < end:
        if hour not in prices:
            return None
        total += prices[hour] * (min(end, hour + HOUR) - max(start, hour)).total_seconds()
        hour += HOUR
    return Decimal(str(total / (end - start).total_seconds()))


def is_fixed_cost(cost: Any, fixed: Decimal | None) -> bool:
    if cost is None or fixed is None:
        return cost is None
    return abs(Decimal(str(cost)) - fixed) <= max(FIXED_TOLERANCE_MIN, FIXED_TOLERANCE * fixed)


def fixed_price_charges(
    cursor: Any, car_id: int, geofence: str, since: datetime | None
) -> list[dict[str, Any]]:
    """Closed charges at the geofence that ended after ``since`` and have no cost or the fixed one."""
    cursor.execute(
        "SELECT cp.id, cp.start_date, cp.end_date, cp.cost, cp.charge_energy_used, cp.charge_energy_added,"
        " g.cost_per_unit, g.session_fee"
        " FROM charging_processes cp JOIN geofences g ON g.id = cp.geofence_id"
        " WHERE cp.car_id = %s AND cp.end_date IS NOT NULL AND g.name = %s AND g.billing_type = 'per_kwh'"
        " ORDER BY cp.start_date",
        (car_id, geofence),
    )
    charges = []
    for charge_id, start, end, cost, used, added, per_kwh, fee in cursor.fetchall():
        if since is not None and end < since:
            continue
        if is_fixed_cost(cost, charge_cost("per_kwh", per_kwh, fee, used, added, None)):
            charges.append({"id": charge_id, "start": start, "end": end, "cost": cost,
                            "used": used, "added": added, "fee": fee})
    return charges


def price_charges(cursor: Any, charges: list[dict[str, Any]], prices: dict[datetime, float]) -> int:
    """Write the cost of each charge whose hours all have a price; return the number of writes."""
    written = 0
    for charge in charges:
        price = average_price(charge["start"], charge["end"], prices)
        if price is None:
            continue
        cost = charge_cost("per_kwh", price, charge["fee"], charge["used"], charge["added"], None)
        old = charge["cost"]
        if cost is None or (old is not None and Decimal(str(old)) == cost):
            continue
        # The user can type a cost while Home Assistant answers.
        cursor.execute(
            "UPDATE charging_processes SET cost = %s WHERE id = %s"
            + (" AND cost IS NULL" if old is None else " AND cost = %s"),
            (cost, charge["id"]) if old is None else (cost, charge["id"], old),
        )
        if cursor.rowcount:
            _LOGGER.info("charge %s: cost %s -> %s, %.4f per kWh", charge["id"], old, cost, price)
            written += 1
    return written


def run(
    dsn: str, settings: dict[str, str], vin: str, since: datetime | None = None, dry_run: bool = False
) -> int:
    """One pass over the charges that ended after ``since`` (naive UTC), or over all of them."""
    with psycopg.connect(dsn) as connection:
        with connection.cursor() as cursor:
            car_id = find_car(cursor, vin)
            if car_id is None:
                _LOGGER.info("charge prices found no car: set XPENG_VIN")
                return 0
            charges = fixed_price_charges(cursor, car_id, settings["geofence"], since)
            if not charges:
                return 0
            connection.commit()
            means = asyncio.run(fetch_hourly_means(
                settings["ha_url"], settings["ha_token"], settings["entity"],
                charges[0]["start"].replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc),
                max(charge["end"] for charge in charges).replace(tzinfo=timezone.utc),
            ))
            if not means:
                _LOGGER.warning("Home Assistant has no hourly statistics of %s for the charges since %s",
                                settings["entity"], charges[0]["start"])
                return 0
            prices = {datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None): mean
                      for epoch, mean in means.items()}
            written = price_charges(cursor, charges, prices)
        if dry_run:
            connection.rollback()
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="log the costs, write nothing")
    arguments = parser.parse_args()
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    dsn = os.environ.get("XPENGMATE_DATABASE_URL", "")
    if not dsn:
        print("XPENGMATE_DATABASE_URL is required", file=sys.stderr)
        return 2
    settings = settings_from_env(os.environ)
    if settings is None:
        return 0
    try:
        written = run(dsn, settings, os.environ.get("XPENG_VIN", ""), dry_run=arguments.dry_run)
    except TokenRefused as error:
        _LOGGER.error("%s", error)
        return TOKEN_REFUSED_EXIT
    print(f"{written} charges priced" + (" (dry run)" if arguments.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
