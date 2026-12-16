"""Binary sensors for ACIT ThermACEC.

A device's own binary states (the cover limiter of a convector), and the window
contacts behind a gateway.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ACITThermACECCoordinator
from .models import get_model_name
from .zigbee import ACITZigbeeEntity, async_setup_zigbee_entities


@dataclass(frozen=True, kw_only=True)
class ACITBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describes a binary state of an ACIT device."""

    exists_fn: Callable[[dict[str, Any]], bool]
    value_fn: Callable[[dict[str, Any]], bool | None]


BINARY_SENSORS: tuple[ACITBinarySensorEntityDescription, ...] = (
    # Cover limiter of a convector (NOS): its air outlet is covered, and it has
    # reduced or cut its heating to stay safe. Only a device that has such a
    # limiter reports cover_limited, so no ACCU ever gets this entity. A "problem":
    # it is the likely reason why the device does not heat, and it calls for a
    # gesture (uncover it).
    ACITBinarySensorEntityDescription(
        key="cover_limited",
        translation_key="cover_limited",
        device_class=BinarySensorDeviceClass.PROBLEM,
        exists_fn=lambda data: data.get("cover_limited") is not None,
        value_fn=lambda data: data.get("cover_limited"),
    ),
)


@dataclass(frozen=True, kw_only=True)
class ACITZigbeeBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describes a binary value of a Zigbee device."""

    exists_fn: Callable[[dict[str, Any]], bool]
    value_fn: Callable[[dict[str, Any]], bool | None]


def _contact(device: dict[str, Any]) -> dict[str, Any]:
    return device.get("contact") or {}


ZIGBEE_BINARY_SENSORS: tuple[ACITZigbeeBinarySensorEntityDescription, ...] = (
    # Door or window: the gateway cannot tell which, so the generic "opening";
    # the user picks door or window in Home Assistant ("Show as").
    ACITZigbeeBinarySensorEntityDescription(
        key="contact",
        device_class=BinarySensorDeviceClass.OPENING,
        exists_fn=lambda device: "contact" in device,
        value_fn=lambda device: _contact(device).get("open"),
    ),
    # Tamper: the switch at the back of the sensor, released when it is pulled off.
    ACITZigbeeBinarySensorEntityDescription(
        key="tamper",
        device_class=BinarySensorDeviceClass.TAMPER,
        entity_category=EntityCategory.DIAGNOSTIC,
        exists_fn=lambda device: "tamper" in _contact(device),
        value_fn=lambda device: _contact(device).get("tamper"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ACIT binary sensors."""
    coordinator: ACITThermACECCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Created once the device reports the value, as for sensors: a device's state
    # may arrive after setup (WebSocket opened later, first poll failed). Never
    # created twice.
    added: set[str] = set()

    @callback
    def _add_present_binary_sensors() -> None:
        new = [
            ACITBinarySensorEntity(coordinator, entry, description)
            for description in BINARY_SENSORS
            if description.key not in added and description.exists_fn(coordinator.data)
        ]
        if new:
            added.update(entity.entity_description.key for entity in new)
            async_add_entities(new)

    _add_present_binary_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_present_binary_sensors))

    if coordinator.profile.supports_gateway:
        async_setup_zigbee_entities(
            coordinator,
            entry,
            async_add_entities,
            ZIGBEE_BINARY_SENSORS,
            ACITZigbeeBinarySensorEntity,
        )


class ACITZigbeeBinarySensorEntity(ACITZigbeeEntity, BinarySensorEntity):
    """A binary value of a Zigbee device behind a gateway."""

    entity_description: ACITZigbeeBinarySensorEntityDescription

    @property
    def is_on(self) -> bool | None:
        """Return the state; None (unknown) until the device has reported it."""
        device = self.zigbee_device
        return None if device is None else self.entity_description.value_fn(device)


class ACITBinarySensorEntity(CoordinatorEntity, BinarySensorEntity):
    """A binary state of an ACIT device."""

    entity_description: ACITBinarySensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ACITThermACECCoordinator,
        entry: ConfigEntry,
        entity_description: ACITBinarySensorEntityDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator)
        self.entity_description = entity_description

        device_info = coordinator.device_info
        mac_address = device_info.get("mac_address", entry.entry_id)

        # Same identifiers as the other entities of the device, so that it is
        # attached to the same device rather than to a new one.
        self._attr_unique_id = f"{mac_address}_{entity_description.key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, mac_address)},
            "name": entry.data.get("device_name", "ACIT ThermACEC"),
            "manufacturer": device_info.get("manufacturer", "ACIT"),
            "model": get_model_name(device_info.get("model")),
            "sw_version": device_info.get("version", "Unavailable"),
        }

    @property
    def is_on(self) -> bool | None:
        """Return the state; None (unknown) once the device stops reporting it."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def available(self) -> bool:
        """Return whether the entity is available."""
        return self.coordinator.data.get("available", False) and self.is_on is not None
