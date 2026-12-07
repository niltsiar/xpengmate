import sqlite3
import unittest
from datetime import datetime, timedelta

import battery
from test_repair_drive_gaps import _PsycopgStyleCursor

sqlite3.register_adapter(datetime, lambda value: value.isoformat(" "))
sqlite3.register_converter("TIMESTAMP", lambda raw: datetime.fromisoformat(raw.decode()))

NOW = datetime(2026, 3, 10, 12)


class StoreUsableKwhTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.db.executescript(
            """
            CREATE TABLE xpengmate_battery (car_id INTEGER PRIMARY KEY, usable_kwh REAL NOT NULL,
                                            source TEXT NOT NULL DEFAULT 'setting',
                                            updated_at TIMESTAMP NOT NULL);
            CREATE TABLE drives (id INTEGER PRIMARY KEY, start_date TIMESTAMP);
            CREATE TABLE xpengmate_drive_kwh (drive_id INTEGER, car_id INTEGER, net_kwh REAL,
                                              soc_start INTEGER, soc_end INTEGER, capacity_kwh REAL);
            """
        )
        self.other_car_row = (2, 70.0, "setting", NOW - timedelta(days=3))
        self.db.execute("INSERT INTO xpengmate_battery VALUES (?, ?, ?, ?)", self.other_car_row)
        self.cursor = _PsycopgStyleCursor(self.db.cursor())

    def rows(self):
        return self.db.execute("SELECT * FROM xpengmate_battery ORDER BY car_id").fetchall()

    def store(self, setting_kwh, now=NOW):
        return battery.store_usable_kwh(self.cursor, 1, setting_kwh, now)

    def drive(self, net_kwh, soc_drop, *, car_id=1, capacity=True, days_ago=0):
        drive_id = self.db.execute(
            "INSERT INTO drives (start_date) VALUES (?)", (NOW - timedelta(days=days_ago),)
        ).lastrowid
        self.db.execute(
            "INSERT INTO xpengmate_drive_kwh VALUES (?, ?, ?, 80, ?, ?)",
            (drive_id, car_id, net_kwh, 80 - soc_drop, net_kwh * 100 / soc_drop if capacity else None),
        )

    def measured_drives(self, count):
        # 8.5 kWh per 10% each: 85 kWh per 100%.
        for day in range(count):
            self.drive(8.5, 10, days_ago=day)

    def test_a_valid_value_is_inserted_for_the_car(self):
        self.assertEqual(self.store(87.5), 87.5)
        self.assertEqual(self.rows(), [(1, 87.5, "setting", NOW)])

    def test_a_changed_value_is_updated_with_the_time(self):
        self.store(87.5)
        later = NOW + timedelta(hours=1)
        self.store(90.0, later)
        self.assertEqual(self.rows(), [(1, 90.0, "setting", later)])

    def test_the_same_value_does_not_touch_the_row(self):
        self.store(87.5)
        self.store(87.5, NOW + timedelta(hours=1))
        self.assertEqual(self.rows(), [(1, 87.5, "setting", NOW)])

    def test_no_value_and_no_measured_drives_delete_the_row_of_the_car(self):
        self.store(87.5)
        self.assertIsNone(self.store(None))
        self.assertEqual(self.rows(), [])

    def test_the_rows_of_other_cars_are_deleted_with_a_value_and_without_one(self):
        self.measured_drives(10)
        for value in (87.5, None):
            with self.subTest(value=value):
                self.db.execute("INSERT OR REPLACE INTO xpengmate_battery VALUES (?, ?, ?, ?)", self.other_car_row)
                self.store(value)
                self.assertNotIn(self.other_car_row, self.rows())

    def test_without_a_setting_ten_measured_drives_give_the_usable_now_capacity(self):
        # Usable (now) over the latest 100 drives with a capacity: the newest 9.0 and 99 of the 8.5.
        self.measured_drives(100)
        self.drive(9.0, 10, days_ago=-1)
        self.drive(1.0, 10, capacity=False)
        self.drive(1.0, 10, car_id=2)
        expected = (99 * 8.5 + 9.0) * 100 / 1000
        self.assertEqual(self.store(None), expected)
        self.assertEqual(self.rows(), [(1, expected, "measured", NOW)])

    def test_without_a_setting_nine_measured_drives_give_no_row(self):
        self.measured_drives(9)
        self.drive(1.0, 10, capacity=False)
        self.assertIsNone(self.store(None))
        self.assertEqual(self.rows(), [])

    def test_a_cleared_setting_becomes_the_measured_capacity(self):
        self.measured_drives(10)
        self.store(87.5)
        later = NOW + timedelta(hours=1)
        self.assertEqual(self.store(None, later), 85.0)
        self.assertEqual(self.rows(), [(1, 85.0, "measured", later)])

    def test_a_setting_equal_to_the_measured_capacity_rewrites_the_source(self):
        self.measured_drives(10)
        self.store(None)
        later = NOW + timedelta(hours=1)
        self.store(85.0, later)
        self.assertEqual(self.rows(), [(1, 85.0, "setting", later)])


