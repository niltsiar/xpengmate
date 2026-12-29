import sqlite3
import unittest
from datetime import datetime, timedelta

import split_charge_energy as splitter

sqlite3.register_adapter(datetime, lambda value: value.isoformat(" "))
sqlite3.register_converter("TIMESTAMP", lambda raw: datetime.fromisoformat(raw.decode()))

USABLE_KWH = 87.5
NOW = datetime(2026, 3, 10, 12)


class _PsycopgStyleCursor:
    """Lets the psycopg-style %s queries run on SQLite."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=()):
        self._cursor.execute(sql.replace("%s", "?"), params)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    @property
    def description(self):
        return self._cursor.description


class SocEnergyTest(unittest.TestCase):
    def test_level_difference_of_the_usable_capacity_rounded_to_two_decimals(self):
        self.assertEqual(splitter.soc_energy_kwh(40, 50, 87.5), 8.75)
        self.assertEqual(splitter.soc_energy_kwh(10, 13, 87.4), 2.62)

    def test_a_falling_level_adds_nothing(self):
        self.assertEqual(splitter.soc_energy_kwh(50, 45, 87.5), 0)

    def test_a_missing_level_gives_none(self):
        self.assertIsNone(splitter.soc_energy_kwh(None, 50, 87.5))
        self.assertIsNone(splitter.soc_energy_kwh(40, None, 87.5))


class ParseUsableKwhTest(unittest.TestCase):
    def test_only_a_positive_number_with_a_point_or_comma_decimal_is_configured(self):
        self.assertEqual(splitter.parse_usable_kwh("87.5"), 87.5)
        self.assertEqual(splitter.parse_usable_kwh(" 80,5 "), 80.5)
        for value in (None, "", "abc", 0, "-3", "nan"):
            self.assertIsNone(splitter.parse_usable_kwh(value), value)


class SplitChargeEnergyTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.db.execute(
            "CREATE TABLE charging_processes (id INTEGER PRIMARY KEY, car_id INTEGER,"
            " end_date TIMESTAMP, charge_energy_added REAL, charge_energy_used REAL,"
            " start_battery_level INTEGER, end_battery_level INTEGER, start_date TIMESTAMP,"
            " start_rated_range_km REAL, start_ideal_range_km REAL)"
        )
        self.db.execute("CREATE TABLE charges (charging_process_id INTEGER, date TIMESTAMP, charge_energy_added REAL)")
        self.db.execute("CREATE TABLE positions (car_id INTEGER, date TIMESTAMP, battery_level INTEGER,"
                        " rated_battery_range_km REAL, ideal_battery_range_km REAL)")
        self.db.execute("CREATE TABLE drives (car_id INTEGER, end_date TIMESTAMP)")
        self.cursor = _PsycopgStyleCursor(self.db.cursor())
        # The first run creates the job table, and only later charges count.
        splitter.split_charge_energy(self.cursor, 1, USABLE_KWH, NOW - timedelta(days=1))

    def process(self, pid, added, used, start, end, ended=NOW - timedelta(hours=1), car=1):
        self.db.execute(
            "INSERT INTO charging_processes VALUES (?, ?, ?, ?, ?, ?, ?, ?, 300, 310)",
            (pid, car, ended, added, used, start, end, (ended or NOW) - timedelta(hours=1)),
        )

    def levels(self, *levels):
        """Battery levels of the car, one per minute, up to the start of the default process."""
        for minutes, level in enumerate(reversed(levels), 1):
            self.db.execute("INSERT INTO positions VALUES (1, ?, ?, ?, ?)",
                            (NOW - timedelta(hours=2, minutes=minutes), level, level * 4, level * 5))

    def counters(self, pid, *values):
        for minutes, value in enumerate(values):
            self.db.execute("INSERT INTO charges VALUES (?, ?, ?)", (pid, NOW - timedelta(minutes=120 - minutes), value))

    def row(self, pid):
        return self.db.execute(
            "SELECT charge_energy_added, charge_energy_used FROM charging_processes WHERE id = ?",
            (pid,),
        ).fetchone()

    def run_job(self, now=NOW, usable_kwh=USABLE_KWH):
        return splitter.split_charge_energy(self.cursor, 1, usable_kwh, now)

    def recorded_kwh(self, pid):
        return self.db.execute(
            "SELECT usable_kwh FROM xpengmate_charge_energy_fixes WHERE charging_process_id = ?", (pid,)
        ).fetchone()[0]

    def test_a_charge_reported_late_starts_at_the_battery_level_before_it(self):
        self.process(1, 20.0, None, 40, 70, ended=NOW - timedelta(hours=2, minutes=4, seconds=30))
        self.levels(30, 50, 54, 55, 65)  # 30 % is from before process 1, 50 % from the drive that ends at 54 %
        self.db.execute("INSERT INTO drives VALUES (1, ?)", (NOW - timedelta(hours=2, minutes=3),))
        self.process(2, 18.4, None, 65, 73)
        self.counters(2, 0, 0, 9.9, 10.0)
        self.run_job()
        self.assertEqual(self.row(2), (16.62, 18.4))
        start = self.db.execute("SELECT start_battery_level, start_rated_range_km, start_ideal_range_km"
                                " FROM charging_processes WHERE id = 2").fetchone()
        self.assertEqual(start, (54, 216, 270))

    def test_a_fast_charge_keeps_its_battery_level_after_a_drive_that_recovered_energy(self):
        self.process(1, 20.0, None, 40, 70, ended=NOW - timedelta(hours=3))
        self.levels(30, 38)
        self.db.execute("INSERT INTO drives VALUES (1, ?)", (NOW - timedelta(hours=2, minutes=1),))
        self.process(2, 40.0, None, 38, 80)
        self.counters(2, 0, 0.9, 1.8)
        self.run_job()
        self.assertEqual(self.row(2), (36.75, 40.0))

    def test_a_charge_that_starts_at_its_own_counter_keeps_its_battery_level(self):
        self.process(1, 20.0, None, 40, 70, ended=NOW - timedelta(hours=2, minutes=4, seconds=30))
        self.levels(54, 55, 65)
        for pid, counters in ((2, (0, 0.1, 0.2)), (3, (9.9, 10.5))):
            self.process(pid, 7.0, None, 65, 73)
            self.counters(pid, *counters)
        self.run_job()
        self.assertEqual((self.row(2), self.row(3)), ((7.0, 7.0), (7.0, 7.0)))

    def test_the_cars_value_becomes_energy_used_and_the_levels_give_energy_added(self):
        self.process(1, 26.6, 24.0, 40, 50)
        self.process(2, 3.0, 2.0, 50, 45)
        self.run_job()
        self.assertEqual(self.row(1), (8.75, 26.6))
        self.assertEqual(self.row(2), (0, 3.0))

    def test_without_the_cars_value_the_levels_fill_added_and_used_stays(self):
        self.process(1, None, 5.5, 40, 50)
        self.run_job()
        self.assertEqual(self.row(1), (8.75, 5.5))

    def test_a_missing_battery_level_still_sets_used_and_leaves_added(self):
        self.process(1, 12.0, 3.0, None, 50)
        self.process(2, None, 4.0, 40, None)
        self.run_job()
        self.assertEqual(self.row(1), (12.0, 12.0))
        self.assertEqual(self.row(2), (None, 4.0))

    def test_a_second_run_changes_nothing(self):
        self.process(1, 26.6, 24.0, 40, 50)
        first = self.run_job()
        after_first = self.row(1)
        second = self.run_job(NOW + timedelta(hours=1))
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(self.row(1), after_first)
        self.assertEqual(after_first, (8.75, 26.6))

    def test_processes_ended_before_the_job_existed_open_ones_and_other_cars_are_untouched(self):
        job_created = NOW - timedelta(days=1)
        self.process(1, 26.6, 24.0, 40, 50, ended=job_created - timedelta(minutes=1))
        self.process(2, 26.6, 24.0, 40, 50, ended=None)
        self.process(3, 26.6, 24.0, 40, 50, car=2)
        self.process(4, 26.6, 24.0, 40, 50, ended=job_created)
        self.run_job()
        for pid in (1, 2, 3):
            self.assertEqual(self.row(pid), (26.6, 24.0), pid)
        self.assertEqual(self.row(4), (8.75, 26.6))

    def test_a_capacity_change_of_more_than_one_percent_splits_the_handled_charges_again(self):
        self.process(1, 26.6, 24.0, 40, 50)
        self.run_job()
        resplit = self.run_job(NOW + timedelta(hours=1), usable_kwh=80.0)
        self.assertEqual(self.row(1), (8.0, 26.6))
        self.assertEqual(self.recorded_kwh(1), 80.0)
        self.assertEqual(resplit, [{"id": 1, "car_id": 1, "charge_energy_added": 8.0}])

    def test_a_capacity_change_of_one_percent_or_less_keeps_the_split(self):
        self.process(1, 26.6, 24.0, 40, 50)
        self.run_job()
        self.assertEqual(self.run_job(NOW + timedelta(hours=1), usable_kwh=86.7), [])
        self.assertEqual(self.row(1), (8.75, 26.6))
        self.assertEqual(self.recorded_kwh(1), USABLE_KWH)

    def test_the_inlet_energy_and_teslamates_energy_used_survive_two_new_splits(self):
        self.process(1, 26.6, 24.0, 40, 50)
        self.process(2, None, 5.5, 40, 50)
        self.process(3, 12.0, 3.0, None, 50)
        self.run_job()
        self.run_job(NOW + timedelta(hours=1), usable_kwh=80.0)
        self.run_job(NOW + timedelta(hours=2), usable_kwh=70.0)
        self.assertEqual(self.row(1), (7.0, 26.6))
        self.assertEqual(self.row(2), (7.0, 5.5))
        self.assertEqual(self.row(3), (12.0, 12.0))

    def test_an_imported_charge_with_its_dc_energy_keeps_both_values_through_a_split_and_a_resplit(self):
        self.process(1, 24.0, 26.6, 40, 50)
        self.process(2, 24.0, 26.6, 40, 50)
        self.process(3, None, 5.5, 40, 50)
        self.process(4, 26.6, 24.0, 40, 50)
        self.db.executemany(
            "INSERT INTO xpengmate_import (kind, source_key, target_id) VALUES (?, ?, ?)",
            [
                ("export-charge", "a", 1),
                ("charging_process", "b", 2),
                ("export-charge", "c", 3),
                ("export-drive", "d", 4),
            ],
        )
        self.run_job()
        self.run_job(NOW + timedelta(hours=1), usable_kwh=80.0)
        self.assertEqual(self.row(1), (24.0, 26.6))
        self.assertEqual(self.row(2), (24.0, 26.6))
        self.assertEqual(self.row(3), (8.0, 5.5))
        self.assertEqual(self.row(4), (8.0, 26.6))

    def test_a_charge_split_before_the_capacity_was_recorded_is_split_again_once(self):
        self.db.executescript(
            """
            DROP TABLE xpengmate_charge_energy_fixes;
            CREATE TABLE xpengmate_charge_energy_fixes (
                charging_process_id INTEGER PRIMARY KEY, car_id INTEGER NOT NULL,
                handled_at TIMESTAMP NOT NULL);
            """
        )
        self.process(1, 8.75, 26.6, 40, 50)
        self.db.execute("INSERT INTO xpengmate_charge_energy_fixes VALUES (1, 1, ?)", (NOW,))
        self.assertEqual(len(self.run_job(usable_kwh=80.0)), 1)
        self.assertEqual(self.row(1), (8.0, 26.6))
        self.assertEqual(self.recorded_kwh(1), 80.0)
        self.assertEqual(self.run_job(NOW + timedelta(hours=1), usable_kwh=80.0), [])


if __name__ == "__main__":
    unittest.main()
