"""The engine's settings API: read/modify the data source.

The XpengMate web UI is the only intended caller. It listens on its own port on
the compose network (never exposed publicly), requires the provider token, and
never returns a secret - only whether one is configured.

Applying a change restarts the engine process; compose's `restart: always`
brings it back on the new configuration. A few seconds of the provider being
unavailable is preferable to every settings write needing a rewrite of a running
source in place.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Callable

try:
    import aiohttp
    from aiohttp import web
except ImportError:  # pragma: no cover
    aiohttp = None
    web = None

from . import runtime
from .config import SOURCES

_LOGGER = logging.getLogger(__name__)

_CHOOSE_SOURCE = "Choose the provider source or the Home Assistant source."


class AdminServer:
    def __init__(
        self,
        *,
        config: Any,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        restart: Callable[[], None] | None = None,
        port: int | None = None,
        bind: str | None = None,
        token: str | None = None,
    ) -> None:
        self.config = config
        self._status_provider = status_provider or (lambda: {})
        self._restart = restart or self._default_restart
        self._port = port if port is not None else config.admin_port
        self._bind = bind if bind is not None else config.admin_bind
        self._token = token if token is not None else config.admin_token
        self._runner: Any = None
        self._site: Any = None
        self._session: "aiohttp.ClientSession | None" = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @staticmethod
    def _default_restart() -> None:
        asyncio.get_running_loop().call_later(0.6, os._exit, 0)

    # -- lifecycle --------------------------------------------

    async def async_start(self) -> None:
        if web is None:
            raise RuntimeError("aiohttp is not available")
        self._loop = asyncio.get_running_loop()
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=10)
        )
        app = web.Application(middlewares=[self._middleware])
        app.router.add_get("/status", self._handle_status)
        app.router.add_get("/config", self._handle_get_config)
        app.router.add_put("/config", self._handle_put_config)
        app.router.add_post("/test", self._handle_test)
        app.router.add_post("/restart", self._handle_restart)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self._bind, self._port)
        await self._site.start()
        _LOGGER.info("Settings API listening on %s:%s", self._bind, self._port)

    async def async_stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    @web.middleware
    async def _middleware(self, request: "web.Request", handler: Callable) -> Any:
        if self._token:
            header = request.headers.get("Authorization", "")
            scheme, _, value = header.partition(" ")
            if not (scheme.lower() == "bearer" and value.strip() == self._token):
                return web.json_response(
                    {"error": "invalid_token", "error_description": "admin token required"},
                    status=401,
                )
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("admin request failed", exc_info=True)
            return web.json_response({"error": str(exc)}, status=500)

    # -- handlers ---------------------------------------------

    async def _handle_status(self, request: "web.Request") -> "web.Response":
        payload: dict[str, Any] = {
            "ok": True,
            "source": self.config.source,
            "provider_port": self.config.provider_port,
            "admin_port": self._port,
            "config": runtime.sanitized(self.config),
        }
        payload.update(self._status_provider() or {})
        if self.config.source == "provider" and self.config.upstream_url:
            payload["upstream"] = await self._probe_upstream(
                self.config.upstream_url, self.config.upstream_token
            )
        return web.json_response(payload)

    async def _handle_get_config(self, request: "web.Request") -> "web.Response":
        return web.json_response(runtime.sanitized(self.config))

    async def _handle_put_config(self, request: "web.Request") -> "web.Response":
        try:
            update = await request.json()
        except ValueError:
            return web.json_response({"error": "invalid JSON"}, status=400)
        if not isinstance(update, dict):
            return web.json_response({"error": "body must be an object"}, status=400)
        allowed = set(runtime.EDITABLE.values())
        unknown = set(update) - allowed
        if unknown:
            return web.json_response(
                {"error": f"unknown settings: {', '.join(sorted(unknown))}"}, status=400
            )
        if update.get("source") and update["source"] not in SOURCES:
            return web.json_response({"error": "invalid source"}, status=400)
        problem = self._stored_token_leak(update) or self._validate_effective(update)
        if problem:
            return web.json_response({"error": problem}, status=400)
        runtime.write_runtime(self.config.runtime_file, update)
        _LOGGER.info("settings updated: %s", sorted(update))
        asyncio.get_running_loop().call_later(0.4, self._restart)
        return web.json_response({"ok": True, "restarting": True})

    async def _handle_test(self, request: "web.Request") -> "web.Response":
        try:
            payload = await request.json()
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        source = str(payload.get("source") or self.config.source)
        problem = self._stored_token_leak(payload)
        if problem:
            return web.json_response({"ok": False, "error": problem}, status=400)
        if source == "provider":
            url = str(payload.get("provider_url") or self.config.upstream_url)
            token = str(payload.get("provider_token") or self.config.upstream_token)
            if not url or not token:
                return web.json_response(
                    {"ok": False, "error": "provider URL and token are required"},
                    status=400,
                )
            probe = await self._probe_provider(url, token)
            return web.json_response(probe)
        if source == "ha":
            url = str(payload.get("ha_url") or self.config.ha_url)
            token = str(payload.get("ha_token") or self.config.ha_token)
            prefix = str(payload.get("ha_entity_prefix") or self.config.ha_entity_prefix)
            if not url or not token:
                return web.json_response(
                    {"ok": False, "error": "HA URL and token are required"}, status=400
                )
            probe = await self._probe_ha(url, token, prefix)
            return web.json_response(probe)
        return web.json_response({"ok": False, "error": _CHOOSE_SOURCE}, status=400)

    async def _handle_restart(self, request: "web.Request") -> "web.Response":
        asyncio.get_running_loop().call_later(0.4, self._restart)
        return web.json_response({"ok": True, "restarting": True})

    def _stored_token_leak(self, payload: dict[str, Any]) -> str | None:
        """Refuse a new address without its token: the stored token belongs to the stored address."""
        for name, url_key, stored_url, token_key, stored_token in (
            ("provider", "provider_url", self.config.upstream_url, "provider_token", self.config.upstream_token),
            ("Home Assistant", "ha_url", self.config.ha_url, "ha_token", self.config.ha_token),
        ):
            url = str(payload.get(url_key) or "").strip().rstrip("/")
            token = str(payload.get(token_key) or "").strip()
            if url and stored_token and not token and url != stored_url.strip().rstrip("/"):
                return f"The {name} URL is new. Enter the token for it too."
        return None

    def _validate_effective(self, update: dict[str, Any]) -> str | None:
        """Reject a change the engine could not start with, before writing it.

        The form sends only what changed, so validation merges the update over
        the runtime file and the environment defaults - the settings that will
        actually be in force after the restart.
        """
        stored = runtime.read_runtime(self.config.runtime_file)
        effective = {**stored, **{k: v for k, v in update.items() if v not in (None, "")}}
        source = str(effective.get("source") or self.config.source)

        def value(key: str, fallback: str = "") -> str:
            return str(effective.get(key) or fallback or "").strip()

        if source == "provider":
            missing = []
            if not value("provider_url", self.config.upstream_url):
                missing.append("provider URL")
            if not value("provider_token", self.config.upstream_token):
                missing.append("provider token")
            if missing:
                return (
                    "The provider source needs a " + " and a ".join(missing) +
                    ". Enter them and save again."
                )
        elif source == "ha":
            missing = []
            if not value("ha_url", self.config.ha_url):
                missing.append("Home Assistant URL")
            if not value("ha_token", self.config.ha_token):
                missing.append("Home Assistant token")
            if not value("ha_entity_prefix", self.config.ha_entity_prefix):
                missing.append("entity prefix")
            if not value("vin", self.config.vin):
                missing.append("VIN")
            if missing:
                return (
                    "The Home Assistant entity source needs a " + ", ".join(missing) +
                    ". Enter them and save again."
                )
        else:
            return _CHOOSE_SOURCE
        return None

    # -- probes -----------------------------------------------

    async def _probe_upstream(self, url: str, token: str) -> dict[str, Any]:
        return await self._probe_provider(url, token)

    async def _probe_provider(self, url: str, token: str) -> dict[str, Any]:
        url = url.rstrip("/")
        result: dict[str, Any] = {"url": url, "ok": False}
        try:
            assert self._session is not None
            async with self._session.get(f"{url}/healthz") as response:
                result["health_status"] = response.status
                try:
                    result["health"] = await response.json()
                except Exception:  # noqa: BLE001
                    result["health"] = (await response.text())[:200]
        except Exception as exc:  # noqa: BLE001
            result["health_error"] = str(exc)
            return result
        try:
            headers = {"Authorization": f"Bearer {token}"}
            async with self._session.get(f"{url}/api/1/products", headers=headers) as response:
                result["products_status"] = response.status
                if response.status == 200:
                    body = await response.json()
                    cars = body.get("response") or []
                    result["cars"] = [
                        {"id": car.get("id"), "vin": car.get("vin"), "state": car.get("state")}
                        for car in cars
                        if isinstance(car, dict)
                    ]
                    result["ok"] = bool(result["health"].get("ok")) and bool(cars)
                else:
                    result["body"] = (await response.text())[:300]
        except Exception as exc:  # noqa: BLE001
            result["products_error"] = str(exc)
        return result

    async def _probe_ha(self, url: str, token: str, prefix: str) -> dict[str, Any]:
        url = url.rstrip("/")
        result: dict[str, Any] = {"url": url, "ok": False, "prefix": prefix}
        try:
            assert self._session is not None
            headers = {"Authorization": f"Bearer {token}"}
            async with self._session.get(f"{url}/api/states", headers=headers) as response:
                result["states_status"] = response.status
                if response.status == 200:
                    states = await response.json()
                    matched = [
                        state
                        for state in states
                        if str(state.get("entity_id", "")).startswith(("sensor.", "binary_sensor."))
                        and prefix in str(state.get("entity_id", ""))
                    ]
                    result["entities"] = len(matched)
                    result["ok"] = bool(matched)
                else:
                    result["body"] = (await response.text())[:300]
        except Exception as exc:  # noqa: BLE001
            result["error"] = str(exc)
        return result
