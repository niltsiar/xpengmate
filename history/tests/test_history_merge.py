import os
import sqlite3
import unittest
from datetime import datetime
from unittest import mock

import api_import
import import_history
from test_export_import import _Connection

sqlite3.register_adapter(datetime, lambda value: value.isoformat(" "))
sqlite3.register_converter("TIMESTAMP", lambda raw: datetime.fromisoformat(raw.decode()))

VIN = "TESTVIN0000000001"
OTHER_VIN = "TESTVIN0000000002"
TABLES = (
    "cars", "drives", "positions", "charging_processes", "charges", "states",
    "xpengmate_drive_energy", "xpengmate_import",
)

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE car_settings (id INTEGER PRIMARY KEY);
CREATE TABLE cars (
    id INTEGER PRIMARY KEY, eid INTEGER, vid INTEGER, vin TEXT, name TEXT, model TEXT, trim_badging TEXT,
    marketing_name TEXT, inserted_at TIMESTAMP, updated_at TIMESTAMP, settings_id INTEGER,
    display_priority INTEGER);
CREATE TABLE drives (
    id INTEGER PRIMARY KEY, car_id INTEGER, start_date TIMESTAMP, end_date TIMESTAMP, distance REAL,
    duration_min INTEGER, start_km REAL, end_km REAL, speed_max INTEGER,
    start_position_id INTEGER, end_position_id INTEGER, start_address_id INTEGER, end_address_id INTEGER,
    start_geofence_id INTEGER, end_geofence_id INTEGER, start_ideal_range_km REAL, end_ideal_range_km REAL,
    start_rated_range_km REAL, end_rated_range_km REAL);
CREATE TABLE positions (
    id INTEGER PRIMARY KEY, car_id INTEGER, drive_id INTEGER REFERENCES drives ON DELETE SET NULL,
    date TIMESTAMP, latitude REAL, longitude REAL, speed INTEGER, elevation INTEGER, battery_level INTEGER,
    tpms_pressure_fl REAL, tpms_pressure_fr REAL, tpms_pressure_rl REAL, tpms_pressure_rr REAL);
CREATE TABLE geofences (
    id INTEGER PRIMARY KEY, name TEXT, latitude REAL, longitude REAL, billing_type TEXT, cost_per_unit REAL,
    session_fee REAL, inserted_at TIMESTAMP, updated_at TIMESTAMP);
CREATE TABLE charging_processes (
    id INTEGER PRIMARY KEY, car_id INTEGER, geofence_id INTEGER, start_date TIMESTAMP, end_date TIMESTAMP,
    charge_energy_added REAL, charge_energy_used REAL, start_battery_level INTEGER,
    end_battery_level INTEGER, duration_min INTEGER, start_ideal_range_km REAL, end_ideal_range_km REAL,
    start_rated_range_km REAL, end_rated_range_km REAL,
    position_id INTEGER REFERENCES positions, cost REAL);
CREATE TABLE charges (
    id INTEGER PRIMARY KEY, charging_process_id INTEGER REFERENCES charging_processes ON DELETE CASCADE,
    date TIMESTAMP, battery_level INTEGER, usable_battery_level INTEGER, charge_energy_added REAL,
    charger_power INTEGER, charger_actual_current INTEGER, charger_voltage INTEGER, charger_phases INTEGER,
    ideal_battery_range_km REAL, rated_battery_range_km REAL, fast_charger_present BOOLEAN);
CREATE TABLE states (
    id INTEGER PRIMARY KEY, car_id INTEGER, state TEXT, start_date TIMESTAMP, end_date TIMESTAMP);
CREATE TABLE xpengmate_drive_energy (
    drive_id INTEGER PRIMARY KEY REFERENCES drives ON DELETE CASCADE,
    energy_used_kwh REAL, energy_recovered_kwh REAL);
