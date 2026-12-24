"""Engine configuration, entirely from environment variables.

The engine is a container: one car, one config, no UI. Everything that differs
between installs is an environment variable, and everything that has a sane
default does.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}

SOURCES = ("provider", "ha")
#: Still found in the .env or the runtime file of an install. The engine starts
#: with it, so that the settings page can set another source.
REMOVED_SOURCE = "xpeng"


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value is None else value.strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = _env(name).lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return default


class ConfigError(RuntimeError):
    """A configuration problem that must stop the engine rather than be guessed."""


@dataclass(frozen=True)
class Config:
    # -- what to log ------------------------------------------------
    vin: str = ""

    # -- the Tesla-compatible server TeslaMate/xpengmate talks to ----
    provider_bind: str = "0.0.0.0"
    provider_port: int = 8201
    provider_token: str = ""

    # -- data source ------------------------------------------------
    #: "provider" - relay a Tesla-compatible XPENG provider (xpengtoolkit 0.6.16+)
    #: "ha"       - read live telemetry from an XPENG integration's entities
    source: str = "provider"
    #: The upstream provider the relay mode points at (usually the integration's
    #: own provider, e.g. http://homeassistant.local:8200).
    upstream_url: str = ""
    upstream_token: str = ""
    ha_url: str = ""
    ha_token: str = ""
    ha_entity_prefix: str = ""
    #: Optional Home Assistant sensor used for the outside temperature instead
    #: of the provider's own weather value (e.g.
    #: sensor.xpeng_123456_weather_at_vehicle).
    outside_temp_entity: str = ""
    #: How long (seconds) a parked car with no fresh telemetry is still reported
    #: as "online" to the app. The provider's own threshold is two hours, which
    #: keeps a parked XPENG looking awake; TeslaMate's asleep behaviour only
    #: starts when the provider says asleep, so this is deliberately shorter.
    asleep_after_seconds: float = 900.0
    #: The integration's polling-status entity (sensor.<prefix>_polling_status)
    #: tells us when a parked car has actually gone quiet (Silent) or is awake
    #: (Active); this is more precise than telemetry age, which the integration's
    #: passive polls keep resetting. Uses its own HA URL/token because the
    #: provider source may live on a different Home Assistant than the outside
    #: temperature sensor.
    sleep_status_url: str = ""
    sleep_status_token: str = ""
    sleep_status_entity: str = ""

    # -- settings / administration ---------------------------------
    #: A second HTTP listener, local to the compose network, that the XpengMate
    #: settings page talks to. It never serves vehicle data.
    admin_bind: str = "0.0.0.0"
    admin_port: int = 8202
    admin_token: str = ""
    runtime_file: str = "/data/config/engine.json"

    # -- boot policy ------------------------------------------------
    #: Start with an incomplete configuration, so that the settings page can
    #: complete it. The car reports ``offline``; nothing is invented.
    allow_offline: bool = False

    # -- simulation (no XPENG connection; replays recorded telemetry) --
    simulate: bool = False
    simulate_file: str = ""
    simulate_speed: float = 60.0
    simulate_loop: bool = False
    #: Seconds to wait before the replay starts, so a fresh stack can boot and
    #: sign in before the (compressed) timeline runs past it.
    simulate_delay: float = 0.0

    # -- observability ----------------------------------------------
    status_file: str = "/data/state/status.json"
    log_level: str = "INFO"

    def source_problems(self) -> list[str]:
        """What keeps the selected source from starting."""
        if self.simulate:
            if not self.simulate_file:
                return ["XPENG_SIMULATE_FILE is required in simulate mode"]
            return []
        if self.source == REMOVED_SOURCE:
            return [
                "the direct XPENG source (XPENG_SOURCE=xpeng) no longer exists; "
                "set XPENG_SOURCE to provider or ha, or choose the source on the settings page"
            ]
        if self.source not in SOURCES:
            return [f"XPENG_SOURCE must be provider or ha (got {self.source!r})"]
        if self.source == "provider":
            required = {
                "XPENG_PROVIDER_UPSTREAM_URL": self.upstream_url,
                "XPENG_PROVIDER_UPSTREAM_TOKEN": self.upstream_token,
            }
        else:
            required = {
                "XPENG_VIN": self.vin,
                "XPENG_HA_URL": self.ha_url,
                "XPENG_HA_TOKEN": self.ha_token,
                "XPENG_HA_ENTITY_PREFIX (e.g. xpeng_123456)": self.ha_entity_prefix,
            }
        return [
            f"{name} is required when XPENG_SOURCE={self.source}"
            for name, value in required.items()
            if not value
        ]

    def validate(self) -> list[str]:
        """Return the problems the engine can start with; raise for the others."""
        problems = self.source_problems()
        removed = not self.simulate and self.source == REMOVED_SOURCE
        if not self.simulate and self.source == "provider" and not self.vin:
            problems.append("XPENG_VIN is required when XPENG_SOURCE=provider")
        blocking = [] if self.allow_offline or removed else list(problems)
        if len(self.provider_token) < 8:
            blocking.append(
                "XPENG_PROVIDER_TOKEN must be set (at least 8 characters); "
                "xpengmate sends it as TOKEN and every provider route needs it"
            )
        if blocking:
            raise ConfigError("; ".join(blocking))
        return problems


def load_config() -> Config:
    return Config(
        vin=_env("XPENG_VIN"),
        provider_bind=_env("XPENG_PROVIDER_BIND", "0.0.0.0"),
        provider_port=_env_int("XPENG_PROVIDER_PORT", 8201),
        provider_token=_env("XPENG_PROVIDER_TOKEN"),
        source=_env("XPENG_SOURCE").lower() or "provider",
        upstream_url=_env("XPENG_PROVIDER_UPSTREAM_URL"),
        upstream_token=_env("XPENG_PROVIDER_UPSTREAM_TOKEN"),
        admin_bind=_env("XPENG_ADMIN_BIND", "0.0.0.0"),
        admin_port=_env_int("XPENG_ADMIN_PORT", 8202),
        admin_token=_env("XPENG_ADMIN_TOKEN") or _env("XPENG_PROVIDER_TOKEN"),
        runtime_file=_env("XPENG_RUNTIME_FILE", "/data/config/engine.json"),
        ha_url=_env("XPENG_HA_URL"),
        ha_token=_env("XPENG_HA_TOKEN"),
        ha_entity_prefix=_env("XPENG_HA_ENTITY_PREFIX"),
        outside_temp_entity=_env("XPENG_OUTSIDE_TEMP_ENTITY"),
        asleep_after_seconds=_env_float("XPENG_ASLEEP_AFTER", 900.0),
        sleep_status_url=_env("XPENG_SLEEP_STATUS_URL"),
        sleep_status_token=_env("XPENG_SLEEP_STATUS_TOKEN"),
        sleep_status_entity=_env("XPENG_SLEEP_STATUS_ENTITY"),
        allow_offline=_env_bool("XPENG_ALLOW_OFFLINE", False),
        simulate=_env_bool("XPENG_SIMULATE", False),
        simulate_file=_env("XPENG_SIMULATE_FILE"),
        simulate_speed=_env_float("XPENG_SIMULATE_SPEED", 60.0),
        simulate_loop=_env_bool("XPENG_SIMULATE_LOOP", False),
        simulate_delay=_env_float("XPENG_SIMULATE_DELAY", 0.0),
        status_file=_env("XPENG_STATUS_FILE", "/data/state/status.json"),
        log_level=_env("XPENG_LOG_LEVEL", "INFO").upper(),
    )
