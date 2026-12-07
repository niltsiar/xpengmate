import os
import unittest
from unittest import mock

import import_history


class MainWithoutCapacityTest(unittest.TestCase):
    def test_the_entry_point_imports_with_a_store_that_takes_no_capacity(self):
        source = mock.Mock()
        for name in ("trips", "charging_sessions", "positions", "tyre_pressures"):
            getattr(source, name).return_value = []
        environment = {"XPENGMATE_DATABASE_URL": "postgresql://test", "XPENG_VIN": "TESTVIN0000000001"}
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(import_history.logging, "basicConfig"), \
                mock.patch.object(import_history, "Evconduit", return_value=source), \
                mock.patch.object(import_history, "Store") as store:
            self.assertEqual(import_history.main([]), 0)
        store.assert_called_once_with("postgresql://test", "TESTVIN0000000001")
        store.return_value.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
