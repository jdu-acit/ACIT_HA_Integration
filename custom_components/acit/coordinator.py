"""Data coordinator for ACIT ThermACEC."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_TOKEN
from homeassistant.core import HomeAssistant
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
    WS_RECONNECT_DELAY,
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
_THERMAL_FIELDS: tuple[str, ...] = (
    "temperature",
    "target_temperature",
    "heater_level",
    "fan_speed",
    "core_charge_pct",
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

        # Device info
        self._device_info: dict[str, Any] = {}

        # Profile of the announced model, resolved once from Thermostat.GetConfig:
        # it decides which state method is polled and which notification fields are
        # read. Resolving it on every poll would repeat the unknown-model warning
        # every 30 s.
        self._profile: ACITModelConfig = MODEL_CONFIGS[ACITModel.UNKNOWN]

        # Consecutive error counter
        self._consecutive_errors = 0
        self._max_consecutive_errors = 3  # Max errors before marking as unavailable

        # Device data
        self.data: dict[str, Any] = {
            "temperature": None,
            "target_temperature": None,
            "heater_level": None,
            "fan_speed": None,
            "core_charge_pct": None,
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
        # socket is open, polling stops; on a device that never notifies, that would
        # freeze every value at the first read.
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
            }
            _LOGGER.info(f"Device configuration: {self._device_info}")
        except UpdateFailed as err:
            _LOGGER.error(f"Error retrieving device configuration: {err}")
            # Use default values
            self._device_info = {
                "model": "",
                "version": "Unavailable",
                "manufacturer": "ACIT",
                "mac_address": "",
                "min_temp": 5,
                "max_temp": 35,
                "features": [],
            }

        self._profile = get_model_config(self._device_info.get("model", ""))

    async def _async_websocket_loop(self) -> None:
        """WebSocket connection loop."""
        while True:
            try:
                await self._async_connect_websocket()
            except asyncio.CancelledError:
                _LOGGER.debug("WebSocket task cancelled")
                break
            except Exception as err:
                _LOGGER.error(f"WebSocket error: {err}")
                self._ws_connected = False
                self.data["available"] = False
                self.async_set_updated_data(self.data)

            # Wait before reconnecting
            _LOGGER.info(f"Reconnecting WebSocket in {WS_RECONNECT_DELAY}s...")
            await asyncio.sleep(WS_RECONNECT_DELAY)

    async def _async_connect_websocket(self) -> None:
        """Connect to the WebSocket."""
        if self._session is None:
            return

        token_param = f"?token={self._token}" if self._token else ""
        url = f"ws://{self._host}:{self._port}{WS_ENDPOINT}{token_param}"
        _LOGGER.info(f"Connecting WebSocket to ws://{self._host}:{self._port}{WS_ENDPOINT}")

        try:
            async with self._session.ws_connect(url) as ws:
                self._ws = ws
                self._ws_connected = True
                self.data["available"] = True
                self.async_set_updated_data(self.data)

                _LOGGER.info("WebSocket connected")

                # Listen for messages
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._async_handle_ws_message(msg.data)
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        _LOGGER.error(f"WebSocket error: {ws.exception()}")
                        break
                    elif msg.type == aiohttp.WSMsgType.CLOSED:
                        _LOGGER.warning("WebSocket closed")
                        break

        except aiohttp.ClientError as err:
            _LOGGER.error(f"WebSocket connection error: {err}")
            raise
        finally:
            self._ws = None
            self._ws_connected = False

    async def _async_handle_ws_message(self, message: str) -> None:
        """Handle a WebSocket message."""
        try:
            data = json.loads(message)

            # Check if it's a notification
            if data.get("method") == WS_NOTIFY_STATUS:
                params = data.get("params", {})
                _LOGGER.debug(f"Notification received: {params}")

                # The notification carries the same payload as the product's own
                # state method, so it is read along the same axes.
                self._store_state(params)
                self.data["available"] = True

                # Notify entities
                self.async_set_updated_data(self.data)

        except json.JSONDecodeError as err:
            _LOGGER.error(f"JSON decode error: {err}")

    async def _async_update_data(self) -> dict[str, Any]:
        """Update data via RPC (fallback if WebSocket fails)."""
        if self._ws_connected:
            # If WebSocket is connected, data is updated automatically
            # But we still check OTA status
            await self.async_get_ota_status()
            return self.data

        # Otherwise, fetch data via RPC. Each axis has its own method: asking an
        # EMS for Thermostat.GetStatus only ever returned -32601, which left it
        # unavailable with no energy sensor at all.
        try:
            if self._profile.supports_climate:
                status = await self._async_rpc_call(RPC_METHOD_GET_STATUS)
                self._store_thermal(status)
            if self._profile.supports_energy:
                energy = await self._async_rpc_call(RPC_METHOD_ENERGY_GET_STATUS)
                self._store_energy(energy)
            if self._profile.supports_gateway:
                gateway = await self._async_rpc_call(RPC_METHOD_GATEWAY_GET_DEVICES)
                self._store_zigbee(gateway)
            self.data["available"] = True

            # Check OTA status
            await self.async_get_ota_status()

            return self.data

        except UpdateFailed as err:
            _LOGGER.error(f"Error during data update: {err}")
            self.data["available"] = False
            return self.data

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
