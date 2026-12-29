#!/usr/bin/env python3
"""Charge session energy: only the car's ``charge_capacity`` is sent, never a SoC estimate.

    python3 -m unittest engine.tests.test_session_energy -v
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from xpeng_engine.teslamate_mapping import Telemetry, stable_ids
from xpeng_engine.teslamate_provider import (
    ProviderOptions,
    StaticSource,
    TeslaMateProvider,
    web,
)

VIN = "L1NNSGHA0SB123456"


def charging_frame(soc: int, capacity: Any = None) -> dict[str, Any]:
    charge: dict[str, Any] = {
        "battery_soc": soc,
        "charging_state": 2,
        "charge_gun_status": 1,
    }
    if capacity is not None:
        charge["charge_capacity"] = capacity
    return {
        "instant": {"charge": charge, "odometer": {"avalible_driving_distance": 300}},
        "interval": {"charge": {"power": 7.0}},
    }


def unplugged_frame(soc: int) -> dict[str, Any]:
    return {
        "instant": {
            "charge": {
                "battery_soc": soc,
                "charging_state": 15,
                "charge_gun_status": 0,
            }
        },
        "interval": {"charge": {"power": 0}},
    }


class SessionEnergyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.source = StaticSource([])
        self.provider = TeslaMateProvider(
            self.source, ProviderOptions(token="t", port=0)
        )
        self.now_ms = 1_700_000_000_000

    def feed(self, raw: dict[str, Any], age: float = 0.0) -> float | None:
        """Deliver one frame and return the energy the provider reports."""
        self.now_ms += 10_000
        snapshot = Telemetry(
            vin=VIN, raw=raw, now_ms=self.now_ms, data_age_seconds=age
        )
        self.source.update([snapshot])
        prepared = self.provider._prepared()[0]
        energy, _ = self.provider._session_values(prepared)
        return energy

    def test_car_value_is_sent_rounded(self) -> None:
        self.feed(charging_frame(soc=40))
        energy = self.feed(charging_frame(soc=50, capacity=26.600000381469727))
        self.assertEqual(energy, 26.6)

    def test_zero_reading_keeps_the_last_positive_value(self) -> None:
        self.feed(charging_frame(soc=40))
        self.feed(charging_frame(soc=50, capacity=24.5))
        self.assertEqual(self.feed(charging_frame(soc=50, capacity=0)), 24.5)
        self.assertEqual(self.feed(charging_frame(soc=50)), 24.5)

    def test_no_value_from_the_car_gives_none_whatever_the_soc_does(self) -> None:
        self.assertIsNone(self.feed(charging_frame(soc=40)))
        self.assertIsNone(self.feed(charging_frame(soc=50)))

    def test_session_that_starts_at_zero_reports_zero_then_the_rising_value(self) -> None:
        self.assertEqual(self.feed(charging_frame(soc=40, capacity=0)), 0.0)
        self.assertEqual(self.feed(charging_frame(soc=40, capacity=0.1)), 0.1)
        self.assertEqual(self.feed(charging_frame(soc=41, capacity=0.9)), 0.9)
        # A lower reading (the 0 after unplug) keeps the highest value.
        self.assertEqual(self.feed(charging_frame(soc=41, capacity=0)), 0.9)

    def test_new_session_does_not_inherit_the_previous_value(self) -> None:
        self.feed(charging_frame(soc=40))
        self.assertEqual(self.feed(charging_frame(soc=60, capacity=38.8)), 38.8)
        self.feed(unplugged_frame(soc=60))
        self.feed(charging_frame(soc=60))
        energy = self.feed(charging_frame(soc=62, capacity=1.5))
        self.assertEqual(energy, 1.5)

    def test_a_charge_after_a_lost_signal_does_not_inherit_the_previous_value(self) -> None:
        self.assertEqual(self.feed(charging_frame(soc=60, capacity=38.8)), 38.8)
        self.feed(charging_frame(soc=60, capacity=38.8), age=3600)
        self.assertEqual(self.feed(charging_frame(soc=62, capacity=1.5)), 1.5)


@unittest.skipIf(web is None, "aiohttp is not installed")
class FirstAnswerOfAChargeTest(unittest.IsolatedAsyncioTestCase):
    """TeslaMate subtracts the first energy it gets for a charge from the last one."""

    async def asyncSetUp(self) -> None:
        self.source = StaticSource([])
        self.provider = TeslaMateProvider(self.source, ProviderOptions(token="t", port=0))
        self.now_ms = 1_700_000_000_000

    async def answers(self, *polls: tuple[Any, ...]) -> list[float | None]:
        """The energy in the answer to each poll: (charging, counter[, odometer[, age[, seconds]]])."""
        energies = []
        for charging, counter, *rest in polls:
            odometer, age, seconds = [*rest, *(100, 0, 300)[len(rest):]]
            self.now_ms += seconds * 1000
            raw = charging_frame(50, counter) if charging else unplugged_frame(50)
            raw["instant"]["charge"]["charge_capacity"] = counter
            raw["instant"]["odometer"] = {"total_mileage": odometer, "avalible_driving_distance": 300}
            raw["interval"]["drive"] = {"latitude": 40.0, "longitude": -3.0}
            snapshot = Telemetry(vin=VIN, raw=raw, now_ms=self.now_ms, data_ms=self.now_ms, data_age_seconds=age)
            self.source.update([snapshot])
            request = mock.Mock(match_info={"vehicle_id": str(stable_ids(VIN)[0])})
            response = await self.provider._handle_vehicle_data(request)
            energies.append(json.loads(response.body)["response"]["charge_state"]["charge_energy_added"])
        return energies

    async def test_a_charge_reported_late_after_a_drive_starts_at_zero(self) -> None:
        answers = await self.answers((False, 0), (False, 0, 130), (True, 9.9, 130), (True, 10.0, 130))
        self.assertEqual(answers[2:], [0.0, 10.0])

    async def test_all_polls_of_the_first_frame_start_at_zero(self) -> None:
        answers = await self.answers((False, 0), (False, 0, 130), (True, 9.9, 130), (True, 9.9, 130, 0, 0),
                                     (True, 10.0, 130))
        self.assertEqual(answers[2:], [0.0, 0.0, 10.0])

    async def test_a_counter_that_restarted_unseen_starts_at_zero(self) -> None:
        answers = await self.answers((True, 28.1), (False, 0), (True, 9.9), (True, 10.0))
        self.assertEqual(answers[2:], [0.0, 10.0])

    async def test_a_counter_that_goes_on_after_a_pause_is_not_counted_twice(self) -> None:
        for between in ([(False, 0)], [(False, 0), (True, 0), (False, 0)], [(False, 0, 100.1)]):
            with self.subTest(between):
                await self.asyncSetUp()
                odometer = between[-1][2] if len(between[-1]) > 2 else 100
                answers = await self.answers((True, 53.1), *between, (True, 53.2, odometer))
                self.assertEqual(answers[-1], 53.1)

    async def test_the_kilometers_before_a_charge_do_not_count_as_a_drive_after_it(self) -> None:
        answers = await self.answers((False, 0), (False, 0, 130), (False, 0, 130.9), (True, 53.1, 130.9),
                                     (False, 0, 131), (True, 53.2, 131))
        self.assertEqual(answers[-1], 53.1)

    async def test_a_lost_signal_in_a_charge_goes_on_from_the_last_value(self) -> None:
        answers = await self.answers((True, 5.0), (True, 5.0, 100, 3600), (True, 19.0, 100.1), (True, 19.1, 100.1))
        self.assertEqual(answers[2:], [5.0, 19.1])

    async def test_an_engine_that_has_seen_no_charge_and_no_drive_sends_the_counter(self) -> None:
        self.assertEqual((await self.answers((False, 0), (True, 53.2), (True, 53.3)))[1:], [53.2, 53.3])


if __name__ == "__main__":
    unittest.main()
