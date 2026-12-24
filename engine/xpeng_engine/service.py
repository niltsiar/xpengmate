"""The engine process: read one live source and serve TeslaMate.

* ``provider`` - relay the integration's own Tesla-compatible provider.
* ``ha`` - rebuild the telemetry from the integration's Home Assistant entities.
* simulate - replay recorded telemetry from a file, no XPENG connection at all.
  This is how the full path (provider -> xpengmate -> Postgres) is tested.

A source with an incomplete configuration is not started: the car is offline and
the settings API stays reachable.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
from datetime import datetime, timezone
from typing import Any

from .admin import AdminServer
from .ha_source import HaSource
from .config import Config, ConfigError, load_config
from .proxy import ProviderProxy
from .runtime import load_runtime_config
from .outside_temp import OutsideTemperature
from .sleep_status import SleepStatus
from .state import EngineState
from .teslamate_mapping import is_charging, is_driving
from .teslamate_provider import ProviderOptions, TeslaMateProvider

_LOGGER = logging.getLogger(__name__)

#: How often the status file is rewritten. Cheap, and it is the only way to see
#: inside the container without attaching a logger.
STATUS_INTERVAL = 10.0


def _write_json_atomic(path: str, payload: Any) -> None:
    try:
        directory = os.path.dirname(path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        _LOGGER.debug("could not write %s", path, exc_info=True)


class Engine:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.state = EngineState(
            vin=config.vin or ("SIMULATED" if config.simulate else "")
        )
        self.provider: TeslaMateProvider | None = None
        self.relay: ProviderProxy | None = None
        self.admin: AdminServer | None = None
        self._stopping = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._started_at = time.time()
        self._last_error: str | None = None
        self.outside_temp: OutsideTemperature | None = None
        self.sleep_status: SleepStatus | None = None
        self._outside_temp_task: asyncio.Task[None] | None = None

    # -- lifecycle --------------------------------------------

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()

        self.admin = AdminServer(
            config=self.config, status_provider=self._admin_status
        )
        await self.admin.async_start()

        self.sleep_status = SleepStatus(
            self.config.sleep_status_url,
            self.config.sleep_status_token,
            self.config.sleep_status_entity,
        )
        if self.sleep_status.enabled:
            await self.sleep_status.async_start()
            _LOGGER.info(
                "Sleep detection from %s (%s)",
                self.config.sleep_status_url,
                self.config.sleep_status_entity,
            )
            # The polling status must describe the same integration as the live
            # provider; if it comes from another host its "Silent" can put this
            # logger to sleep while the real provider has fresh data.
            provider_host = self.config.upstream_url.split("//")[-1].split(":")[0]
            status_host = self.config.sleep_status_url.split("//")[-1].split(":")[0]
            if self._mode == "provider" and provider_host != status_host:
                _LOGGER.warning(
                    "Sleep status host %s differs from the provider host %s; "
                    "point XPENG_SLEEP_STATUS_URL at the provider's Home Assistant",
                    status_host,
                    provider_host,
                )

        self.outside_temp = OutsideTemperature(
            self.config.ha_url,
            self.config.ha_token,
            self.config.outside_temp_entity,
        )
        if self.outside_temp.enabled:
            await self.outside_temp.async_start()
            self._outside_temp_task = asyncio.create_task(
                self._outside_temp_loop(), name="outside-temp"
            )
            _LOGGER.info(
                "Outside temperature from Home Assistant %s (%s)",
                self.config.ha_url,
                self.config.outside_temp_entity,
            )

        tasks = [asyncio.create_task(self._status_loop(), name="status")]
        problems = self.config.source_problems()
        if problems:
            self._last_error = "; ".join(problems)

        if self._mode == "provider" and not problems:
            # Relay mode: the upstream (xpengtoolkit 0.6.16 provider) already
            # speaks Tesla's shapes, so the engine forwards rather than rebuilds.
            self.relay = ProviderProxy(
                upstream_url=self.config.upstream_url,
                upstream_token=self.config.upstream_token,
                local_token=self.config.provider_token,
                port=self.config.provider_port,
                bind=self.config.provider_bind,
                outside_temp=self.outside_temp,
                asleep_after_seconds=self.config.asleep_after_seconds,
                sleep_status=self.sleep_status,
            )
            await self.relay.async_start()
            _LOGGER.info(
                "Relaying %s through the local provider port %s",
                self.config.upstream_url,
                self.config.provider_port,
            )
        else:
            options = ProviderOptions(
                token=self.config.provider_token,
                port=self.config.provider_port,
                bind=self.config.provider_bind,
            )
            self.provider = TeslaMateProvider(self.state, options)
            await self.provider.async_start()
            _LOGGER.info(
                "Tesla-compatible provider listening on %s", self.provider.url
            )
            if not problems and self.config.simulate:
                tasks.append(
                    asyncio.create_task(self._simulate_loop(), name="simulate")
                )
            elif not problems:
                tasks.append(asyncio.create_task(self._ha_loop(), name="ha"))

        await self._wait_for_stop(tasks)

    async def _wait_for_stop(self, tasks: list[asyncio.Task[Any]]) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                self._loop.add_signal_handler(sig, self._stopping.set)
            except NotImplementedError:  # pragma: no cover - non-main thread
                pass

        await self._stopping.wait()
        _LOGGER.info("Shutting down")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.relay is not None:
            await self.relay.async_stop()
        if self.provider is not None:
            await self.provider.async_stop()
        await self._stop_outside_temp()
        if self.admin is not None:
            await self.admin.async_stop()

    # -- Home Assistant integration as the live source ----------

    async def _outside_temp_loop(self) -> None:
        """Keep a fresh sensor reading for the status file and the served car."""
        while True:
            try:
                assert self.outside_temp is not None
                self.state.set_outside_temperature(await self.outside_temp.async_get())
            except Exception:  # noqa: BLE001
                _LOGGER.debug("outside temperature poll failed", exc_info=True)
            await asyncio.sleep(60)

    async def _stop_outside_temp(self) -> None:
        if self._outside_temp_task is not None:
            self._outside_temp_task.cancel()
            try:
                await self._outside_temp_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._outside_temp_task = None
        if self.outside_temp is not None:
            await self.outside_temp.async_close()
        if self.sleep_status is not None:
            await self.sleep_status.async_close()

    def _on_ha_update(
        self,
        raw: dict,
        when: datetime | None,
        connected: bool,
        xos_version: str | None,
    ) -> None:
        if not raw:
            return
        self.state.update_poll_status(mqtt_connected=connected)
        self.state.set_raw_snapshot(raw, when=when)
        if xos_version:
            version = str(xos_version).strip()
            if version.upper().startswith("XOS "):
                version = version[4:].strip()
            self.state.set_xos_version(version)

    async def _ha_loop(self) -> None:
        source = HaSource(
            self.config.ha_url,
            self.config.ha_token,
            self.config.ha_entity_prefix,
            self._on_ha_update,
        )
        _LOGGER.info(
            "Reading live telemetry from Home Assistant at %s (%s)",
            self.config.ha_url,
            self.config.ha_entity_prefix,
        )
        await source.run()
        self._last_error = source.last_error

    # -- simulation -------------------------------------------

    async def _simulate_loop(self) -> None:
        # There is no broker in simulation, but the provider reads the flag to
        # decide whether the car is reachable at all.
        self.state.update_poll_status(mqtt_connected=True)
        path = self.config.simulate_file
        _LOGGER.info("Simulating telemetry from %s", path)
        delay = max(0.0, self.config.simulate_delay)
        if delay:
            _LOGGER.info("Replay starts in %.0fs (XPENG_SIMULATE_DELAY)", delay)
            await asyncio.sleep(delay)
        speed = max(0.01, self.config.simulate_speed)
        while True:
            frames = _load_frames(path)
            if not frames:
                _LOGGER.error("no frames in %s; stopping", path)
                self._stopping.set()
                return
            _LOGGER.info("Replaying %d frames at %.1fx", len(frames), speed)
            previous: float | None = None
            for frame in frames:
                stamp = float(frame.get("time") or 0)
                delay = 0.0
                if previous is not None and stamp > previous:
                    delay = (stamp - previous) / speed
                previous = stamp
                if delay:
                    await asyncio.sleep(min(delay, 30.0))
                raw = frame.get("raw") or {}
                if raw:
                    self.state.set_raw_snapshot(
                        raw, when=datetime.now(timezone.utc)
                    )
            if not self.config.simulate_loop:
                _LOGGER.info("Replay finished")
                self._stopping.set()
                return

    # -- observability ----------------------------------------

    @property
    def _mode(self) -> str:
        return "simulate" if self.config.simulate else self.config.source

    def _admin_status(self) -> dict[str, Any]:
        """What the settings page needs to see, in one call."""
        status: dict[str, Any] = {
            "mode": self._mode,
            "vin": self.config.vin,
            "uptime_seconds": round(time.time() - self._started_at, 1),
            "mqtt_connected": bool(self.state.poll_status.get("mqtt_connected")),
            "last_data_timestamp": (
                self.state.last_data_timestamp.isoformat()
                if self.state.last_data_timestamp
                else None
            ),
            "soc": self.state.data.get("instant", {})
            .get("charge", {})
            .get("battery_soc")
            if isinstance(self.state.data, dict)
            else None,
            "odometer_km": self.state.data.get("instant", {})
            .get("odometer", {})
            .get("total_mileage")
            if isinstance(self.state.data, dict)
            else None,
            "xos_version": self.state.xos_version,
            "last_error": self._last_error,
            "outside_temp_entity": getattr(self.outside_temp, "entity_id", None),
            "outside_temp_c": getattr(self.outside_temp, "celsius", None),
            "outside_temp_error": getattr(self.outside_temp, "last_error", None),
            "reported_state": getattr(self.relay, "reported_state", lambda: None)()
            if self.relay is not None
            else None,
            "asleep_after_seconds": self.config.asleep_after_seconds,
            "polling_status": getattr(self.sleep_status, "raw_status", None),
            "polling_asleep": getattr(self.sleep_status, "is_asleep", None),
        }
        if self.relay is not None:
            status.update(
                {
                    "upstream_url": self.config.upstream_url,
                    "relay_requests": self.relay.requests,
                    "relay_stream_frames": self.relay.frames,
                }
            )
        return status

    async def _status_loop(self) -> None:
        while True:
            await asyncio.sleep(STATUS_INTERVAL)
            snap = self.state.snapshot()
            if self.relay is not None:
                status = {
                    "mode": "provider",
                    "vin": self.config.vin,
                    "uptime_seconds": round(time.time() - self._started_at, 1),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "upstream_url": self.config.upstream_url,
                    "provider_port": self.config.provider_port,
                    "relay_requests": self.relay.requests,
                    "relay_stream_frames": self.relay.frames,
                    "outside_temp_c": getattr(self.outside_temp, "celsius", None),
                    "outside_temp_entity": getattr(self.outside_temp, "entity_id", None),
                    "last_error": self._last_error,
                }
                _write_json_atomic(self.config.status_file, status)
                continue
            status = {
                "mode": self._mode,
                "vin": self.state.vin,
                "uptime_seconds": round(time.time() - self._started_at, 1),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "mqtt_connected": bool(self.state.poll_status.get("mqtt_connected")),
                "last_data_timestamp": (
                    self.state.last_data_timestamp.isoformat()
                    if self.state.last_data_timestamp
                    else None
                ),
                "charging": is_charging(self.state.data),
                "driving": is_driving(self.state.data),
                "soc": snap.raw.get("instant", {}).get("charge", {}).get("battery_soc")
                if isinstance(snap.raw, dict)
                else None,
                "odometer_km": snap.raw.get("instant", {})
                .get("odometer", {})
                .get("total_mileage")
                if isinstance(snap.raw, dict)
                else None,
                "xos_version": self.state.xos_version,
                "provider_port": self.provider.bound_port if self.provider else None,
                "last_error": self._last_error,
            }
            _write_json_atomic(self.config.status_file, status)


def _load_frames(path: str) -> list[dict[str, Any]]:
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if isinstance(payload, dict) and isinstance(payload.get("frames"), list):
        return payload["frames"]
    if isinstance(payload, list):
        return payload
    return []


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


async def async_main() -> int:
    try:
        base = load_config()
        config = load_runtime_config(base.runtime_file)
        problems = config.validate()
    except ConfigError as exc:
        print(f"configuration error: {exc}", flush=True)
        return 2
    _configure_logging(config.log_level)
    for problem in problems:
        _LOGGER.error("configuration: %s", problem)
    engine = Engine(config)
    await engine.run()
    return 0


def main() -> int:
    return asyncio.run(async_main())
