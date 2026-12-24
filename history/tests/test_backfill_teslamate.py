import contextlib
import io
import json
import math
import re
import sqlite3
import unittest
from datetime import datetime
from decimal import Decimal
from unittest import mock

import backfill_teslamate as backfill
from test_repair_drive_gaps import _PsycopgStyleCursor

sqlite3.register_adapter(Decimal, str)
sqlite3.register_adapter(datetime, lambda value: value.isoformat(" "))

SCHEMA = """
CREATE TABLE cars (id INTEGER PRIMARY KEY, vin TEXT);
CREATE TABLE geofences (
    id INTEGER PRIMARY KEY, latitude REAL, longitude REAL, radius REAL,
    billing_type TEXT, cost_per_unit REAL, session_fee REAL);
CREATE TABLE positions (id INTEGER PRIMARY KEY, latitude REAL, longitude REAL);
CREATE TABLE drives (
    id INTEGER PRIMARY KEY, car_id INTEGER, start_date TIMESTAMP, end_date TIMESTAMP,
    start_position_id INTEGER, end_position_id INTEGER,
    start_geofence_id INTEGER, end_geofence_id INTEGER);
CREATE TABLE charging_processes (
    id INTEGER PRIMARY KEY, car_id INTEGER, start_date TIMESTAMP, end_date TIMESTAMP,
    position_id INTEGER, geofence_id INTEGER, cost REAL, charge_energy_used REAL,
    charge_energy_added REAL, duration_min INTEGER);
"""

START, END = datetime(2026, 3, 10, 18), datetime(2026, 3, 10, 20)
# Along a meridian 0.0001 degrees of latitude are 11.13 m on the earthdistance sphere.
CENTER = (10.0, 20.0)
NEAR = (10.0002, 20.0)
FAR = (10.001, 20.0)


class _ContextCursor(_PsycopgStyleCursor):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _PsycopgStyleConnection:
    def __init__(self, db):
        self._db = db

    def cursor(self):
        return _ContextCursor(self._db.cursor())

    def commit(self):
        self._db.commit()

    def rollback(self):
        self._db.rollback()


class _PostgresOnSqliteCursor(_ContextCursor):
    """Rewrites the PostgreSQL forms of ``Backfill.run`` into SQLite and fails as PostgreSQL does.

    A missing table raises psycopg's error, and after a failed statement every statement
    fails until a rollback.
    """

    REWRITES = (
        (re.compile(r"::\w+"), ""),
        (re.compile(r"extract\(epoch FROM "), "unixepoch("),
        (re.compile(r"UPDATE (\w+) (\w+) SET"), r"UPDATE \1 AS \2 SET"),
    )

    def __init__(self, cursor, owner):
        super().__init__(cursor)
        self._owner = owner

    def execute(self, sql, params=()):
        if self._owner.aborted:
            raise backfill.psycopg.errors.InFailedSqlTransaction("current transaction is aborted")
        for pattern, replacement in self.REWRITES:
            sql = pattern.sub(replacement, sql)
        try:
            super().execute(sql, params)
        except sqlite3.OperationalError as error:
            self._owner.aborted = True
            if str(error).startswith("no such table"):
                raise backfill.psycopg.errors.UndefinedTable(str(error)) from error
            raise


class _PostgresOnSqliteConnection(_PsycopgStyleConnection):
    aborted = False

    def cursor(self):
        return _PostgresOnSqliteCursor(self._db.cursor(), self)

    def rollback(self):
        self.aborted = False
        super().rollback()


