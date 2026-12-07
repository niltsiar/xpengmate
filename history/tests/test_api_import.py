import os
import unittest
from unittest import mock

import api_import


class RunWithoutCapacityTest(unittest.TestCase):
    ENVIRONMENT = {
        "XPENGMATE_DATABASE_URL": "postgresql://test",
        "XPENG_VIN": "TESTVIN0000000001",
        "EVCONDUIT_API_URL": "https://example.invalid",
        "EVCONDUIT_API_KEY": "key",
    }

    def test_an_unset_or_empty_capacity_imports(self):
        client = mock.Mock(requests=0)
        for name in ("trips", "charging_sessions", "positions", "tyre_pressures", "charge_curves", "state_spans"):
            getattr(client, name).return_value = []
        for capacity in (None, ""):
            with self.subTest(capacity=capacity):
                environment = dict(self.ENVIRONMENT)
                if capacity is not None:
                    environment["XPENG_USABLE_BATTERY_KWH"] = capacity
                with mock.patch.dict(os.environ, environment, clear=True), \
                        mock.patch.object(api_import, "XpengDataApi", return_value=client), \
                        mock.patch.object(api_import, "Store"):
                    self.assertEqual(api_import.run(), 0)


if __name__ == "__main__":
    unittest.main()
