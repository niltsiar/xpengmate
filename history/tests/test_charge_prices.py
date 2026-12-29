import sqlite3
import unittest
from datetime import datetime
from decimal import Decimal

import charge_prices

sqlite3.register_adapter(datetime, lambda value: value.isoformat(" "))
sqlite3.register_adapter(Decimal, float)
sqlite3.register_converter("TIMESTAMP", lambda raw: datetime.fromisoformat(raw.decode()))


def at(hour, minute=0):
    return datetime(2026, 3, 5, hour, minute)


class _PsycopgStyleCursor:
    """Lets the psycopg-style %s queries run on SQLite."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=()):
        self._cursor.execute(sql.replace("%s", "?"), params)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class AveragePriceTest(unittest.TestCase):
    def test_each_hour_counts_for_the_part_that_the_charge_used(self):
        # 30 minutes at 0.20 and 90 minutes at 0.10.
        prices = {at(7): 0.20, at(8): 0.10, at(9): 0.10}
        self.assertAlmostEqual(charge_prices.average_price(at(7, 30), at(9, 30), prices), Decimal("0.125"))

    def test_an_hour_without_a_price_gives_none(self):
        self.assertIsNone(charge_prices.average_price(at(7, 30), at(9, 30), {at(7): 0.20, at(9): 0.10}))

    def test_a_charge_that_ends_on_the_hour_does_not_need_the_next_hour(self):
        self.assertEqual(charge_prices.average_price(at(7), at(8), {at(7): 0.20}), Decimal("0.2"))


class PriceChargesTest(unittest.TestCase):
    PRICES = {at(1): 0.05, at(2): 0.05, at(3): 0.05}
    CORRECTED = {hour: 0.02 for hour in PRICES}

    def setUp(self):
        self.db = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.db.executescript(
            "CREATE TABLE geofences (id INTEGER, name TEXT, billing_type TEXT, cost_per_unit REAL, session_fee REAL);"
            "CREATE TABLE charging_processes (id INTEGER PRIMARY KEY, car_id INTEGER, geofence_id INTEGER,"
            " start_date TIMESTAMP, end_date TIMESTAMP, cost REAL, charge_energy_used REAL, charge_energy_added REAL);"
            "CREATE TABLE xpengmate_charge_prices (charging_process_id INTEGER PRIMARY KEY, cost REAL);"
            "INSERT INTO geofences VALUES (1, 'Home', 'per_kwh', 0.10, NULL), (2, 'Work', 'per_kwh', 0.10, NULL),"
            " (3, 'Home with fee', 'per_kwh', 0.10, 1.50);"
        )
        self.cursor = _PsycopgStyleCursor(self.db.cursor())

    def tearDown(self):
        self.db.close()

    def charge(self, cost, geofence=1, start=at(1), end=at(3)):
        """A charge with 20 kWh used, so 2.00 at the fixed price of 0.10."""
        self.cursor.execute(
            "INSERT INTO charging_processes (car_id, geofence_id, start_date, end_date, cost, charge_energy_used,"
            " charge_energy_added) VALUES (1, %s, %s, %s, %s, 20, 18)", (geofence, start, end, cost))

    def price(self, geofence="Home", prices=PRICES):
        charges = charge_prices.charges_to_price(self.cursor, 1, geofence)
        charge_prices.price_charges(self.cursor, charges, prices)
        return [row[0] for row in self.db.execute("SELECT cost FROM charging_processes ORDER BY id")]

    def test_a_fixed_price_cost_and_an_empty_cost_get_the_price_of_the_sensor(self):
        self.charge(2.00)
        self.charge(None)
        self.charge(2.16)  # the energy got a correction after the live app priced the charge
        self.assertEqual(self.price(), [1.0, 1.0, 1.0])

    def test_a_typed_cost_stays(self):
        self.charge(0)
        self.charge(3.40)
        self.assertEqual(self.price(), [0, 3.40])

    def test_another_geofence_keeps_its_price(self):
        self.charge(2.00, geofence=2)
        self.assertEqual(self.price(), [2.00])

    def test_the_session_fee_stays_in_the_cost(self):
        self.charge(3.50, geofence=3)
        self.assertEqual(self.price("Home with fee"), [2.50])

    def test_a_charge_whose_last_hour_has_no_statistics_yet_keeps_its_cost(self):
        self.charge(2.00, end=at(4, 10))
        self.assertEqual(self.price(), [2.00])

    def test_an_open_charge_is_not_priced(self):
        self.charge(None, end=None)
        self.assertEqual(self.price(), [None])

    def test_a_corrected_sensor_corrects_the_costs_that_it_gave(self):
        self.charge(2.00)
        self.assertEqual(self.price(), [1.0])
        self.assertEqual(self.price(prices=self.CORRECTED), [0.4])

    def test_a_charge_that_grows_after_its_pricing_is_priced_again(self):
        self.charge(2.00)
        self.price()
        self.cursor.execute("UPDATE charging_processes SET charge_energy_used = 30")
        self.assertEqual(self.price(), [1.5])

    def test_a_cost_typed_after_the_pricing_stays(self):
        self.charge(2.00)
        self.price()
        self.cursor.execute("UPDATE charging_processes SET cost = 3.40")
        self.assertEqual(self.price(prices=self.CORRECTED), [3.40])

    def test_a_cost_typed_during_the_pass_stays(self):
        self.charge(2.00)
        charges = charge_prices.charges_to_price(self.cursor, 1, "Home")
        self.cursor.execute("UPDATE charging_processes SET cost = 3.40")
        self.assertEqual(charge_prices.price_charges(self.cursor, charges, self.PRICES), 0)


class SettingsTest(unittest.TestCase):
    def test_the_price_needs_the_sensor_the_geofence_and_home_assistant(self):
        environ = {"XPENG_HA_URL": "http://ha.invalid", "XPENG_HA_TOKEN": "token",
                   "XPENG_PRICE_ENTITY": "sensor.price", "XPENG_PRICE_GEOFENCE": "Home"}
        self.assertEqual(charge_prices.settings_from_env(environ)["geofence"], "Home")
        for name in environ:
            with self.subTest(name), self.assertLogs("xpengmate.history.charge_prices", "INFO") as logs:
                self.assertIsNone(charge_prices.settings_from_env({**environ, name: " "}))
                self.assertIn(name, logs.output[0])


if __name__ == "__main__":
    unittest.main()