class BackfillRunTest(unittest.TestCase):
    # At SoC 50: full ranges 420, 430, 450 and 480 km, median 440 km.
    RANGES = (210.0, 215.0, 225.0, 240.0)
    FACTOR = 0.198864  # 87.5 / 440

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            """
            CREATE TABLE cars (id INTEGER PRIMARY KEY, vin TEXT, efficiency REAL, updated_at TIMESTAMP);
            CREATE TABLE settings (preferred_range TEXT);
            CREATE TABLE xpengmate_battery (car_id INTEGER PRIMARY KEY, usable_kwh REAL, updated_at TIMESTAMP);
            CREATE TABLE geofences (
                id INTEGER PRIMARY KEY, latitude REAL, longitude REAL, radius REAL,
                billing_type TEXT, cost_per_unit REAL, session_fee REAL);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, car_id INTEGER, date TIMESTAMP, latitude REAL, longitude REAL,
                battery_level INTEGER, usable_battery_level INTEGER, rated_battery_range_km REAL,
                ideal_battery_range_km REAL, est_battery_range_km REAL, odometer REAL, drive_id INTEGER);
            CREATE TABLE drives (
                id INTEGER PRIMARY KEY, car_id INTEGER, start_date TIMESTAMP, end_date TIMESTAMP,
                start_position_id INTEGER, end_position_id INTEGER,
                start_geofence_id INTEGER, end_geofence_id INTEGER);
            CREATE TABLE charging_processes (
                id INTEGER PRIMARY KEY, car_id INTEGER, start_date TIMESTAMP, end_date TIMESTAMP,
                position_id INTEGER, geofence_id INTEGER, cost REAL, charge_energy_used REAL,
                charge_energy_added REAL, duration_min INTEGER, start_battery_level INTEGER,
                end_battery_level INTEGER, start_ideal_range_km REAL, end_ideal_range_km REAL,
                start_rated_range_km REAL, end_rated_range_km REAL);
            CREATE TABLE charges (
                id INTEGER PRIMARY KEY, charging_process_id INTEGER, date TIMESTAMP,
                battery_level INTEGER, usable_battery_level INTEGER, charge_energy_added REAL,
                charger_power REAL, charger_phases INTEGER, fast_charger_present BOOLEAN,
                ideal_battery_range_km REAL, rated_battery_range_km REAL);
            CREATE TABLE xpengmate_import (kind TEXT, source_key TEXT, target_id INTEGER);
            INSERT INTO settings VALUES ('rated');
            INSERT INTO xpengmate_battery VALUES (1, 87.5, '2026-03-01 00:00:00');
            INSERT INTO charging_processes VALUES (
                1, 1, '2026-03-09 10:00:00', '2026-03-09 11:00:00', NULL, NULL, NULL, 30.0, 26.25,
                60, 20, 50, 96.0, 240.0, 96.0, 240.0);
            INSERT INTO charges VALUES (
                1, 1, '2026-03-09 11:00:00', 50, 50, 26.25, 11, 1, 0, 240.0, 240.0);
            """
        )
        self.db.execute("INSERT INTO cars VALUES (1, 'TESTVIN', 0.5, '2026-03-01 00:00:00')")
        for minute, range_km in enumerate(self.RANGES):
            self.db.execute(
                "INSERT INTO positions (car_id, date, battery_level, usable_battery_level,"
                " rated_battery_range_km, ideal_battery_range_km) VALUES (1, ?, 50, 50, ?, ?)",
                (f"2026-03-10 12:0{minute}:00", range_km, range_km),
            )
        self.db.commit()

    def run_backfill(self):
        with mock.patch.object(
            backfill.psycopg, "connect", return_value=_PostgresOnSqliteConnection(self.db)
        ), mock.patch.object(backfill.Backfill, "link_positions_and_locations"):  # its DISTINCT ON has no SQLite form
            backfill.Backfill("postgres://test", "TESTVIN", geocode=False).run(None)

    def ranges(self):
        return self.db.execute(
            "SELECT rated_battery_range_km, ideal_battery_range_km FROM positions"
            " UNION ALL SELECT rated_battery_range_km, ideal_battery_range_km FROM charges"
        ).fetchall()

    def efficiency(self):
        return self.db.execute("SELECT efficiency FROM cars").fetchone()[0]

    def test_ranges_above_the_median_full_range_survive_two_runs_and_the_factor_is_derived(self):
        expected = [(range_km, range_km) for range_km in (*self.RANGES, 240.0)]
        for run in (1, 2):
            with self.subTest(run=run):
                self.run_backfill()
                self.assertEqual(self.ranges(), expected)
                self.assertEqual(self.efficiency(), self.FACTOR)

    def test_only_an_imported_or_an_unclassified_charge_gets_its_type_from_the_power(self):
        # A live three-phase charge at 11 kW and a live DC charge with a low peak, then an import of
        # 11 kW and one without a type.
        live = [(3, 11, 0), (None, 18, 1)]
        for phases, power, fast in [*live, (1, 11, 0), (None, 11, None)]:
            charge = self.db.execute(
                "INSERT INTO charging_processes (car_id, start_date, end_date)"
                " VALUES (1, '2026-03-10 10:00:00', '2026-03-10 11:00:00')"
            ).lastrowid
            self.db.execute(
                "INSERT INTO charges (charging_process_id, charger_phases, charger_power, fast_charger_present)"
                " VALUES (?, ?, ?, ?)",
                (charge, phases, power, fast),
            )
        self.db.execute("INSERT INTO xpengmate_import VALUES ('export-charge', 'export-charge:1', 4)")
        self.db.commit()
        self.run_backfill()
        classified = self.db.execute(
            "SELECT charger_phases, charger_power, fast_charger_present FROM charges"
            " WHERE charging_process_id > 1 ORDER BY charging_process_id"
        ).fetchall()
        self.assertEqual(classified, [*live, (3, 11, 0), (3, 11, 0)])

    def test_before_the_migration_creates_the_battery_table_the_run_leaves_the_factor_and_finishes(self):
        self.db.execute("DROP TABLE xpengmate_battery")
        # The geofence link is the last step of the run.
        self.db.execute("INSERT INTO geofences VALUES (1, 10.0, 20.0, 100, NULL, NULL, NULL)")
        self.db.execute("INSERT INTO positions (id, car_id, latitude, longitude) VALUES (100, 1, 10.0, 20.0)")
        self.db.execute("UPDATE charging_processes SET position_id = 100")
        with self.assertLogs("xpengmate.backfill", "WARNING") as logs:
            self.run_backfill()

        self.assertEqual(self.efficiency(), 0.5)
        self.assertEqual(self.db.execute("SELECT geofence_id FROM charging_processes").fetchone(), (1,))
        self.assertEqual(len(logs.records), 1)

    def test_without_a_battery_row_the_run_leaves_the_factor(self):
        self.db.execute("DELETE FROM xpengmate_battery")
        self.run_backfill()
        self.assertEqual(self.efficiency(), 0.5)

    def test_without_a_capacity_or_a_factor_a_charge_gets_ranges_from_the_median_full_range(self):
        self.db.execute("DELETE FROM xpengmate_battery")
        self.db.execute("UPDATE cars SET efficiency = NULL")
        self.db.execute(
            "INSERT INTO charging_processes (id, car_id, start_battery_level, end_battery_level)"
            " VALUES (2, 1, 20, 70)"
        )
        with mock.patch.object(
            backfill.psycopg, "connect", return_value=_PostgresOnSqliteConnection(self.db)
        ):
            backfill.Backfill("postgres://test", "TESTVIN", geocode=False).fill_charge_ranges_from_soc()
        self.assertEqual(
            self.db.execute(
                "SELECT start_rated_range_km, end_rated_range_km, start_ideal_range_km, end_ideal_range_km"
                " FROM charging_processes WHERE id = 2"
            ).fetchone(),
            (88.0, 308.0, 88.0, 308.0),  # 20% and 70% of 440 km
        )