class DeriveEfficiencyTest(unittest.TestCase):
    OLD = "2026-03-01 00:00:00"
    # (battery level, rated range, ideal range): full ranges 420, 437.5, 440, 450, 480 km.
    GOOD = [
        (100, 420.0, 462.0),
        (80, 350.0, 385.0),
        (50, 220.0, 242.0),
        (40, 180.0, 198.0),
        (20, 96.0, 105.6),
    ]

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(
            """
            CREATE TABLE cars (id INTEGER PRIMARY KEY, efficiency REAL, updated_at TIMESTAMP);
            CREATE TABLE settings (preferred_range TEXT);
            CREATE TABLE xpengmate_battery (car_id INTEGER PRIMARY KEY, usable_kwh REAL NOT NULL,
                                            updated_at TIMESTAMP NOT NULL);
            CREATE TABLE positions (
                id INTEGER PRIMARY KEY, car_id INTEGER, date TIMESTAMP, battery_level INTEGER,
                rated_battery_range_km REAL, ideal_battery_range_km REAL);
            INSERT INTO settings VALUES ('rated');
            INSERT INTO xpengmate_battery VALUES (1, 87.5, '2026-03-01 00:00:00');
            """
        )
        self.db.execute("INSERT INTO cars VALUES (1, 0.5, ?)", (self.OLD,))
        self.db.execute("INSERT INTO cars VALUES (2, 0.5, ?)", (self.OLD,))
        for level, rated, ideal in self.GOOD:
            self.position(1, level, rated, ideal)
        # Ignored: SoC below 15, a full range above 1200 and below 100, no range, another car.
        self.position(1, 10, 80.0, 88.0)
        self.position(1, 100, 1300.0, 1300.0)
        self.position(1, 100, 90.0, 90.0)
        self.position(1, 100, None, None)
        self.position(2, 100, 300.0, 300.0)

    def position(self, car_id, level, rated, ideal):
        self.db.execute(
            "INSERT INTO positions (car_id, date, battery_level, rated_battery_range_km,"
            " ideal_battery_range_km) VALUES (?, ?, ?, ?, ?)",
            (car_id, "2026-03-10 12:00:00", level, rated, ideal),
        )

    def derive(self):
        return battery.derive_efficiency(_PsycopgStyleCursor(self.db.cursor()), 1)

    def car(self, car_id=1):
        return self.db.execute(
            "SELECT efficiency, updated_at FROM cars WHERE id = ?", (car_id,)
        ).fetchone()

    def test_the_factor_is_the_rows_usable_kwh_over_the_median_full_range(self):
        self.assertEqual(self.derive(), 0.198864)  # 87.5 / 440
        efficiency, updated_at = self.car()
        self.assertEqual(efficiency, 0.198864)
        self.assertNotEqual(updated_at, self.OLD)
        self.assertEqual(self.car(2), (0.5, self.OLD))
        self.db.execute("UPDATE xpengmate_battery SET usable_kwh = 80.0")
        self.assertEqual(self.derive(), 0.181818)  # 80 / 440

    def test_an_ideal_preferred_range_reads_the_ideal_column(self):
        self.db.execute("UPDATE settings SET preferred_range = 'ideal'")
        self.assertEqual(self.derive(), 0.180785)  # 87.5 / 484

    def test_charge_ranges_do_not_move_the_factor(self):
        self.db.executescript(
            """
            CREATE TABLE charging_processes (
                id INTEGER PRIMARY KEY, car_id INTEGER, start_battery_level INTEGER,
                start_rated_range_km REAL, start_ideal_range_km REAL);
            CREATE TABLE charges (
                id INTEGER PRIMARY KEY, charging_process_id INTEGER, usable_battery_level INTEGER,
                rated_battery_range_km REAL, ideal_battery_range_km REAL);
            INSERT INTO charging_processes VALUES (1, 1, 100, 150.0, 150.0), (2, 1, 100, 150.0, 150.0);
            INSERT INTO charges VALUES (1, 1, 100, 150.0, 150.0), (2, 1, 100, 150.0, 150.0),
                                       (3, 2, 100, 150.0, 150.0), (4, 2, 100, 150.0, 150.0);
            """
        )
        self.assertEqual(self.derive(), 0.198864)

    def test_an_unchanged_factor_does_not_rewrite_the_row(self):
        self.db.execute("UPDATE cars SET efficiency = 0.198864 WHERE id = 1")
        self.assertEqual(self.derive(), 0.198864)
        self.assertEqual(self.car(), (0.198864, self.OLD))

    def test_without_samples_nothing_is_written_and_none_returned(self):
        self.db.execute("UPDATE positions SET battery_level = 14")
        self.assertIsNone(self.derive())
        self.assertEqual(self.car(), (0.5, self.OLD))

    def test_without_a_battery_row_nothing_is_written_and_none_returned(self):
        self.db.execute("DELETE FROM xpengmate_battery")
        self.assertIsNone(self.derive())
        self.assertEqual(self.car(), (0.5, self.OLD))


if __name__ == "__main__":
    unittest.main()
