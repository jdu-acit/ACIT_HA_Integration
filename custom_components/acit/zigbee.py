"""Zigbee devices coordinated by an ACIT gateway (GW), shown as devices of their own.

Each Zigbee device becomes a Home Assistant device attached to its gateway
(``via_device``), with one entity per value it actually reports. A device paired
after setup gets its entities at the next poll, without reloading the entry.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ACITThermACECCoordinator


def zigbee_device_name(device: dict[str, Any], ieee: str) -> str:
    """Product name plus the end of the IEEE address.

    Two probes of the same model are common on one gateway; the address tail is
    what tells them apart before the user names them.
    """
    name = device.get("name") or device.get("model") or "Zigbee"
    return f"{name} {ieee[-4:]}"


class ACITZigbeeEntity(CoordinatorEntity[ACITThermACECCoordinator], Entity):
    """Base for the entities of one Zigbee device behind a gateway."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ACITThermACECCoordinator,
        ieee: str,
        description: EntityDescription,
    ) -> None:
        """Bind the entity to one device of the gateway."""
        super().__init__(coordinator)
        self.entity_description = description
        self._ieee = ieee
        self._attr_unique_id = f"zigbee_{ieee}_{description.key}"

        device = coordinator.data.get("zigbee", {}).get(ieee, {})
        info = DeviceInfo(
            identifiers={(DOMAIN, f"zigbee_{ieee}")},
            name=zigbee_device_name(device, ieee),
        )
        if device.get("manufacturer"):
            info["manufacturer"] = device["manufacturer"]
        if device.get("model"):
            info["model"] = device["model"]
        if device.get("sw_version"):
            info["sw_version"] = device["sw_version"]
        if gateway_mac := coordinator.device_info.get("mac_address"):
            info["via_device"] = (DOMAIN, gateway_mac)
        self._attr_device_info = info

    @property
    def zigbee_device(self) -> dict[str, Any] | None:
        """The device as last reported by the gateway, or None if it is gone."""
        return self.coordinator.data.get("zigbee", {}).get(self._ieee)

    @property
    def available(self) -> bool:
        """Unavailable when the gateway is unreachable or the device has gone silent.

        A value the device has not reported yet is not unavailability: the entity
        then reads "unknown".
        """
        device = self.zigbee_device
        return bool(
            self.coordinator.data.get("available")
            and device is not None
            and device.get("available")
        )


def async_setup_zigbee_entities(
    coordinator: ACITThermACECCoordinator,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    descriptions: Iterable[Any],
    factory: Callable[[ACITThermACECCoordinator, str, Any], Entity],
) -> None:
    """Create the entities of every Zigbee device, now and whenever one appears.

    An entity is created once the device reports its value -- a contact whose state
    is still unknown gets its entity when the state arrives -- and is never created
    twice. Entities of a removed device are kept and read as unavailable.
    """
    descriptions = tuple(descriptions)
    known: set[tuple[str, str]] = set()

    @callback
    def _add_new() -> None:
        new: list[Entity] = []
        for ieee, device in coordinator.data.get("zigbee", {}).items():
            for description in descriptions:
                if (ieee, description.key) in known or not description.exists_fn(device):
                    continue
                known.add((ieee, description.key))
                new.append(factory(coordinator, ieee, description))
        if new:
            async_add_entities(new)

    _add_new()
    entry.async_on_unload(coordinator.async_add_listener(_add_new))
