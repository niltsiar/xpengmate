#!/usr/bin/env python3
"""The Home Assistant source, against a real captured entity snapshot.

The values below are a live snapshot from the production XPENG integration
(parked, unplugged, locked) so the test fails if the integration's entity
semantics ever change under us - the inversion of the lock sensor and the text
shift/charging states are the parts that are easy to get wrong. The engine tests
run the whole engine against a fake Home Assistant.

    python3 -m unittest engine.tests.test_ha_source -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import aiohttp
    from aiohttp import web
except ImportError:  # pragma: no cover
    aiohttp = None
    web = None

from xpeng_engine import ha_source
from xpeng_engine.config import Config
from xpeng_engine.ha_source import BINARY_SENSORS, HaSource, build_raw
from xpeng_engine.service import Engine
from xpeng_engine.state import EngineState

VIN = "L1NNSGHA0SB123456"
PREFIX = "xpeng_123456"
OUTSIDE = "sensor.garden_temperature"

#: Live entity states captured from the reference car on 2026-10-19.
PARKED = {
    "battery": "58",
    "range": "322",
    "odometer": "62142",
    "speed": "0.0",
    "shift_state": "P",
    "latitude": "-33.8688201904297",
    "longitude": "151.209289550781",
    "heading": "61.5",
    "cabin_temperature": "22",
    "set_temperature": "21.5",
    "charge_power": "0",
    "charge_voltage": "0",
    "charge_current": "0",
    "charging_state": "Disconnected",
    "max_charge": "90",
    "tyre_pressure_front_left": "275",
    "tyre_pressure_front_right": "275",
    "tyre_pressure_rear_left": "286",
    "tyre_pressure_rear_right": "286",
    "last_data_update": "2026-10-18T23:12:14+00:00",
    "xos_version": "XOS 5.9.5.8909",
    "charging": "off",
    "plugged_in": "off",
    "lock": "off",  # HA lock sensor: ON = unlocked, so off = locked
    "driver_door": "off",
    "passenger_door": "off",
    "rear_left_door": "off",
    "rear_right_door": "off",
    "bonnet": "off",
    "trunk": "off",
    "sentinel_mode": "off",
    "x_guard_camera": "off",
    "mqtt_connected": "on",
    "climate": "off",
}


class BuildRawTest(unittest.TestCase):
    def test_parked_snapshot(self) -> None:
        raw, when, connected = build_raw(PARKED)
        self.assertTrue(connected)
        self.assertIsNotNone(when)
        self.assertEqual(when.isoformat(), "2026-10-18T23:12:14+00:00")
        self.assertEqual(raw["instant"]["charge"]["battery_soc"], 58)
        self.assertEqual(raw["instant"]["charge"]["charging_state"], 0)
        self.assertEqual(raw["instant"]["charge"]["max_range_charge"], 90)
        self.assertEqual(raw["instant"]["drive"]["shift_state"], 3)  # P
        self.assertEqual(raw["instant"]["ext"]["vehicleMode"], 0)
        # 1 = locked in XPENG's encoding, and the HA sensor was off (locked).
        self.assertEqual(raw["instant"]["door"]["driver_door_lock_st"], 1)
        self.assertEqual(raw["instant"]["odometer"]["total_mileage"], 62142)
        self.assertEqual(raw["instant"]["tpms"]["tpms_pressure_fl"], 275)
        self.assertEqual(raw["interval"]["drive"]["latitude"], -33.8688201904297)
        self.assertEqual(raw["interval"]["drive"]["angle"], 61.5)
        self.assertEqual(raw["instant"]["tail"]["tail_status"], 0)
        self.assertEqual(raw["instant"]["door"]["bonnet_ajar_st"], 0)

    def test_unlocked_and_driving(self) -> None:
        values = dict(PARKED)
        values.update(
            {
                "lock": "on",  # unlocked
                "speed": "48.5",
                "shift_state": "D",
                "driver_door": "on",
            }
        )
        raw, _, _ = build_raw(values)
        self.assertEqual(raw["instant"]["door"]["driver_door_lock_st"], 0)
        self.assertEqual(raw["instant"]["door"]["driver_door_ajar_st"], 1)
        self.assertEqual(raw["instant"]["drive"]["shift_state"], 1)  # D
        self.assertEqual(raw["instant"]["ext"]["vehicleMode"], 2)  # driving

    def test_charging(self) -> None:
        values = dict(PARKED)
        values.update(
            {
                "plugged_in": "on",
                "charging": "on",
                "charging_state": "Charging",
                "charge_power": "6.9",
                "charge_voltage": "553.0",
                "charge_current": "11.5",
            }
        )
        raw, _, _ = build_raw(values)
        charge = raw["instant"]["charge"]
        self.assertEqual(charge["charging_state"], 2)
        self.assertEqual(charge["charge_gun_status"], 1)
        self.assertEqual(charge["slow_charge_port_status"], 2)
        self.assertEqual(raw["interval"]["charge"]["power"], 6.9)

    def test_entity_prefix_filtering(self) -> None:
        source = HaSource("http://ha", "token", "xpeng_123456", lambda *a: None)
        self.assertEqual(
            source.apply_state("sensor.xpeng_123456_battery", "58"), True
        )
        self.assertEqual(
            source.apply_state("sensor.xpeng_g6_battery", "99"), False
        )
        self.assertEqual(
            source.apply_state("binary_sensor.xpeng_123456_charging", "off"), True
        )
        self.assertEqual(source.apply_state("sensor.other_thing", "1"), False)
        self.assertEqual(source.values["battery"], "58")

    def test_the_units_of_home_assistant_become_those_of_xpeng(self) -> None:
        source = HaSource("http://ha", "token", "xpeng_123456", lambda *a: None)
        for suffix, state, unit, expected in (
            ("odometer", "100", "mi", 160.9344),
            ("odometer", "100", "km", 100),
            ("speed", "50", "mph", 80.4672),
            ("cabin_temperature", "68", "\u00b0F", 20),
            ("tyre_pressure_front_left", "36", "psi", 248.211252),
            ("tyre_pressure_front_left", "2.4", "bar", 240),
        ):
            with self.subTest(suffix=suffix, unit=unit):
                source.apply_state(f"sensor.xpeng_123456_{suffix}", state, unit)
                self.assertAlmostEqual(float(source.values[suffix]), expected)


class StateTest(unittest.TestCase):
    def test_snapshot_round_trip(self) -> None:
        raw, when, _ = build_raw(PARKED)
        state = EngineState(VIN)
        state.update_poll_status(mqtt_connected=True)
        state.set_raw_snapshot(raw, when=when)
        state.set_xos_version("5.9.5.8909")
        snapshot = state.snapshot()
        self.assertEqual(snapshot.raw["instant"]["charge"]["battery_soc"], 58)
        self.assertEqual(snapshot.car_version, "5.9.5.8909")
        self.assertGreater(snapshot.data_age_seconds, 0)


def entity(suffix: str) -> str:
    domain = "binary_sensor" if suffix in BINARY_SENSORS else "sensor"
    return f"{domain}.{PREFIX}_{suffix}"


class FakeHomeAssistant:
    """The two endpoints the source reads, with a websocket the test can drive."""

    def __init__(self, values: dict[str, str]) -> None:
        self.states = {entity(suffix): state for suffix, state in values.items()}
        self.states[OUTSIDE] = "21.5"
        self.states_status = 200
        self.auth_answer = "auth_ok"
        self.close_after_subscribe = False
        self.connections = 0
        self.tokens_sent = 0
        self.sockets: list[web.WebSocketResponse] = []

    async def start(self) -> str:
        app = web.Application()
        app.router.add_get("/api/states", self._all_states)
        app.router.add_get("/api/states/{entity}", self._one_state)
        app.router.add_get("/api/websocket", self._websocket)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        return f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        for socket in self.sockets:
            await socket.close()
        await self._runner.cleanup()

    async def _all_states(self, request: web.Request) -> web.Response:
        self.tokens_sent += 1
        states = [{"entity_id": key, "state": state} for key, state in self.states.items()]
        return web.json_response(states, status=self.states_status)

    async def _one_state(self, request: web.Request) -> web.Response:
        return web.json_response({"state": self.states[request.match_info["entity"]]})

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.connections += 1
        await socket.send_json({"type": "auth_required"})
        await socket.receive_json()
        self.tokens_sent += 1
        await socket.send_json({"type": self.auth_answer})
        if self.auth_answer != "auth_ok":
            return socket
        await socket.receive_json()
        await socket.send_json({"id": 1, "type": "result", "success": True})
        if not self.close_after_subscribe:
            self.sockets.append(socket)
            async for _ in socket:
                pass
        return socket

    async def change(self, **values: str) -> None:
        """One event per entity, in the given order, as Home Assistant sends them."""
        for suffix, state in values.items():
            self.states[entity(suffix)] = state
            event = {"data": {"entity_id": entity(suffix), "new_state": {"state": state}}}
            await self.sockets[-1].send_json({"id": 1, "type": "event", "event": event})


def stamp(minutes_ago: float = 0.0) -> str:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.isoformat(timespec="seconds")


def milliseconds(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp() * 1000)


@unittest.skipIf(aiohttp is None, "aiohttp is not installed")
class EngineOnHomeAssistantTest(unittest.IsolatedAsyncioTestCase):
    async def start(self, **values: str) -> None:
        collect = mock.patch.object(ha_source, "COLLECT_SECONDS", 0.1, create=True)
        collect.start()
        self.addCleanup(collect.stop)
        self.home = FakeHomeAssistant({**PARKED, "last_data_update": stamp(), **values})
        url = await self.home.start()
        self.addAsyncCleanup(self.home.stop)
        self.engine = Engine(
            Config(
                source="ha",
                vin=VIN,
                ha_url=url,
                ha_token="token",
                ha_entity_prefix=PREFIX,
                outside_temp_entity=OUTSIDE,
                provider_token="local-provider-token",
                provider_bind="127.0.0.1",
                provider_port=0,
                admin_bind="127.0.0.1",
                admin_port=0,
                status_file=os.path.join(tempfile.mkdtemp(prefix="xpengmate-ha-"), "status.json"),
            )
        )
        task = asyncio.create_task(self.engine.run())

        async def stop() -> None:
            self.engine._stopping.set()
            await task

        self.addAsyncCleanup(stop)
        self.session = aiohttp.ClientSession(
            headers={"Authorization": "Bearer local-provider-token"}
        )
        self.addAsyncCleanup(self.session.close)
        for _ in range(100):
            if self.home.sockets and self.engine.state.data:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)

    async def vehicle(self) -> dict[str, Any]:
        base = self.engine.provider.url
        async with self.session.get(f"{base}/api/1/products") as response:
            car = (await response.json())["response"][0]["id"]
        async with self.session.get(f"{base}/api/1/vehicles/{car}/vehicle_data") as response:
            self.assertEqual(response.status, 200)
            return (await response.json())["response"]

    async def test_a_charge_has_the_session_energy_and_the_outside_temperature(self) -> None:
        await self.start(
            plugged_in="on",
            charging_state="Charging",
            charge_power="7.0",
            charge_session_energy="12.4",
            trunk="on",
        )
        car = await self.vehicle()
        self.assertEqual(car["charge_state"]["charging_state"], "Charging")
        self.assertEqual(car["charge_state"]["charge_energy_added"], 12.4)
        self.assertEqual(car["climate_state"]["outside_temp"], 21.5)
        self.assertEqual((car["vehicle_state"]["ft"], car["vehicle_state"]["rt"]), (0, 1))

    async def test_a_missing_session_energy_sensor_is_logged_once(self) -> None:
        with self.assertLogs("xpeng_engine.ha_source", "WARNING") as logs:
            await self.start(plugged_in="on", charging_state="Charging", charge_power="7.0")
            await self.home.change(battery="59", last_data_update=stamp())
            await asyncio.sleep(0.2)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"sensor.{PREFIX}_charge_session_energy", logs.output[0])
        self.assertIsNone((await self.vehicle())["charge_state"]["charge_energy_added"])

    async def test_the_end_of_a_drive_after_the_stamp_is_served_in_one_publish(self) -> None:
        await self.start(shift_state="D", speed="30.0")
        self.assertEqual((await self.vehicle())["drive_state"]["shift_state"], "D")
        published = mock.Mock()
        self.engine.state.add_listener(published)
        await self.home.change(last_data_update=stamp(), speed="0.0", shift_state="P")
        await asyncio.sleep(0.3)
        drive = (await self.vehicle())["drive_state"]
        self.assertEqual((drive["shift_state"], drive["speed"]), ("P", 0.0))
        self.assertEqual(published.call_count, 1)

        await self.home.change(shift_state="P")
        await asyncio.sleep(0.3)
        self.assertEqual(published.call_count, 1)

    async def test_a_restart_of_home_assistant_keeps_the_last_frame_and_its_time(self) -> None:
        values = {"shift_state": "D", "speed": "30.0", "last_data_update": stamp(2)}
        await self.start(**values)
        await self.home.change(**dict.fromkeys({**PARKED, **values}, "unavailable"))
        await asyncio.sleep(0.3)
        car = await self.vehicle()
        self.assertEqual((car["state"], car["drive_state"]["shift_state"]), ("online", "D"))
        self.assertEqual(car["drive_state"]["timestamp"], milliseconds(values["last_data_update"]))
        self.assertEqual(car["vehicle_state"]["car_version"], "5.9.5.8909")

    async def test_a_parked_car_has_the_time_of_now_and_an_older_frame_does_not_turn_it_back(self) -> None:
        # The provider source dates a parked car with now, and the app refuses an older time after a change of source.
        before = int(time.time() * 1000)
        await self.start(last_data_update=stamp(5))
        parked = (await self.vehicle())["drive_state"]["timestamp"]
        self.assertGreaterEqual(parked, before)
        await self.home.change(shift_state="D", speed="30.0", last_data_update=stamp(1))
        await asyncio.sleep(0.3)
        self.assertGreaterEqual((await self.vehicle())["drive_state"]["timestamp"], parked)

    async def test_a_drive_or_charge_with_a_lost_signal_becomes_offline(self) -> None:
        old = stamp(11)
        await self.start(shift_state="D", speed="30.0", last_data_update=old)
        car = await self.vehicle()
        self.assertEqual(car["state"], "offline")
        self.assertEqual(car["drive_state"]["timestamp"], milliseconds(old))

        await self.home.change(shift_state="P", speed="0.0")
        await asyncio.sleep(0.3)
        self.assertEqual((await self.vehicle())["state"], "online")

        await self.home.change(plugged_in="on", charging_state="Charging", charge_power="7.0")
        await asyncio.sleep(0.3)
        self.assertEqual((await self.vehicle())["state"], "offline")


@unittest.skipIf(aiohttp is None, "aiohttp is not installed")
class ReconnectTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.home = FakeHomeAssistant(PARKED)
        self.source = HaSource(await self.home.start(), "token", PREFIX, lambda *a: None)
        self.addAsyncCleanup(self.home.stop)

    async def pauses(self, count: int) -> list[float]:
        """The first pauses between the attempts, without waiting them out."""
        pauses: list[float] = []
        real_sleep = asyncio.sleep

        async def sleep(seconds: float) -> None:
            pauses.append(seconds)
            if len(pauses) == count:
                raise asyncio.CancelledError
            await real_sleep(0)

        with mock.patch.object(ha_source.asyncio, "sleep", sleep):
            task = asyncio.create_task(self.source.run())
            await asyncio.wait([task], timeout=3)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return pauses

    async def test_a_clean_close_waits_longer_each_time_up_to_a_minute(self) -> None:
        self.home.close_after_subscribe = True
        self.assertEqual(await self.pauses(6), [5, 10, 20, 40, 60, 60])
        self.assertEqual(self.home.connections, 6)

    async def test_a_subscription_that_lived_a_while_resets_the_pause(self) -> None:
        self.home.close_after_subscribe = True
        with mock.patch.object(ha_source, "STABLE_SECONDS", 0.0, create=True):
            self.assertEqual(await self.pauses(3), [5, 5, 5])

    async def test_a_refused_token_is_sent_once(self) -> None:
        for answer, status in (("auth_invalid", 200), ("auth_ok", 401)):
            with self.subTest(answer=answer, status=status):
                self.home.auth_answer, self.home.states_status = answer, status
                self.home.tokens_sent = 0
                with self.assertLogs("xpeng_engine.ha_source", "ERROR") as logs:
                    self.assertEqual(await self.pauses(3), [])
                self.assertEqual(len(logs.output), 1)
                # The websocket accepts the token before /api/states refuses it.
                self.assertEqual(self.home.tokens_sent, 1 if answer == "auth_invalid" else 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