class GeocoderHostTest(unittest.TestCase):
    def looked_up_url(self, host):
        with mock.patch.object(backfill.psycopg, "connect"):
            job = backfill.Backfill("postgres://test", "TESTVIN", geocode=True)
        answer = io.BytesIO(b'{"display_name": "Somewhere"}')
        with (
            mock.patch.dict("os.environ", {} if host is None else {"NOMINATIM_API_HOST": host}),
            mock.patch.object(backfill.urllib.request, "urlopen", return_value=answer) as urlopen,
        ):
            self.assertEqual(job._reverse_geocode(10.0, 20.0), {"display_name": "Somewhere"})
        return urlopen.call_args.args[0].full_url.split("?")[0]

    def test_a_position_goes_only_to_the_configured_geocoder(self):
        self.assertEqual(self.looked_up_url(" http://nominatim:8080/ "), "http://nominatim:8080/reverse")

    def test_without_a_configured_geocoder_the_public_one_answers(self):
        for host in (None, "", " "):
            with self.subTest(host=host):
                self.assertEqual(self.looked_up_url(host), "https://nominatim.openstreetmap.org/reverse")


class BoundaryGeofenceTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(SCHEMA)
        self.db.execute("INSERT INTO cars VALUES (1, 'TESTVIN')")

    def geofence(self, geofence_id, point, radius, billing="per_kwh", unit=0.10, fee=None):
        self.db.execute(
            "INSERT INTO geofences VALUES (?, ?, ?, ?, ?, ?, ?)",
            (geofence_id, *point, radius, billing, unit, fee),
        )

    def position(self, point):
        return self.db.execute(
            "INSERT INTO positions (latitude, longitude) VALUES (?, ?)", point
        ).lastrowid

    def charge(self, charge_id, point, end=END, geofence=None, cost=None, minutes=90,
               energy=(12.5, 11.0)):
        self.db.execute(
            "INSERT INTO charging_processes VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
            (charge_id, START, end, self.position(point), geofence, cost, *energy, minutes),
        )

    def charge_row(self, *columns):
        return self.db.execute(
            f"SELECT {', '.join(columns)} FROM charging_processes WHERE id = 1"
        ).fetchone()

    def drive(self, drive_id, start_point, end_point, end=END):
        self.db.execute(
            "INSERT INTO drives VALUES (?, 1, ?, ?, ?, ?, NULL, NULL)",
            (drive_id, START, end, self.position(start_point), self.position(end_point)),
        )

    def fill(self):
        return backfill.fill_geofences_and_costs(_PsycopgStyleCursor(self.db.cursor()), 1)

    def test_closed_charge_inside_the_radius_gets_the_geofence_and_the_per_kwh_cost(self):
        self.geofence(1, CENTER, 60, unit=0.10, fee=0.50)
        self.charge(1, NEAR)
        self.fill()
        # GREATEST(used 12.5, added 11.0) * 0.10 + 0.50
        self.assertEqual(self.charge_row("geofence_id", "cost"), (1, 1.75))

    def test_charge_outside_every_geofence_gets_no_geofence_and_no_cost(self):
        self.geofence(1, CENTER, 60)
        self.charge(1, FAR)
        self.assertEqual(self.fill(), [])
        self.assertEqual(self.charge_row("geofence_id", "cost"), (None, None))

    def test_existing_geofence_and_existing_cost_are_kept(self):
        self.geofence(1, CENTER, 60)
        self.geofence(2, FAR, 60, unit=0.20)
        self.charge(1, NEAR, geofence=2)
        self.charge(2, NEAR, cost=9.99)
        self.fill()
        self.assertEqual(
            self.db.execute(
                "SELECT id, geofence_id, cost FROM charging_processes ORDER BY id"
            ).fetchall(),
            [(1, 2, 2.5), (2, 1, 9.99)],
        )

    def test_open_drive_and_open_charge_are_not_touched(self):
        self.geofence(1, CENTER, 60)
        self.charge(1, NEAR, end=None)
        self.drive(1, NEAR, NEAR, end=None)
        self.assertEqual(self.fill(), [])
        self.assertEqual(self.charge_row("geofence_id", "cost"), (None, None))
        self.assertEqual(
            self.db.execute("SELECT start_geofence_id, end_geofence_id FROM drives").fetchall(),
            [(None, None)],
        )

    def test_drive_start_and_end_inside_get_their_geofences(self):
        self.geofence(1, CENTER, 60)
        self.geofence(2, FAR, 60)
        self.drive(1, NEAR, FAR)
        self.drive(2, (11.0, 21.0), NEAR)
        self.fill()
        self.assertEqual(
            self.db.execute(
                "SELECT id, start_geofence_id, end_geofence_id FROM drives ORDER BY id"
            ).fetchall(),
            [(1, 1, 2), (2, None, 1)],
        )

    def test_nearest_of_two_overlapping_geofences_wins(self):
        self.geofence(1, CENTER, 200)
        self.geofence(2, (10.0003, 20.0), 200)
        self.charge(1, NEAR)
        self.fill()
        self.assertEqual(self.charge_row("geofence_id"), (2,))

    def test_point_at_the_radius_is_outside_like_teslamate(self):
        radius = backfill.earth_distance(CENTER, NEAR)
        self.assertAlmostEqual(radius, 22.26, places=2)
        self.geofence(1, CENTER, radius)
        self.charge(1, NEAR)
        self.assertEqual(self.fill(), [])
        self.db.execute("UPDATE geofences SET radius = ?", (math.nextafter(radius, math.inf),))
        self.fill()
        self.assertEqual(self.charge_row("geofence_id"), (1,))

    def test_per_minute_cost_is_the_session_fee_plus_the_price_per_minute(self):
        self.geofence(1, CENTER, 60, billing="per_minute", unit=0.05, fee=1.00)
        self.charge(1, NEAR, minutes=90)
        self.fill()
        self.assertEqual(self.charge_row("cost"), (5.5,))

    def test_per_kwh_charge_without_any_energy_keeps_a_null_cost(self):
        self.geofence(1, CENTER, 60, unit=0.10, fee=0.50)
        self.charge(1, NEAR, energy=(None, None))
        self.fill()
        self.assertEqual(self.charge_row("geofence_id", "cost"), (1, None))

    def test_per_minute_charge_without_a_duration_keeps_a_null_cost(self):
        self.geofence(1, CENTER, 60, billing="per_minute", unit=0.05, fee=1.00)
        self.charge(1, NEAR, minutes=None)
        self.fill()
        self.assertEqual(self.charge_row("geofence_id", "cost"), (1, None))

    def test_geofence_without_prices_leaves_the_cost_null(self):
        self.geofence(1, CENTER, 60, unit=None, fee=None)
        self.charge(1, NEAR)
        self.fill()
        self.assertEqual(self.charge_row("geofence_id", "cost"), (1, None))

    def test_dry_run_runs_with_the_capacity_unset_or_empty(self):
        self.db.commit()
        connection = _PsycopgStyleConnection(self.db)
        arguments = ["--dry-run", "--database-url", "postgres://test", "--vin", "TESTVIN"]
        for environment in ({}, {"XPENG_USABLE_BATTERY_KWH": ""}):
            with self.subTest(environment=environment):
                with mock.patch.dict(backfill.os.environ, environment), \
                        mock.patch.object(backfill.psycopg, "connect", return_value=connection), \
                        contextlib.redirect_stdout(io.StringIO()):
                    if not environment:
                        backfill.os.environ.pop("XPENG_USABLE_BATTERY_KWH", None)
                    self.assertEqual(backfill.main(arguments), 0)

    def test_dry_run_prints_the_changes_and_writes_nothing(self):
        self.geofence(1, CENTER, 60)
        self.charge(1, NEAR)
        self.db.commit()
        output = io.StringIO()
        connection = _PsycopgStyleConnection(self.db)
        arguments = ["--dry-run", "--database-url", "postgres://test", "--vin", "TESTVIN"]
        with mock.patch.object(backfill.psycopg, "connect", return_value=connection), \
                contextlib.redirect_stdout(output):
            self.assertEqual(backfill.main(arguments), 0)
        lines = [line for line in output.getvalue().splitlines() if line.startswith('{"dry_run"')]
        self.assertEqual(
            [(c["table"], c["id"], c["column"], c["value"]) for c in map(json.loads, lines)],
            [("charging_processes", 1, "geofence_id", 1), ("charging_processes", 1, "cost", "1.25")],
        )
        self.assertEqual(self.charge_row("geofence_id", "cost"), (None, None))


if __name__ == "__main__":
    unittest.main()