"""


def at(hour, minute=0):
    return datetime(2026, 3, 5, hour, minute)


def iso(moment):
    return moment.isoformat() + "Z"


def trip(start, end, km=10.0):
    return {"vin": VIN, "started_at": iso(start), "ended_at": iso(end), "distance_km": km,
            "duration_seconds": (end - start).total_seconds()}


def session(start, end, energy=20.0, **fields):
    return {"vin": VIN, "id": "s1", "started_at": iso(start), "ended_at": iso(end), "energy_dc_kwh": energy,
            "soc_start": 40, "soc_end": 60, "range_start_km": 200, "range_end_km": 300, **fields}


def point(when):
    return {"vin": VIN, "recorded_at": iso(when), "latitude": 13.0, "longitude": 35.0, "speed_kmh": 50}


def tyres(when, bar):
    return {"vin": VIN, "recorded_at": iso(when), "front_left_bar": bar, "front_right_bar": bar,
            "rear_left_bar": bar, "rear_right_bar": bar}


def span(state, start, end):
    return {"vin": VIN, "state": state, "started_at": iso(start), "ended_at": iso(end)}


def curve(*samples):
    return {"vin": VIN, "id": "s1", "samples": [
        {"t_seconds": seconds, "power_kw": 7, "soc_pct": soc, "pack_volt_v": 400, "pack_amp_a": amp}
        for seconds, soc, amp in samples
    ]}


class _MergeCase(unittest.TestCase):
    """Runs ``api_import`` against a fake source; every statement uses %s placeholders."""

    def setUp(self):
        db = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        self.locks = []
        db.create_function("pg_advisory_lock", 1, self.locks.append)
        db.create_function("now", 0, lambda: datetime.now().isoformat(" "))
        self.conn = _Connection(db)
        for patch in (
            mock.patch.object(import_history.psycopg, "connect", lambda *args, **kwargs: self.conn),
            mock.patch.object(import_history, "SCHEMA_CONCESSION", "SELECT 1"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def sync(self, trips=(), sessions=(), positions=(), tyre_pressures=(), charge_curves=(), state_spans=(),
             vin=VIN):
        source = mock.Mock(requests=0)
        for name, rows in (("trips", trips), ("charging_sessions", sessions), ("positions", positions),
                           ("tyre_pressures", tyre_pressures), ("charge_curves", charge_curves),
                           ("state_spans", state_spans)):
            getattr(source, name).return_value = [{**row, "vin": vin} for row in rows]
        environment = {"XPENGMATE_DATABASE_URL": "postgresql://test", "XPENG_VIN": vin,
                       "EVCONDUIT_API_URL": "https://example.invalid", "EVCONDUIT_API_KEY": "key"}
        with mock.patch.dict(os.environ, environment), \
                mock.patch.object(api_import, "XpengDataApi", return_value=source):
            self.assertEqual(api_import.run(), 0)

    def sql(self, query, *params):
        with self.conn.cursor() as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall() if query.startswith("SELECT") or "RETURNING" in query else []
        self.conn.commit()
        return rows

    def insert(self, table, **values):
        """A row that this importer did not write; returns its id."""
        values.setdefault("car_id", self.car_id())
        return self.sql(
            f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))}) RETURNING id",
            *values.values(),
        )[0][0]

    def export_row(self, table, kind, start, end, **values):
        row_id = self.insert(table, start_date=start, end_date=end, **values)
        self.sql("INSERT INTO xpengmate_import (kind, source_key, target_id) VALUES (%s, %s, %s)",
                 kind, f"{kind}:{start.isoformat()}", row_id)
        return row_id

    def car_id(self, vin=VIN):
        return self.sql("SELECT id FROM cars WHERE vin = %s", vin)[0][0]

    def windows(self, table):
        return self.sql(f"SELECT start_date, end_date FROM {table} ORDER BY start_date, id")

    def snapshot(self):
        order = {"xpengmate_import": "kind, source_key", "xpengmate_drive_energy": "drive_id"}
        return {name: self.sql(f"SELECT * FROM {name} ORDER BY {order.get(name, 'id')}") for name in TABLES}


class MergeTest(_MergeCase):
    def test_a_second_sync_changes_nothing_that_the_user_the_logger_or_an_export_wrote(self):
        source = {
            "trips": [trip(at(8), at(8, 30)), trip(at(12), at(12, 30)), trip(at(14), at(14, 30))],
            "sessions": [session(at(9), at(10)), session(at(16), at(17))],
            "positions": [point(at(8, 10)), point(at(9, 5))],
            "tyre_pressures": [tyres(at(8), 2.4), tyres(at(12), 2.2)],
            "charge_curves": [curve((0, 40, 17), (1800, 50, 17), (3600, 60, 17))],
            "state_spans": [span("online", at(8), at(10)), span("asleep", at(10), at(12))],
        }
        self.sync(**{**source, "trips": source["trips"][:1], "sessions": source["sessions"][:1]})
        drive_id, = self.sql("SELECT id FROM drives")[0]
        position_id, = self.sql("SELECT id FROM positions WHERE date = %s", at(9, 5))[0]
        self.sql("UPDATE charging_processes SET cost = 12.5")
        self.sql("UPDATE positions SET battery_level = 55")
        self.sql("INSERT INTO xpengmate_drive_energy (drive_id, energy_used_kwh, energy_recovered_kwh)"
                 " VALUES (%s, 3.5, 0.5)", drive_id)
        live_id = self.insert("drives", start_date=at(12, 5), end_date=at(12, 31), distance=11.0)
        self.insert("positions", date=at(12, 10), latitude=13.0, longitude=35.0, drive_id=live_id,
                    tpms_pressure_fl=2.7)
        self.sql("UPDATE positions SET drive_id = %s WHERE id = %s", live_id, position_id)
        self.export_row("drives", "export-drive", at(14, 1), at(14, 29), distance=9.0)
        self.export_row("charging_processes", "export-charge", at(16), at(17), position_id=position_id)
        before = self.snapshot()

        self.sync(**{**source, "positions": [*source["positions"], point(at(12, 10))]})

        self.assertEqual(self.snapshot(), before)
        self.assertEqual([len(before[name]) for name in ("drives", "charging_processes", "charges", "states")],
                         [3, 2, 3, 2])

    def test_an_error_in_the_middle_of_the_write_leaves_the_old_history(self):
        self.sync([trip(at(8), at(8, 30))], [session(at(9), at(10))])
        before = self.snapshot()
        with mock.patch.object(import_history.Store, "import_tyre_pressures", side_effect=RuntimeError("broke")), \
                self.assertRaises(RuntimeError):
            self.sync([trip(at(8), at(8, 40)), trip(at(11), at(12))], positions=[point(at(11, 5))])
        self.assertEqual(self.snapshot(), before)

    def test_a_supabase_error_leaves_the_old_history(self):
        self.sync([trip(at(8), at(8, 30))])
        before = self.snapshot()
        source = mock.Mock()
        source.trips.side_effect = RuntimeError("503")
        with mock.patch.object(import_history, "Evconduit", return_value=source), self.assertRaises(RuntimeError):
            import_history.main(["--database-url", "postgresql://test", "--vin", VIN])
        self.assertEqual(self.snapshot(), before)

    def test_a_row_that_ended_later_takes_the_source_columns_and_keeps_its_id_and_cost(self):
        self.sync([trip(at(8), at(8, 10), 4.0)], [session(at(9), at(9, 30), 10.0)],
                  charge_curves=[curve((0, 40, 17), (1800, 50, 17))])
        ids = self.sql("SELECT d.id, c.id FROM drives d, charging_processes c")
        self.sql("UPDATE charging_processes SET cost = 12.5")
        self.sync([trip(at(8), at(8, 30), 15.0)], [session(at(9), at(10), 20.0, soc_end=None)],
                  charge_curves=[curve((0, 40, 17), (1800, 50, 17), (3600, 60, 17))])
        self.assertEqual(self.sql("SELECT d.id, c.id FROM drives d, charging_processes c"), ids)
        self.assertEqual(self.sql("SELECT end_date, distance, duration_min FROM drives"), [(at(8, 30), 15.0, 30)])
        self.assertEqual(
            self.sql("SELECT end_date, charge_energy_added, end_battery_level, cost FROM charging_processes"),
            [(at(10), 20.0, 60, 12.5)],
        )
        self.assertEqual(self.sql("SELECT count(*) FROM charges"), [(3,)])

    def test_a_drive_whose_end_the_gap_repair_moved_keeps_that_end(self):
        self.sync([trip(at(8), at(8, 30))])
        drive_id, = self.sql("SELECT id FROM drives")[0]
        self.sql("UPDATE drives SET end_date = %s, distance = 14", at(8, 40))
        self.sql("INSERT INTO xpengmate_drive_repairs (car_id, drive_id, kind, km_from, km_to, estimated, created_at)"
                 " VALUES (%s, %s, 'extended_end', 10, 14, %s, %s)", self.car_id(), drive_id, True, at(9))
        for start in (at(8), at(7, 55)):
            self.sync([trip(start, at(8, 30))])
            self.assertEqual(self.sql("SELECT start_date, end_date, distance FROM drives"),
                             [(at(8), at(8, 40), 14.0)])

    def test_a_new_record_that_overlaps_an_open_live_row_is_skipped(self):
        self.sync()
        self.insert("drives", start_date=at(7, 58))
        self.insert("charging_processes", start_date=at(10, 58))
        self.sync([trip(at(8), at(8, 30)), trip(at(7), at(7, 30))], [session(at(11), at(12))])
        self.assertEqual(self.windows("drives"), [(at(7), at(7, 30)), (at(7, 58), None)])
        self.assertEqual(self.windows("charging_processes"), [(at(10, 58), None)])

    def test_an_open_row_that_a_later_row_follows_does_not_block_what_comes_after(self):
        self.sync()
        self.insert("drives", start_date=at(7))
        self.insert("drives", start_date=at(9), end_date=at(10))
        self.sync([trip(at(8), at(8, 30)), trip(at(11), at(12))])
        self.assertEqual(self.windows("drives"), [(at(7), None), (at(9), at(10)), (at(11), at(12))])

    def test_a_corrected_start_keeps_the_row_and_its_cost(self):
        self.sync([trip(at(8), at(8, 30)), trip(at(9), at(10))], [session(at(11), at(12))])
        ids = self.sql("SELECT id FROM drives ORDER BY id") + self.sql("SELECT id FROM charging_processes")
        self.sql("UPDATE charging_processes SET cost = 12.5")
        source = [trip(at(7, 55), at(8, 30)), trip(at(9), at(10))], [session(at(11, 5), at(12))]
        for _run in range(2):
            self.sync(*source)
            self.assertEqual(self.windows("drives"), [(at(7, 55), at(8, 30)), (at(9), at(10))])
            self.assertEqual(self.sql("SELECT start_date, end_date, cost FROM charging_processes"),
                             [(at(11, 5), at(12), 12.5)])
            self.assertEqual(self.sql("SELECT id FROM drives ORDER BY id")
                             + self.sql("SELECT id FROM charging_processes"), ids)

    def test_a_moved_end_drops_the_place_of_the_old_end_and_the_points_outside(self):
        points = [point(at(8, 5)), point(at(8, 25))]
        self.sync([trip(at(8), at(8, 30))], positions=points)
        first, last = (row[0] for row in self.sql("SELECT id FROM positions ORDER BY date"))
        drive_id, = self.sql("SELECT id FROM drives")[0]
        self.sql("UPDATE drives SET start_position_id = %s, end_position_id = %s", first, last)
        self.sync([trip(at(8), at(8, 20))], positions=points)
        self.assertEqual(self.sql("SELECT start_position_id, end_position_id FROM drives"), [(first, None)])
        self.assertEqual(self.sql("SELECT drive_id FROM positions ORDER BY date"), [(drive_id,), (None,)])

    def test_a_typed_cost_moves_to_the_charge_that_stays(self):
        self.sync()
        for joined in (session(at(7, 59), at(10)), session(at(8), at(10))):
            with self.subTest("the source joins two charges", start=joined["started_at"]):
                self.sql("DELETE FROM charging_processes")
                self.sql("DELETE FROM xpengmate_import")
                self.sync(sessions=[session(at(8), at(9)), session(at(9, 30), at(10))])
                self.sql("UPDATE charging_processes SET cost = 12.5 WHERE start_date = %s", at(9, 30))
                self.sync(sessions=[joined])
                self.assertEqual(self.sql("SELECT end_date, cost FROM charging_processes"), [(at(10), 12.5)])
        copies = [session(at(11), at(11, 20)), session(at(11, 30), at(12))]
        self.sync(sessions=copies)
        self.sql("UPDATE charging_processes SET cost = 3 WHERE start_date = %s", at(11))
        self.sql("UPDATE charging_processes SET cost = 4 WHERE start_date = %s", at(11, 30))
        self.export_row("charging_processes", "export-charge", at(11), at(12), charge_energy_added=20,
                        geofence_id=self.geofence(), cost=5)
        self.sync(sessions=copies)
        self.assertEqual(self.sql("SELECT cost FROM charging_processes WHERE start_date > %s", at(10, 30)), [(7,)])

    def geofence(self):
        return self.sql(
            "INSERT INTO geofences (name, latitude, longitude, billing_type, cost_per_unit, inserted_at, updated_at)"
            " VALUES ('home', 13, 35, 'per_kwh', 0.25, %s, %s) RETURNING id", at(1), at(1))[0][0]

    def test_an_automatic_cost_is_dropped_when_the_energy_grows(self):
        self.sync(sessions=[session(at(9), at(9, 30), 10.0)])
        self.sql("UPDATE charging_processes SET geofence_id = %s, cost = 2.5", self.geofence())
        self.sync(sessions=[session(at(9), at(9, 30), 10.0)])
        self.assertEqual(self.sql("SELECT cost FROM charging_processes"), [(2.5,)])
        self.sync(sessions=[session(at(9), at(9, 30), 10.0, energy_input_kwh=11.0)])
        self.assertEqual(self.sql("SELECT charge_energy_used, cost FROM charging_processes"), [(11.0, None)])
        self.sql("UPDATE charging_processes SET cost = 2.75")
        self.sync(sessions=[session(at(9), at(10), 20.0)])
        self.assertEqual(self.sql("SELECT charge_energy_added, cost FROM charging_processes"), [(20.0, None)])

    def test_a_value_that_the_source_adds_later_fills_only_an_empty_column(self):
        self.sync([trip(at(8), at(8, 30), None)], [session(at(9), at(10), None, soc_end=None)])
        self.sql("UPDATE charging_processes SET end_battery_level = 61")
        self.sync([trip(at(8), at(8, 30), 15.0)], [session(at(9), at(10), 20.0)])
        self.assertEqual(self.sql("SELECT distance FROM drives"), [(15.0,)])
        self.assertEqual(self.sql("SELECT charge_energy_added, end_battery_level FROM charging_processes"),
                         [(20.0, 61)])

    def test_neighbours_that_share_a_second_are_two_drives(self):
        self.sync()
        self.insert("drives", start_date=at(8, 59), end_date=at(9, 40))
        for _run in range(2):
            self.sync([trip(at(8), at(9))])
            self.assertEqual(self.windows("drives"), [(at(8), at(9)), (at(8, 59), at(9, 40))])

    def test_a_late_point_and_a_moved_end_drop_what_the_old_end_gave(self):
        self.sync([trip(at(8), at(9))], positions=[point(at(8, 5)), point(at(8, 20))])
        first, last = (row[0] for row in self.sql("SELECT id FROM positions ORDER BY date"))
        drive_id, = self.sql("SELECT id FROM drives")[0]
        self.sql("UPDATE drives SET start_position_id = %s, end_position_id = %s, end_km = 1010", first, last)
        self.sql("INSERT INTO xpengmate_drive_energy (drive_id, energy_used_kwh, energy_recovered_kwh)"
                 " VALUES (%s, 3.5, 0.5)", drive_id)
        self.sync([trip(at(8), at(9))], positions=[point(at(8, 55))])
        self.assertEqual(self.sql("SELECT start_position_id, end_position_id, end_km FROM drives"),
                         [(first, None, None)])
        self.assertEqual(self.sql("SELECT count(*) FROM xpengmate_drive_energy"), [(1,)])
        self.sql("UPDATE drives SET end_km = 1020")
        self.sync([trip(at(8), at(9, 30))])
        self.assertEqual(self.sql("SELECT end_km FROM drives"), [(None,)])
        self.assertEqual(self.sql("SELECT count(*) FROM xpengmate_drive_energy"), [(0,)])

    def test_an_offline_state_of_the_app_blocks_no_state_of_the_source(self):
        self.sync()
        self.insert("states", state="offline", start_date=at(8))
        for _run in range(2):
            self.sync(state_spans=[span("online", at(9), at(10)), span("asleep", at(10), at(12))])
            self.assertEqual(self.sql("SELECT state FROM states ORDER BY start_date"),
                             [("offline",), ("online",), ("asleep",)])
            self.sql("UPDATE states SET end_date = %s WHERE state = 'offline'", at(13))

    def test_a_supabase_sync_is_stored_also_without_an_export_zip_in_the_directory(self):
        source = mock.Mock()
        source.trips.return_value = [trip(at(8), at(8, 30))]
        for name in ("charging_sessions", "positions", "tyre_pressures"):
            getattr(source, name).return_value = []
        with mock.patch.object(import_history, "Evconduit", return_value=source):
            self.assertEqual(import_history.main(
                ["--database-url", "postgresql://test", "--vin", VIN, "--export-zip", "/nonexistent"]), 0)
        self.assertEqual(self.windows("drives"), [(at(8), at(8, 30))])

    def test_a_row_that_the_source_no_longer_lists_is_kept(self):
        self.sync([trip(at(8), at(8, 30))], [session(at(9), at(10))], state_spans=[span("online", at(8), at(10))])
        before = self.snapshot()
        self.sync([trip(at(11), at(12))])
        self.assertEqual(self.windows("drives"), [(at(8), at(8, 30)), (at(11), at(12))])
        after = self.snapshot()
        for table in ("charging_processes", "states"):
            self.assertEqual(after[table], before[table])

    def test_an_imported_copy_of_a_live_or_export_row_is_removed_and_a_neighbour_stays(self):
        source = [trip(at(8), at(8, 30)), trip(at(9), at(9, 30)), trip(at(11), at(12))]
        self.sync(source, [session(at(13), at(14))])
        self.export_row("drives", "export-drive", at(8, 1), at(8, 29))
        self.insert("drives", start_date=at(9, 1), end_date=at(9, 29))
        # The gap repair starts a drive at the exact end of the previous one.
        self.insert("drives", start_date=at(12), end_date=at(12, 10))
        self.export_row("charging_processes", "export-charge", at(13), at(14))
        for _run in range(2):
            self.sync(source, [session(at(13), at(14))])
            self.assertEqual(self.windows("drives"), [(at(8, 1), at(8, 29)), (at(9, 1), at(9, 29)),
                                                      (at(11), at(12)), (at(12), at(12, 10))])
            self.assertEqual(self.windows("charging_processes"), [(at(13), at(14))])

    def test_a_drive_that_the_user_deleted_does_not_come_back(self):
        source = {"trips": [trip(at(8), at(8, 30))], "positions": [point(at(8, 10))]}
        self.sync(**source)
        self.sql("DELETE FROM drives")
        self.sync(**source)
        self.assertEqual(self.windows("drives"), [])
        self.assertEqual(self.sql("SELECT date, drive_id FROM positions"), [(at(8, 10), None)])

    def test_a_drive_that_arrives_after_its_positions_gets_them(self):
        points = [point(at(8, 10)), point(at(8, 45))]
        self.sync(positions=points)
        self.sync([trip(at(8), at(8, 30))], positions=points)
        drive_id, = self.sql("SELECT id FROM drives")[0]
        self.assertEqual(self.sql("SELECT date, drive_id FROM positions ORDER BY date"),
                         [(at(8, 10), drive_id), (at(8, 45), None)])

    def test_states_share_boundaries_and_follow_new_activity(self):
        self.sync(state_spans=[span("online", at(8), at(9)), span("asleep", at(9), at(12))])
        self.insert("states", state="online", start_date=at(14), end_date=at(15))
        self.sync(state_spans=[span("online", at(8), at(10)), span("asleep", at(10), at(14)),
                               span("online", at(14, 30), at(16))])
        self.assertEqual(self.sql("SELECT state, start_date, end_date FROM states ORDER BY start_date"),
                         [("online", at(8), at(10)), ("asleep", at(10), at(14)), ("online", at(14), at(15))])

    def test_a_curve_replaces_the_one_synthetic_sample_and_a_missing_current_stays_null(self):
        self.sync(sessions=[session(at(9), at(10))])
        process_id, = self.sql("SELECT id FROM charging_processes")[0]
        self.sql("INSERT INTO charges (charging_process_id, date, charge_energy_added, charger_power,"
                 " ideal_battery_range_km) VALUES (%s, %s, 20, 7, 300)", process_id, at(10))
        self.sync(sessions=[session(at(9), at(10))], charge_curves=[curve((0, 40, -17), (3600, 60, None))])
        self.assertEqual(
            self.sql("SELECT date, battery_level, charger_actual_current FROM charges ORDER BY date"),
            [(at(9), 40, 17), (at(10), 60, None)],
        )

    def test_a_tyre_reading_goes_only_to_a_position_without_pressures(self):
        self.sync(positions=[point(at(8, 10)), point(at(13))])
        self.insert("positions", date=at(8, 20), latitude=13.0, longitude=35.0, tpms_pressure_rl=2.7)
        self.sync(tyre_pressures=[tyres(at(7, 30), 2.2), tyres(at(8), 2.4)])
        self.assertEqual(
            [(when, *(None if bar is None else float(bar) for bar in bars)) for when, *bars in
             self.sql("SELECT date, tpms_pressure_fl, tpms_pressure_rl FROM positions ORDER BY date")],
            [(at(8, 10), 2.4, 2.4), (at(8, 20), None, 2.7), (at(13), None, None)],
        )

    def test_a_sync_of_another_car_leaves_the_first_car_alone(self):
        self.sync([trip(at(8), at(8, 30))])
        self.sync([trip(at(8), at(8, 30))], vin=OTHER_VIN)
        self.assertEqual(self.sql("SELECT car_id FROM drives ORDER BY id"),
                         [(self.car_id(),), (self.car_id(OTHER_VIN),)])

    def test_a_new_car_row_names_no_model(self):
        self.sync()
        self.assertEqual(self.sql("SELECT vin, model, trim_badging, marketing_name FROM cars"),
                         [(VIN, None, None, None)])


class LockTest(_MergeCase):
    def test_the_sync_holds_the_drives_lock_during_the_write(self):
        held = []
        with mock.patch.object(import_history.Store, "merge", lambda *args: held.extend(self.locks)):
            self.sync()
        self.assertEqual(held, [import_history.repair_drive_gaps.DRIVES_LOCK_KEY])


if __name__ == "__main__":
    unittest.main()
