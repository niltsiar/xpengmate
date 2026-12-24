"""The engine's state store, shaped like the Home Assistant coordinator.

``teslamate_mapping.snapshot_from_coordinator()`` reads a fixed set of attributes
off the integration's ``XPengDataCoordinator``. Reproducing that attribute
surface here - rather than forking the mapping - is deliberate: the mapping is
the part with the TeslaMate rules encoded in it (miles, millisecond timestamps,
the five state blocks).

Everything runs on the asyncio loop.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from .teslamate_mapping import Telemetry, snapshot_from_coordinator

_LOGGER = logging.getLogger(__name__)


class EngineState:
    """Everything known about one car, in the attribute set the mapping reads.

    The attributes keep the coordinator's names on purpose so the vendored
    mapping needs no adapter. Without a VIN there is no car to serve.
    """

    def __init__(
        self,
        vin: str,
        name: str | None = None,
    ) -> None:
        self.vin = vin
        self.nick_name = name
        self.xos_version: str | None = None
        self.weather: dict[str, Any] = {}
        self.data: dict[str, Any] = {}
        self.last_data_timestamp: datetime | None = None
        self.poll_status: dict[str, Any] = {"mqtt_connected": False}
        self._listeners: list[Callable[[], None]] = []

    # -- listener plumbing ------------------------------------

    def add_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(callback)

        def remove() -> None:
            if callback in self._listeners:
                self._listeners.remove(callback)

        return remove

    def _notify(self) -> None:
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - a listener must not stop the rest
                _LOGGER.warning("engine state listener failed", exc_info=True)

    # -- the SnapshotSource contract --------------------------

    def snapshots(self) -> Sequence[Telemetry]:
        return [self.snapshot()] if self.vin else []

    def snapshot(self) -> Telemetry:
        return snapshot_from_coordinator(self)

    # -- writers ----------------------------------------------

    def set_raw_snapshot(self, raw: dict[str, Any], when: datetime | None = None) -> None:
        """Install a state tree (HA source, simulator).

        ``when`` is the moment the *car* reported this data, which for the Home
        Assistant source is the integration's own ``last_data_update`` and can be
        minutes old on a sleeping car. The mapping derives the silence of the car
        from it.
        """
        if not isinstance(raw, dict) or not raw:
            return
        self.data = raw
        self.last_data_timestamp = when or datetime.now(timezone.utc)
        self._notify()

    def set_outside_temperature(self, celsius: float | None) -> None:
        self.weather = {"realtimeTemperature": celsius}

    def set_xos_version(self, version: str | None) -> None:
        """Record the car's XOS/OTA version.

        TeslaMate writes a row to ``updates`` when ``vehicle_state.car_version``
        changes, so this single string is what turns XPENG OTA history into the
        TeslaMate Updates dashboard.
        """
        if not version:
            return
        version = str(version).strip()
        if not version or version == self.xos_version:
            return
        self.xos_version = version
        _LOGGER.info("XOS version is now %s", version)
        self._notify()

    def update_poll_status(self, **fields: Any) -> None:
        self.poll_status.update(fields)
