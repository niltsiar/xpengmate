"""The outside temperature reader: refused token, failures and old readings.

    python3 -m unittest engine.tests.test_outside_temp -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xpeng_engine import outside_temp
from xpeng_engine.outside_temp import OutsideTemperature


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status

    async def json(self) -> dict[str, Any]:
        return {"state": "21.5", "attributes": {"unit_of_measurement": "\u00b0C"}}

    async def __aenter__(self) -> "_Response":
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _Session:
    def __init__(self, status: int) -> None:
        self.status = status
        self.requests = 0

    def get(self, url: str, headers: Any = None) -> _Response:
        self.requests += 1
        return _Response(self.status)


class OutsideTemperatureTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_refused_token_is_not_sent_again_and_gives_no_old_value(self) -> None:
        reader = OutsideTemperature("http://ha.test:8123", "token", "sensor.outside", ttl=-1)
        session = reader._session = _Session(200)  # type: ignore[assignment]
        self.assertEqual(await reader.async_get(), 21.5)

        session.status = 401
        await reader.async_get()
        self.assertIsNone(await reader.async_get())
        self.assertEqual(session.requests, 2)
        self.assertIn("401", reader.last_error or "")

    async def test_another_failure_is_asked_again(self) -> None:
        reader = OutsideTemperature("http://ha.test:8123", "token", "sensor.outside", ttl=-1)
        session = reader._session = _Session(500)  # type: ignore[assignment]
        await reader.async_get()
        session.status = 200
        self.assertEqual(await reader.async_get(), 21.5)

    async def test_a_failure_waits_for_the_normal_interval_and_the_old_value_ends(self) -> None:
        reader = OutsideTemperature("http://ha.test:8123", "token", "sensor.outside", ttl=60)
        session = reader._session = _Session(200)  # type: ignore[assignment]
        with mock.patch.object(outside_temp.time, "monotonic") as clock:
            clock.return_value = 1000.0
            self.assertEqual(await reader.async_get(), 21.5)

            session.status = 500
            clock.return_value += 61
            self.assertEqual(await reader.async_get(), 21.5)
            clock.return_value += 1
            await reader.async_get()
            self.assertEqual(session.requests, 2)

            clock.return_value = 1000.0 + 1801
            self.assertIsNone(reader.celsius)
            self.assertIsNone(await reader.async_get())
            self.assertEqual(session.requests, 3)


if __name__ == "__main__":
    unittest.main()
