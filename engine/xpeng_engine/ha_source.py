"""Live telemetry read from an XPENG Home Assistant integration.

XPENG allows one live session per account, and the xpengtoolkit integration on a
Home Assistant host holds it. This source reads that host's states.

It subscribes to Home Assistant's `state_changed` events for one entity prefix,
rebuilds XPENG's telemetry tree (`instant`/`interval`) and hands it to the
engine's state store. Home Assistant sends one event per entity, so the events
of one car frame are collected for a moment and published together.

The mapping below is deliberately the integration's own semantics, which are not
always the obvious ones:

* `driver_door_lock_st` is **1 = locked, 0 = unlocked**, and HA's lock binary
  sensor is **on = unlocked**, so it has to be inverted twice.
* Shift states are 0 N, 1 D, 2 R, 3/4 P.
* Charging state codes are 0 disconnected, 1 connected, 2 charging, 3 complete,
  4 error, 8 idle, 15 unlabelled.
* The integration's passthrough sensors are text ("Charging", "P"), not codes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable

try:  # aiohttp is an engine dependency; the import is kept local for tests
    import aiohttp
except ImportError:  # pragma: no cover
    aiohttp = None

_LOGGER = logging.getLogger(__name__)

#: How long the events of one car frame are collected before a publish.
COLLECT_SECONDS = 1.0

RECONNECT_MIN_SECONDS = 5.0
RECONNECT_MAX_SECONDS = 60.0
#: A subscription that lived this long was healthy: the next pause is the
#: shortest one again.
STABLE_SECONDS = 60.0

#: Entity states that carry no value. The last good value stays in use, so a
#: restart of Home Assistant does not end a drive or a charge.
NO_VALUE_STATES = {"", "unknown", "unavailable", "none"}

SESSION_ENERGY = "charge_session_energy"

SHIFT_STATES = {"N": 0, "D": 1, "R": 2, "P": 3}
CHARGING_STATES = {
    "Disconnected": 0,
    "Connected": 1,
    "Charging": 2,
    "Complete": 3,
    "Error": 4,
    "Idle": 8,
    "Scheduled": 15,
}

#: Everything the telemetry tree needs. Absent entities simply stay absent.
SENSORS = {
    "battery",
    "range",
    "odometer",
    "speed",
    "shift_state",
    "latitude",
    "longitude",
    "heading",
    "cabin_temperature",
    "set_temperature",
    "charge_power",
    "charge_voltage",
    "charge_current",
    "charging_state",
    "max_charge",
    SESSION_ENERGY,
    "tyre_pressure_front_left",
    "tyre_pressure_front_right",
    "tyre_pressure_rear_left",
    "tyre_pressure_rear_right",
    "last_data_update",
    "xos_version",
}
BINARY_SENSORS = {
    "charging",
    "plugged_in",
    "lock",
    "driver_door",
    "passenger_door",
    "rear_left_door",
    "rear_right_door",
    "bonnet",
    "trunk",
    "sentinel_mode",
    "x_guard_camera",
    "mqtt_connected",
    "climate",
}

DOMAINS = {"sensor", "binary_sensor", "device_tracker"}

#: Home Assistant sends each value in the unit that the user chose for the entity:
#: the factor to the km, km/h and kPa of XPENG.
UNIT_FACTORS = {"mi": 1.609344, "mph": 1.609344, "psi": 6.894757, "bar": 100.0}


def _metric(state: str, unit: str) -> str:
    try:
        value = float(state)
    except ValueError:
        return state
    if unit == "\u00b0F":
        return str((value - 32) / 1.8)
    return str(value * UNIT_FACTORS[unit]) if unit in UNIT_FACTORS else state


def _number(values: dict[str, str], key: str) -> float | None:
    raw = values.get(key)
    if raw is None:
        return None
    try:
        return float(str(raw).split()[0])
    except (TypeError, ValueError):
        return None


def _on(values: dict[str, str], key: str) -> bool | None:
    raw = values.get(key)
    if raw is None:
        return None
    return str(raw).strip().lower() in ("on", "true", "1", "open", "home")


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text in ("unknown", "unavailable", "None", ""):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def build_raw(values: dict[str, str]) -> tuple[dict[str, Any], datetime | None, bool]:
    """Build the XPENG telemetry tree from HA entity states.

    Returns ``(raw, data_timestamp, mqtt_connected)``. The timestamp is the
    integration's own ``last_data_update``: the provider uses it to tell a
    parked-but-current car from a sleeping one, so inventing "now" here would
    keep a sleeping car looking online forever.
    """
    soc = _number(values, "battery")
    range_km = _number(values, "range")
    odometer = _number(values, "odometer")
    speed = _number(values, "speed")
    latitude = _number(values, "latitude")
    longitude = _number(values, "longitude")
    heading = _number(values, "heading")
    cabin = _number(values, "cabin_temperature")
    set_temp = _number(values, "set_temperature")
    charge_power = _number(values, "charge_power")
    charge_voltage = _number(values, "charge_voltage")
    charge_current = _number(values, "charge_current")
    max_charge = _number(values, "max_charge")
    plugged = _on(values, "plugged_in")
    shift_text = str(values.get("shift_state") or "").strip().upper()
    shift_code = SHIFT_STATES.get(shift_text)
    charging_text = str(values.get("charging_state") or "").strip()
    charging_code = CHARGING_STATES.get(charging_text, 15 if charging_text else None)
    if plugged and charging_code in (None, 0):
        charging_code = 1
    trunk = _on(values, "trunk")
    bonnet = _on(values, "bonnet")
    driving = bool(speed and speed > 0.5) or shift_text in ("D", "R", "N")

    instant: dict[str, Any] = {
        "charge": {
            "battery_soc": int(round(soc)) if soc is not None else None,
            "charging_state": charging_code,
            "max_range_charge": int(round(max_charge)) if max_charge is not None else None,
            "charge_capacity": _number(values, SESSION_ENERGY),
            "charge_gun_status": 1 if plugged else 0,
            "charge_connector_status": 7 if plugged else 0,
            "slow_charge_port_status": 2 if plugged else 0,
        },
        "odometer": {
            "total_mileage": odometer,
            "avalible_driving_distance": range_km,
        },
        "drive": {"shift_state": shift_code},
        "ext": {
            "vehicleMode": 2 if driving else 0,
            "soldier_camera_status": 1 if _on(values, "sentinel_mode") or _on(values, "x_guard_camera") else 0,
        },
        "door": {
            "driver_door_lock_st": 0 if _on(values, "lock") else 1,
            "driver_door_ajar_st": 1 if _on(values, "driver_door") else 0,
            "passenger_door_ajar_st": 1 if _on(values, "passenger_door") else 0,
            "rear_left_door_ajar_st": 1 if _on(values, "rear_left_door") else 0,
            "rear_right_door_ajar_st": 1 if _on(values, "rear_right_door") else 0,
            "bonnet_ajar_st": None if bonnet is None else int(bonnet),
        },
        "tail": {"tail_status": None if trunk is None else int(trunk)},
        "tpms": {
            "tpms_pressure_fl": _number(values, "tyre_pressure_front_left"),
            "tpms_pressure_fr": _number(values, "tyre_pressure_front_right"),
            "tpms_pressure_rl": _number(values, "tyre_pressure_rear_left"),
            "tpms_pressure_rr": _number(values, "tyre_pressure_rear_right"),
        },
        "hvac": {
            "hvac_inner_temp_float": cabin,
            "hvac_temp_float": set_temp,
            "hvac_on": 1 if _on(values, "climate") else 0,
        },
    }
    interval: dict[str, Any] = {
        "drive": {
            "latitude": latitude,
            "longitude": longitude,
            "speed": speed,
            "angle": heading,
        },
        "charge": {
            "power": charge_power,
            "voltage": charge_voltage,
            "electricity": charge_current,
        },
    }
    raw = {"instant": instant, "interval": interval}
    connected = _on(values, "mqtt_connected")
    return raw, parse_timestamp(values.get("last_data_update")), bool(connected) if connected is not None else True


class TokenRefused(Exception):
    """Home Assistant does not accept the token."""


class HaSource:
    """Subscribes to one XPENG integration's entities and publishes telemetry."""

    def __init__(
        self,
        base_url: str,
        token: str,
        entity_prefix: str,
        on_update: Callable[[dict[str, Any], datetime | None, bool, str | None], None],
        *,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.prefix = entity_prefix.strip()
        self.on_update = on_update
        self.timeout = timeout
        self.values: dict[str, str] = {}
        self.last_error: str | None = None
        self._published: dict[str, str] = {}
        self._pending: asyncio.TimerHandle | None = None
        self._subscribed_at: float | None = None
        self._energy_checked = False

    # -- entity bookkeeping -----------------------------------

    def _suffix(self, entity_id: str) -> str | None:
        domain, _, object_id = entity_id.partition(".")
        if domain not in DOMAINS:
            return None
        prefix = f"{self.prefix}_"
        if not object_id.startswith(prefix):
            return None
        suffix = object_id[len(prefix):]
        if domain == "sensor" and suffix in SENSORS:
            return suffix
        if domain == "binary_sensor" and suffix in BINARY_SENSORS:
            return suffix
        if domain == "device_tracker" and suffix == "location":
            return "location"
        return None

    def apply_state(self, entity_id: str, state: str, unit: str = "") -> bool:
        """Take one entity state; False when the entity is not part of the telemetry."""
        suffix = self._suffix(entity_id)
        if suffix is None:
            return False
        if suffix == "location":
            # device_tracker carries coordinates in attributes only.
            return False
        if state.strip().lower() not in NO_VALUE_STATES:
            self.values[suffix] = _metric(state, unit)
        return True

    def apply_attributes(self, entity_id: str, attributes: dict[str, Any]) -> bool:
        if self._suffix(entity_id) != "location":
            return False
        latitude = attributes.get("latitude")
        longitude = attributes.get("longitude")
        if latitude is None or longitude is None:
            return False
        self.values["latitude"] = str(latitude)
        self.values["longitude"] = str(longitude)
        return True

    def _collect(self) -> None:
        if self._pending is None:
            self._pending = asyncio.get_running_loop().call_later(
                COLLECT_SECONDS, self.publish
            )

    def publish(self) -> None:
        """Hand over the collected values, if one of them changed."""
        self._pending = None
        if self.values == self._published:
            return
        self._published = dict(self.values)
        raw, when, connected = build_raw(self.values)
        self.on_update(raw, when, connected, self.values.get("xos_version"))

    # -- transport --------------------------------------------

    async def _load_states(self, session: "aiohttp.ClientSession") -> None:
        headers = {"Authorization": f"Bearer {self._token}"}
        async with session.get(f"{self.base_url}/api/states", headers=headers) as response:
            if response.status == 401:
                raise TokenRefused
            response.raise_for_status()
            states = await response.json()
        found = set()
        for state in states or []:
            entity_id = state.get("entity_id", "")
            attributes = state.get("attributes") or {}
            applied = self.apply_state(
                entity_id, str(state.get("state", "")), attributes.get("unit_of_measurement", "")
            )
            if self.apply_attributes(entity_id, attributes) or applied:
                found.add(self._suffix(entity_id))
        _LOGGER.info("HA source: %d relevant entities under %s", len(found), self.prefix)
        if found and not self._energy_checked:
            self._energy_checked = True
            if SESSION_ENERGY not in found:
                _LOGGER.warning(
                    "sensor.%s_%s does not exist in Home Assistant; "
                    "charges are not recorded without that sensor",
                    self.prefix,
                    SESSION_ENERGY,
                )
        self.publish()

    async def run(self) -> None:
        """Read until cancelled, or until Home Assistant refuses the token."""
        if aiohttp is None:
            raise RuntimeError("aiohttp is required for the HA source")
        pause = RECONNECT_MIN_SECONDS
        while True:
            self._subscribed_at = None
            reason = "connection closed"
            try:
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=self.timeout)
                ) as session:
                    await self._listen(session)
            except TokenRefused:
                # Home Assistant can ban an address that repeats a refused token.
                self.last_error = "Home Assistant refused the token"
                _LOGGER.error(
                    "Home Assistant refused the token of the HA source: not sent again until a restart"
                )
                return
            except Exception as exc:  # noqa: BLE001 - reconnect forever
                reason = str(exc) or type(exc).__name__
            if (
                self._subscribed_at is not None
                and time.monotonic() - self._subscribed_at >= STABLE_SECONDS
            ):
                pause = RECONNECT_MIN_SECONDS
            _LOGGER.warning("HA source disconnected (%s); retrying in %.0fs", reason, pause)
            await asyncio.sleep(pause)
            pause = min(pause * 2, RECONNECT_MAX_SECONDS)

    async def _listen(self, session: "aiohttp.ClientSession") -> None:
        ws_url = self.base_url.replace("https://", "wss://").replace("http://", "ws://")
        async with session.ws_connect(f"{ws_url}/api/websocket", heartbeat=30) as ws:
            first = await ws.receive_json()
            if first.get("type") != "auth_required":
                _LOGGER.debug("unexpected HA websocket greeting: %s", first.get("type"))
            await ws.send_json({"type": "auth", "access_token": self._token})
            auth = await ws.receive_json()
            if auth.get("type") == "auth_invalid":
                raise TokenRefused
            if auth.get("type") != "auth_ok":
                raise RuntimeError(f"HA authentication failed: {auth.get('type')}")
            await ws.send_json(
                {
                    "id": 1,
                    "type": "subscribe_events",
                    "event_type": "state_changed",
                }
            )
            result = await ws.receive_json()
            if not result.get("success"):
                raise RuntimeError(f"HA refused the subscription: {result.get('error')}")
            self._subscribed_at = time.monotonic()
            _LOGGER.info("HA source: subscribed to state_changed")
            # After the subscription, so that no change falls between the two.
            await self._load_states(session)
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                payload = json.loads(message.data)
                if payload.get("type") != "event":
                    continue
                event = payload.get("event") or {}
                data = event.get("data") or {}
                entity_id = data.get("entity_id", "")
                new_state = data.get("new_state") or {}
                attributes = new_state.get("attributes") or {}
                applied = self.apply_state(
                    entity_id, str(new_state.get("state", "")), attributes.get("unit_of_measurement", "")
                )
                if self.apply_attributes(entity_id, attributes) or applied:
                    self._collect()
