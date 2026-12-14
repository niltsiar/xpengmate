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
                                            updated_at TIMESTAMP NOT NULL);
            """
        )
        self.other_car_row = (2, 70.0, NOW - timedelta(days=3))
        self.db.execute("INSERT INTO xpengmate_battery VALUES (?, ?, ?)", self.other_car_row)
        self.cursor = _PsycopgStyleCursor(self.db.cursor())

    def rows(self):
        return self.db.execute("SELECT * FROM xpengmate_battery ORDER BY car_id").fetchall()

    def test_a_valid_value_is_inserted_for_the_car(self):
        battery.store_usable_kwh(self.cursor, 1, 87.5, NOW)
        self.assertEqual(self.rows(), [(1, 87.5, NOW)])

    def test_a_changed_value_is_updated_with_the_time(self):
        battery.store_usable_kwh(self.cursor, 1, 87.5, NOW)
        later = NOW + timedelta(hours=1)
        battery.store_usable_kwh(self.cursor, 1, 90.0, later)
        self.assertEqual(self.rows(), [(1, 90.0, later)])

    def test_the_same_value_does_not_touch_the_row(self):
        battery.store_usable_kwh(self.cursor, 1, 87.5, NOW)
        battery.store_usable_kwh(self.cursor, 1, 87.5, NOW + timedelta(hours=1))
        self.assertEqual(self.rows(), [(1, 87.5, NOW)])

    def test_no_value_deletes_the_row_of_the_car(self):
        battery.store_usable_kwh(self.cursor, 1, 87.5, NOW)
        battery.store_usable_kwh(self.cursor, 1, None, NOW)
        self.assertEqual(self.rows(), [])

    def test_the_rows_of_other_cars_are_deleted_with_a_value_and_without_one(self):
        for value in (87.5, None):
            with self.subTest(value=value):
                self.db.execute("INSERT OR REPLACE INTO xpengmate_battery VALUES (?, ?, ?)", self.other_car_row)
                battery.store_usable_kwh(self.cursor, 1, value, NOW)
                self.assertNotIn(self.other_car_row, self.rows())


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
