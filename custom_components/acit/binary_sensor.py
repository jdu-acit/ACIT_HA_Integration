"""Binary sensors for ACIT ThermACEC: the window contacts behind a gateway."""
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
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import ACITThermACECCoordinator
from .zigbee import ACITZigbeeEntity, async_setup_zigbee_entities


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
