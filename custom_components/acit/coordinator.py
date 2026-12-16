"""Data coordinator for ACIT ThermACEC."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    DOMAIN,
    RPC_ENDPOINT,
    RPC_METHOD_ENERGY_GET_STATUS,
    RPC_METHOD_GATEWAY_GET_DEVICES,
    RPC_METHOD_GET_CONFIG,
    RPC_METHOD_GET_STATUS,
    RPC_METHOD_SET_MODE,
    RPC_METHOD_SET_TARGET_TEMP,
    RPC_TIMEOUT,
    UPDATE_INTERVAL,
    WS_ENDPOINT,
    WS_NOTIFY_STATUS,
    WS_PING_INTERVAL,
    WS_RECONNECT_DELAY,
    WS_RECONNECT_MAX_DELAY,
    WS_STATE_MAX_AGE,
    WS_SUSPECT_WINDOW,
    WS_TRUST_AGE,
)
from .models import MODEL_CONFIGS, ACITModel, ACITModelConfig, get_model_config

_LOGGER = logging.getLogger(__name__)


def zigbee_key(ieee: Any) -> str | None:
    """Normalize a Zigbee IEEE address ("a4:c1:38:...") to 16 lower-case hex digits."""
    if not isinstance(ieee, str):
        return None
    key = ieee.replace(":", "").replace("-", "").strip().lower()
    if len(key) != 16 or any(c not in "0123456789abcdef" for c in key):
        return None
    return key


# Fields of the thermal state (Thermostat.GetStatus, and NotifyStatus on a heater).
#
# cover_limited is sent only by a device that has a cover limiter (the NOS): the
# heating is reduced or cut because the air outlet is covered. A device without one
# leaves it out, and None is not False here -- "no limiter" is not "not covered".
_THERMAL_FIELDS: tuple[str, ...] = (
    "temperature",
    "target_temperature",
    "heater_level",
    "fan_speed",
    "core_charge_pct",
    "cover_limited",
)

# Fields of the energy state (Energy.GetStatus, and NotifyStatus on the EMS). The
# firmware omits a field it cannot measure -- a NaN is not sent as 0 -- so a missing
# one is stored as None and its sensor reads "unknown" rather than a false zero.
#
# The last three are the energy balance of the EMS (energy_manager_get_global_data),
# summed by flow role rather than read from one meter: production counts producers,
# battery discharge and vehicle-to-home; consumption counts consumers, battery charge
# and vehicle charging; self-consumption is production minus grid export, floored at
# 0. Since jdu-acit/ACIT_EMS_ThermACEC#17 each one is left out unless an enabled flow
# of its role is measured; older EMS firmware sends 0 instead, so on those a 0 may
# mean "nothing to measure" rather than a measured zero.
_ENERGY_FIELDS: tuple[str, ...] = (
    "power",
    "energy_import",
    "energy_export",
    "battery_level",
    "production_w",
    "consumption_w",
    "self_consumption_w",
)


class ACITThermACECCoordinator(DataUpdateCoordinator):
    """Coordinator to manage ACIT ThermACEC data via HTTP RPC + WebSocket."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )
        self.entry = entry
        self._host = entry.data[CONF_HOST]
        self._port = entry.data.get(CONF_PORT, 80)
        self._token: str | None = entry.data.get(CONF_TOKEN)
        self._rpc_id = 1

        # HTTP session
        self._session: aiohttp.ClientSession | None = None

        # WebSocket
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._ws_task: asyncio.Task | None = None
        self._ws_connected = False
        # Set once a notification arrived on a socket WS_TRUST_AGE old: from then
        # on a lost socket is always reopened (see _async_websocket_loop).
        self._ws_trusted = False
        # Failed attempts to open the socket since the last one that opened.
        self._ws_failures = 0
        # When the last full state arrived, by RPC or notification (monotonic).
        self._last_state_at: float | None = None

        # Device info
        self._device_info: dict[str, Any] = {}

        # Profile of the announced model, resolved once from Thermostat.GetConfig:
        # it decides which state method is polled and which notification fields are
        # read. Resolving it on every poll would repeat the unknown-model warning
        # every 30 s.
        self._profile: ACITModelConfig = MODEL_CONFIGS[ACITModel.UNKNOWN]

        # Consecutive failed state reads: one request lost on Wi-Fi is not an
        # outage, three in a row are.
        self._consecutive_errors = 0
        self._max_consecutive_errors = 3
        self._unavailable_logged = False

        # Device data
        self.data: dict[str, Any] = {
            "temperature": None,
            "target_temperature": None,
            "heater_level": None,
            "fan_speed": None,
            "core_charge_pct": None,
            "cover_limited": None,
            "power": None,
            "energy_import": None,
            "energy_export": None,
            "battery_level": None,
            "production_w": None,
            "consumption_w": None,
            "self_consumption_w": None,
            # Zigbee devices of a gateway, keyed by IEEE address without separators.
            "zigbee": {},
            "available": False,
            "ota": {
                "update_available": False,
                "available_version": None,
                "state": "idle",
                "progress": None,
                "channel": "stable",
                "size": None,
                "sha256": None,
            },
        }

    @property
    def device_info(self) -> dict[str, Any]:
        """Return device information."""
        return self._device_info

    @property
    def profile(self) -> ACITModelConfig:
        """Profile of the announced model, resolved at setup."""
        return self._profile

    async def async_config_entry_first_refresh(self) -> None:
        """First refresh during setup."""
        # Create HTTP session
        self._session = aiohttp.ClientSession()

        # Retrieve device configuration
        await self._async_get_device_config()

        # Check for available OTA updates
        await self.async_check_ota_update()

        # Start the WebSocket -- only on a device that pushes its state. While the
        # socket is open, polling slows down to WS_STATE_MAX_AGE; on a device that
        # never notifies, that would only make its values staler.
        # A background task, not hass.async_create_task: the loop never returns, and
        # Home Assistant waits for every ordinary task before declaring start-up done
        # ("Setup timed out for bootstrap waiting on _async_websocket_loop"). A task
        # attached to the entry is also cancelled on unload and on shutdown.
        if self._profile.pushes_state:
            self._ws_task = self.entry.async_create_background_task(
                self.hass,
                self._async_websocket_loop(),
                f"{DOMAIN}_websocket_{self._host}",
            )

        # First data refresh
        await super().async_config_entry_first_refresh()

    async def _async_rpc_call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Effectuer un appel RPC."""
        if self._session is None:
            raise UpdateFailed("HTTP session not initialized")

        url = f"http://{self._host}:{self._port}{RPC_ENDPOINT}"
        payload = {
            "jsonrpc": "2.0",
            "id": self._rpc_id,
            "method": method,
            "params": params or {},
        }
        self._rpc_id += 1

        headers = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        _LOGGER.debug(f"RPC call: {method} - {params}")

        try:
            async with self._session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=RPC_TIMEOUT),
            ) as response:
                if response.status == 401:
                    _LOGGER.warning("Device rejected the token — re-pairing required")
                    self.entry.async_start_reauth(self.hass)
                    raise UpdateFailed("Authorization required — re-pair the device")

                if response.status != 200:
                    raise UpdateFailed(f"HTTP error {response.status}")

                result = await response.json()

                if "error" in result:
                    error = result["error"]
                    raise UpdateFailed(f"RPC error: {error.get('message', 'Unknown error')}")

                _LOGGER.debug(f"RPC response: {result.get('result')}")
                return result.get("result", {})

        except asyncio.TimeoutError as err:
            raise UpdateFailed(f"RPC call timeout: {method}") from err
        except aiohttp.ClientError as err:
            raise UpdateFailed(f"Connection error: {err}") from err

    async def _async_get_device_config(self) -> None:
        """Retrieve device configuration."""
        try:
            config = await self._async_rpc_call(RPC_METHOD_GET_CONFIG)

            # Log raw response for debug
            _LOGGER.info(f"Raw Thermostat.GetConfig response: {config}")

            # Check if version is present
            version = config.get("version")
            if version:
                _LOGGER.info(f"✅ Firmware version received: {version}")
            else:
                _LOGGER.warning(f"⚠️ No firmware version in response! Full response: {config}")

            self._device_info = {
                # No default: an unnamed device resolves to the minimal profile
                # rather than silently inheriting the storage-radiator one.
                "model": config.get("model", ""),
                "version": config.get("version", "Unavailable"),
                "manufacturer": config.get("manufacturer", "ACIT"),
                "mac_address": config.get("mac_address", ""),
                "min_temp": config.get("min_temp", 5),
                "max_temp": config.get("max_temp", 35),
                "features": config.get("features", []),
                # What the device declares it can do -- never what the range can do.
                # An older firmware simply omits this, and then no mode is exposed
                # rather than modes it would reject (ACIT_SmartEnergy#78, rule 2).
                "operating_modes": config.get("operating_modes", []),
                "override_minutes": config.get("override_minutes", {}),
                # Number of heating levels above off: 2 on a NOS, 3 on an ACCU. It is
                # the maximum of heater_level. Older firmware omits it: None, and the
                # level is then shown without a maximum rather than with a guessed one.
                "heat_stages": config.get("heat_stages"),
            }
            _LOGGER.info(f"Device configuration: {self._device_info}")
        except UpdateFailed as err:
            # Without its configuration the device has no model and no MAC: going on
            # gave it a guessed profile and registered it under the empty identifier
            # ("", shared by every device in the same case), a ghost device next to
            # the real one. A device that is off or unreachable when Home Assistant
            # starts is the ordinary case: retry the setup later instead.
            await self._session.close()
            self._session = None
            raise ConfigEntryNotReady(
                f"No configuration from {self._host}: {err}"
            ) from err

        self._profile = get_model_config(self._device_info.get("model", ""))

    async def _async_websocket_loop(self) -> None:
        """Keep the WebSocket open, and reopen it when it is lost.

        A lost socket is reopened, except before the device has proved it can
        carry one: until a notification has arrived on a socket WS_TRUST_AGE old,
        a session that ends within WS_SUSPECT_WINDOW is not reopened, and the
        entry carries on by RPC polling until it is reloaded. The EMS restarts
        while sending its first notification (ACIT_EMS_ThermACEC#16); reopening
        would restart it again, in a loop.

        Lifetime alone cannot tell that case apart: the client sees no difference
        between a device that restarted and one that closed the socket on purpose
        (the HTTP server recycles its least recently used socket whenever a
        browser opens the device's pages), and how long the loss took to show
        depends on how long the device took to come back.
        """
        delay = WS_RECONNECT_DELAY
        while True:
            try:
                lifetime = await self._async_run_websocket()
            except Exception:
                # Raised before the socket opened: nothing was sent to the device.
                _LOGGER.exception("WebSocket to %s failed", self._host)
                lifetime = None

            if lifetime is not None:
                if not self._ws_trusted and lifetime < WS_SUSPECT_WINDOW:
                    _LOGGER.warning(
                        "WebSocket to %s ended %.0f s after it opened, before "
                        "the device pushed anything: it is not reopened, the "
                        "device is polled every %s s instead. Reload the entry "
                        "to try again",
                        self._host,
                        lifetime,
                        UPDATE_INTERVAL,
                    )
                    return
                if lifetime >= WS_TRUST_AGE:
                    delay = WS_RECONNECT_DELAY
                _LOGGER.info(
                    "WebSocket to %s lost after %.0f s, reopening it in %s s",
                    self._host,
                    lifetime,
                    delay,
                )

            await asyncio.sleep(delay)
            delay = min(delay * 2, WS_RECONNECT_MAX_DELAY)

    async def _async_run_websocket(self) -> float | None:
        """Run one WebSocket session until it ends.

        Return how long the socket stayed open, or None if it could not be opened.
        """
        if self._session is None:
            return None

        token_param = f"?token={self._token}" if self._token else ""
        url = f"ws://{self._host}:{self._port}{WS_ENDPOINT}{token_param}"
        try:
            async with asyncio.timeout(RPC_TIMEOUT):
                ws = await self._session.ws_connect(url)
        except (aiohttp.ClientError, OSError, TimeoutError) as err:
            # Logged once per series: the device may stay away for hours. A refused
            # handshake is reported by its status only: aiohttp's message quotes the
            # URL, and the URL carries the token.
            self._ws_failures += 1
            log = _LOGGER.warning if self._ws_failures == 1 else _LOGGER.debug
            if isinstance(err, aiohttp.ClientResponseError):
                reason = f"HTTP {err.status}"
            else:
                reason = str(err) or type(err).__name__
            log("WebSocket to %s could not be opened: %s", self._host, reason)
            return None

        opened_at = time.monotonic()
        self._ws = ws
        self._ws_connected = True
        self._ws_failures = 0
        _LOGGER.info("WebSocket connected to %s", self._host)
        try:
            await self._async_listen(ws, opened_at)
        except Exception:
            _LOGGER.exception("Unexpected error on the WebSocket to %s", self._host)
        finally:
            self._ws = None
            self._ws_connected = False
            await ws.close()
        return time.monotonic() - opened_at

    async def _async_listen(
        self, ws: aiohttp.ClientWebSocketResponse, opened_at: float
    ) -> None:
        """Read the socket until it closes, writing a probe into each silence.

        A device that restarts or loses power sends nothing that would close the
        socket: without a write from this side it stays open, silent, forever.
        """
        while True:
            try:
                msg = await ws.receive(timeout=WS_PING_INTERVAL)
            except TimeoutError:
                # Silence is normal, notifications only follow changes. The PING
                # is empty: the firmware reads its header and drops it silently.
                try:
                    await ws.ping()
                except (aiohttp.ClientError, ConnectionError) as err:
                    _LOGGER.debug("WebSocket probe to %s failed: %s", self._host, err)
                    return
                continue

            if msg.type == aiohttp.WSMsgType.TEXT:
                age = time.monotonic() - opened_at
                if not self._ws_trusted and age >= WS_TRUST_AGE:
                    _LOGGER.debug("WebSocket to %s proved stable", self._host)
                    self._ws_trusted = True
                await self._async_handle_ws_message(msg.data)
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                _LOGGER.debug("WebSocket to %s closed (%s)", self._host, msg.type.name)
                return

    async def _async_handle_ws_message(self, message: str) -> None:
        """Handle a WebSocket message."""
        try:
            data = json.loads(message)
        except json.JSONDecodeError as err:
            _LOGGER.error(f"JSON decode error: {err}")
            return

        if not isinstance(data, dict) or data.get("method") != WS_NOTIFY_STATUS:
            return
        params = data.get("params")
        if not isinstance(params, dict):
            return
        _LOGGER.debug(f"Notification received: {params}")

        # The notification carries the same payload as the product's own state
        # method, so it is read along the same axes.
        self._store_state(params)
        self._state_received()

        # Notify entities
        self.async_set_updated_data(self.data)

    async def _async_update_data(self) -> dict[str, Any]:
        """Read the state by RPC, unless the WebSocket brought it lately.

        An open socket proves nothing by itself: a device that restarts or loses
        power sends nothing that would close it, and the values used to freeze
        with the device still shown as available (#10). Notifications only follow
        changes, so once the state is WS_STATE_MAX_AGE old it is read by RPC
        whatever the socket says, through the same copy functions.
        """
        if self._ws_connected and self._state_age() < WS_STATE_MAX_AGE:
            await self.async_get_ota_status()
            return self.data

        try:
            await self._async_read_state()
        except UpdateFailed as err:
            self._consecutive_errors += 1
            if self._consecutive_errors < self._max_consecutive_errors:
                _LOGGER.debug(f"Error during data update: {err}")
                return self.data
            if not self._unavailable_logged:
                _LOGGER.warning(
                    "%s unavailable after %d failed reads: %s",
                    self._host,
                    self._consecutive_errors,
                    err,
                )
                self._unavailable_logged = True
            self.data["available"] = False
            return self.data

        await self.async_get_ota_status()
        return self.data

    async def _async_read_state(self) -> None:
        """Read the full state by RPC.

        Each axis has its own method: asking an EMS for Thermostat.GetStatus only
        ever returned -32601, which left it unavailable with no energy sensor.
        """
        if self._profile.supports_climate:
            status = await self._async_rpc_call(RPC_METHOD_GET_STATUS)
            self._store_thermal(status)
        if self._profile.supports_energy:
            energy = await self._async_rpc_call(RPC_METHOD_ENERGY_GET_STATUS)
            self._store_energy(energy)
        if self._profile.supports_gateway:
            gateway = await self._async_rpc_call(RPC_METHOD_GATEWAY_GET_DEVICES)
            self._store_zigbee(gateway)
        self._state_received()

    def _state_received(self) -> None:
        """Record that a full state was just stored, by RPC or notification."""
        self._last_state_at = time.monotonic()
        self._consecutive_errors = 0
        if self._unavailable_logged:
            _LOGGER.info("%s is reachable again", self._host)
            self._unavailable_logged = False
        self.data["available"] = True

    def _state_age(self) -> float:
        """Seconds since the last full state, infinite before the first one."""
        if self._last_state_at is None:
            return math.inf
        return time.monotonic() - self._last_state_at

    async def async_set_target_temperature(self, temperature: float) -> None:
        """Set the target temperature via RPC."""
        try:
            await self._async_rpc_call(
                RPC_METHOD_SET_TARGET_TEMP,
                {"temperature": temperature}
            )
            _LOGGER.info(f"Target temperature set to {temperature}°C")
        except UpdateFailed as err:
            _LOGGER.error(f"Error changing target temperature: {err}")
            raise

    def _store_state(self, payload: dict[str, Any]) -> None:
        """Copy a full state payload, along the axes the model has.

        A device that has both (none yet) would carry both sets of fields in one
        notification, hence two independent tests rather than an either/or.
        """
        if self._profile.supports_climate:
            self._store_thermal(payload)
        if self._profile.supports_energy:
            self._store_energy(payload)

    def _store_thermal(self, payload: dict[str, Any]) -> None:
        """Copy the thermal fields, operating mode included."""
        for key in _THERMAL_FIELDS:
            self.data[key] = payload.get(key)
        self._store_mode(payload)

    def _store_energy(self, payload: dict[str, Any]) -> None:
        """Copy the energy fields."""
        for key in _ENERGY_FIELDS:
            self.data[key] = payload.get(key)

    def _store_zigbee(self, payload: dict[str, Any]) -> None:
        """Copy the gateway's Zigbee devices, keyed by IEEE address.

        A device missing from the answer is dropped: its entities then read as
        unavailable rather than showing the last value forever.
        """
        devices: dict[str, dict[str, Any]] = {}
        for device in payload.get("devices") or []:
            ieee = zigbee_key(device.get("ieee"))
            if ieee:
                devices[ieee] = device
        self.data["zigbee"] = devices

    def _store_mode(self, payload: dict[str, Any]) -> None:
        """Copy the operating-mode fields out of a status payload.

        Both the RPC reply and the WebSocket notification carry the same shape, so
        the copy lives in one place: they used to drift apart field by field.

        A device without a thermal mode axis (the EMS) sends NO mode field at all
        rather than an empty one -- "absent" and "off" are different things. Hence
        `None` here, which the climate entity reads as "do not expose modes".
        """
        self.data["operating"] = payload.get("operating")
        self.data["operating_origin"] = payload.get("operating_origin")
        self.data["auto"] = payload.get("auto")
        self.data["target"] = payload.get("target")
        self.data["override"] = payload.get("override") or {}

    async def async_set_operating_mode(self, mode: str) -> None:
        """Set the operating mode via RPC, by machine name.

        A business refusal comes back inside the result -- the parameters were
        valid, the device declined -- so a successful call still has to be checked
        for `success`. Firmware convention, shared with the MQTT acknowledgement.
        """
        try:
            result = await self._async_rpc_call(RPC_METHOD_SET_MODE, {"mode": mode})
            if result.get("success") is False:
                reason = result.get("reason", "unknown")
                _LOGGER.error(f"Operating mode {mode} refused by the device: {reason}")
                raise UpdateFailed(f"Operating mode refused: {reason}")
            _LOGGER.info(f"Operating mode set to {mode}")
        except UpdateFailed as err:
            _LOGGER.error(f"Error setting operating mode: {err}")
            raise

    async def call_rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call an RPC method (public method for entities)."""
        return await self._async_rpc_call(method, params)

    async def async_check_ota_update(self) -> None:
        """Check for available OTA updates."""
        try:
            result = await self._async_rpc_call("System.CheckUpdate")

            # Every field the firmware actually sends, and nothing more:
            # ok, available, current_version, latest_version, channel, url,
            # size, sha256 (rpc_handler.c, rpc_system_check_update). "url" is
            # the binary itself -- the device is the one that downloads it, so
            # it stays out of the entity: there is no page to point a user to.
            self.data["ota"]["update_available"] = result.get("available", False)
            self.data["ota"]["available_version"] = result.get("latest_version")
            self.data["ota"]["channel"] = result.get("channel") or "stable"
            self.data["ota"]["size"] = result.get("size")
            self.data["ota"]["sha256"] = result.get("sha256")

            _LOGGER.debug(f"OTA check: {self.data['ota']}")

        except UpdateFailed as err:
            _LOGGER.error(f"Error checking OTA update: {err}")

    async def async_get_ota_status(self) -> None:
        """Retrieve the current OTA status."""
        try:
            result = await self._async_rpc_call("System.GetOTAStatus")

            self.data["ota"]["state"] = result.get("state", "idle")
            self.data["ota"]["progress"] = result.get("progress")

            _LOGGER.debug(f"OTA status: {result.get('state')} - {result.get('progress')}%")

        except UpdateFailed as err:
            _LOGGER.debug(f"Unable to retrieve OTA status: {err}")

    async def async_shutdown(self) -> None:
        """Shut down the coordinator."""
        _LOGGER.debug("Shutting down coordinator")

        # Stop the WebSocket task
        if self._ws_task:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass

        # Close the WebSocket
        if self._ws and not self._ws.closed:
            await self._ws.close()

        # Close the HTTP session
        if self._session and not self._session.closed:
            await self._session.close()
