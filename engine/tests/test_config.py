"""What the engine starts with: the source, its missing settings, the removed source.

    python3 -m unittest engine.tests.test_config -v
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import aiohttp
except ImportError:  # pragma: no cover
    aiohttp = None

from xpeng_engine import service
from xpeng_engine.config import Config, ConfigError, load_config

TOKEN = "local-provider-token"
VIN = "L1NNSGHA0SB123456"


class ValidateTest(unittest.TestCase):
    def test_the_default_source_is_the_provider(self) -> None:
        for environment in ({}, {"XPENG_SOURCE": ""}):
            with mock.patch.dict(os.environ, environment, clear=True):
                self.assertEqual(load_config().source, "provider")

    def test_allow_offline_reports_each_problem_and_its_absence_raises_them(self) -> None:
        config = {"source": "ha", "ha_url": "http://ha", "provider_token": TOKEN}
        problems = "\n".join(Config(**config, allow_offline=True).validate())
        for name in ("XPENG_VIN", "XPENG_HA_TOKEN", "XPENG_HA_ENTITY_PREFIX"):
            self.assertIn(name, problems)
            with self.assertRaisesRegex(ConfigError, name):
                Config(**config).validate()

        self.assertIn("banana", Config(source="banana", provider_token=TOKEN, allow_offline=True).validate()[0])

    def test_a_short_provider_token_always_stops_the_engine(self) -> None:
        for simulate in (True, False):
            with self.assertRaisesRegex(ConfigError, "XPENG_PROVIDER_TOKEN"):
                Config(provider_token="short", allow_offline=True, simulate=simulate).validate()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@unittest.skipIf(aiohttp is None, "aiohttp is not installed")
class RemovedSourceTest(unittest.IsolatedAsyncioTestCase):
    async def _started(self, session: "aiohttp.ClientSession", url: str) -> None:
        for _ in range(100):
            try:
                async with session.get(url):
                    return
            except aiohttp.ClientConnectionError:
                await asyncio.sleep(0.05)
        self.fail(f"{url} does not answer")

    async def test_a_saved_direct_source_serves_an_offline_car_and_the_settings(self) -> None:
        root = tempfile.mkdtemp(prefix="xpengmate-source-")
        runtime_file = os.path.join(root, "engine.json")
        Path(runtime_file).write_text(json.dumps({"source": "xpeng"}), encoding="utf-8")
        provider_port, admin_port = _free_port(), _free_port()
        environment = {
            "XPENG_VIN": VIN,
            "XPENG_PROVIDER_TOKEN": TOKEN,
            "XPENG_PROVIDER_BIND": "127.0.0.1",
            "XPENG_PROVIDER_PORT": str(provider_port),
            "XPENG_ADMIN_BIND": "127.0.0.1",
            "XPENG_ADMIN_PORT": str(admin_port),
            "XPENG_RUNTIME_FILE": runtime_file,
            "XPENG_STATUS_FILE": os.path.join(root, "status.json"),
            "XPENG_ALLOW_OFFLINE": "false",
        }
        headers = {"Authorization": f"Bearer {TOKEN}"}
        provider = f"http://127.0.0.1:{provider_port}"
        admin = f"http://127.0.0.1:{admin_port}"

        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(service, "_configure_logging"),
            self.assertLogs("xpeng_engine", "ERROR") as logs,
        ):
            engine = asyncio.create_task(service.async_main())
            self.addCleanup(engine.cancel)
            async with aiohttp.ClientSession(headers=headers) as session:
                await self._started(session, f"{provider}/healthz")
                async with session.get(f"{provider}/api/1/products") as response:
                    car = (await response.json())["response"][0]
                async with session.get(f"{admin}/status") as response:
                    status = await response.json()
                with mock.patch("xpeng_engine.admin.os._exit"):
                    async with session.put(
                        f"{admin}/config",
                        json={
                            "source": "provider",
                            "provider_url": "http://ha.test:8200",
                            "provider_token": "upstream-token",
                        },
                    ) as response:
                        self.assertEqual(response.status, 200)
                    await asyncio.sleep(1.2)
            engine.cancel()
            await asyncio.gather(engine, return_exceptions=True)

        self.assertEqual((car["vin"], car["state"]), (VIN, "offline"))
        self.assertIn("no longer exists", status["last_error"])
        self.assertEqual(len(logs.output), 1)
        for word in ("no longer exists", "provider", "ha"):
            self.assertIn(word, logs.output[0])
        self.assertEqual(json.loads(Path(runtime_file).read_text())["source"], "provider")


if __name__ == "__main__":
    unittest.main()
