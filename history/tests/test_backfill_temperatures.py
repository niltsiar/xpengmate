import datetime as dt
import os
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

import backfill_temperatures

HOUR = dt.datetime(2026, 3, 5, 8, tzinfo=dt.timezone.utc)


class FetchTest(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, answer_to_auth):
        """Fetch from a fake Home Assistant; returns the buckets and stores its statistics request."""
        self.request = None

        async def websocket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({"type": "auth_required"})
            await ws.receive_json()
            await ws.send_json({"type": answer_to_auth})
            if answer_to_auth == "auth_ok":
                self.request = await ws.receive_json()
                rows = [{"start": int(HOUR.timestamp() * 1000), "mean": 18.44}]
                await ws.send_json({"id": 1, "success": True, "result": {"sensor.xpeng_123456_outside": rows}})
            return ws

        app = web.Application()
        app.router.add_get("/api/websocket", websocket)
        async with TestServer(app) as server:
            return await backfill_temperatures.fetch_hourly_temperature(
                str(server.make_url("/")), "token", "sensor.xpeng_123456_outside", HOUR, HOUR
            )

    async def test_the_statistics_are_requested_in_celsius(self):
        self.assertEqual(await self.fetch("auth_ok"), {int(HOUR.timestamp()): 18.4})
        self.assertEqual(self.request["units"], {"temperature": "\u00b0C"})

    async def test_a_refused_token_is_told_apart_from_other_errors(self):
        with self.assertRaises(backfill_temperatures.TokenRefused):
            await self.fetch("auth_invalid")


class RunTest(unittest.TestCase):
    ENVIRONMENT = {"XPENGMATE_DATABASE_URL": "postgresql://test", "XPENG_VIN": "TESTVIN0000000001",
                   "XPENG_HA_URL": "http://ha.invalid", "XPENG_HA_TOKEN": "token"}

    def test_without_a_sensor_it_touches_neither_the_database_nor_home_assistant(self):
        for entity in ({}, {"XPENG_OUTSIDE_TEMP_ENTITY": ""}):
            with self.subTest(entity=entity), \
                    mock.patch.dict(os.environ, {**self.ENVIRONMENT, **entity}, clear=True), \
                    mock.patch.object(backfill_temperatures.psycopg, "connect") as connect, \
                    mock.patch.object(backfill_temperatures, "fetch_hourly_temperature") as fetch:
                self.assertEqual(backfill_temperatures.run(), 0)
                connect.assert_not_called()
                fetch.assert_not_called()

    def test_a_refused_token_has_its_own_exit_code(self):
        environment = {**self.ENVIRONMENT, "XPENG_OUTSIDE_TEMP_ENTITY": "sensor.xpeng_123456_outside"}
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(backfill_temperatures.psycopg, "connect") as connect, \
                mock.patch.object(backfill_temperatures, "fetch_hourly_temperature",
                                  side_effect=backfill_temperatures.TokenRefused("401")):
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.side_effect = [(1,)] + [(HOUR.replace(tzinfo=None),)] * 3
            self.assertEqual(backfill_temperatures.run(), backfill_temperatures.TOKEN_REFUSED_EXIT)


if __name__ == "__main__":
    unittest.main()
