"""Sensors for ACIT ThermACEC."""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ACITThermACECCoordinator
from .models import ACITFeature, get_model_name
from .zigbee import ACITZigbeeEntity, async_setup_zigbee_entities

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ACITSensorEntityDescription(SensorEntityDescription):
    """Describes ACIT sensor entity."""

    exists_fn: Callable[[dict[str, Any]], bool] = lambda _: True
    value_fn: Callable[[dict[str, Any]], StateType]
    required_feature: ACITFeature | None = None
    # Extra attributes, read from the device configuration (Thermostat.GetConfig).
    attributes_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None


def _heat_stages(device_info: dict[str, Any]) -> dict[str, Any]:
    """The maximum of the heater level, when the firmware reports it.

    Level 2 is full power on a NOS (2 stages) and two thirds on an ACCU (3 stages):
    the level alone does not say which. Left out on firmware that does not report it,
    rather than guessed from the model.
    """
    stages = device_info.get("heat_stages")
    return {"heat_stages": stages} if stages else {}


# Definition of all available sensors
SENSORS: tuple[ACITSensorEntityDescription, ...] = (
    # Climate sensors (ThermACEC, Accubloc)
    ACITSensorEntityDescription(
        key="temperature",
        translation_key="temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        exists_fn=lambda data: data.get("temperature") is not None,
        value_fn=lambda data: data.get("temperature"),
        required_feature=ACITFeature.TEMPERATURE,
    ),
    ACITSensorEntityDescription(
        key="target_temperature",
        translation_key="target_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        exists_fn=lambda data: data.get("target_temperature") is not None,
        value_fn=lambda data: data.get("target_temperature"),
        required_feature=ACITFeature.TARGET_TEMPERATURE,
    ),
    ACITSensorEntityDescription(
        key="heater_level",
        translation_key="heater_level",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=lambda data: data.get("heater_level") is not None,
        value_fn=lambda data: data.get("heater_level"),
        required_feature=ACITFeature.HEATING,
        attributes_fn=_heat_stages,
    ),
    ACITSensorEntityDescription(
        key="fan_speed",
        translation_key="fan_speed",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=lambda data: data.get("fan_speed") is not None,
        value_fn=lambda data: data.get("fan_speed"),
        required_feature=ACITFeature.FAN,
    ),
    ACITSensorEntityDescription(
        key="core_charge_pct",
        translation_key="core_charge_pct",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        icon="mdi:thermometer-lines",
        exists_fn=lambda data: data.get("core_charge_pct") is not None,
        value_fn=lambda data: data.get("core_charge_pct"),
        required_feature=ACITFeature.CORE_CHARGE,
    ),
    # Energy sensors (EMS)
    ACITSensorEntityDescription(
        key="power",
        translation_key="power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=lambda data: data.get("power") is not None,
        value_fn=lambda data: data.get("power"),
        required_feature=ACITFeature.POWER_MONITORING,
    ),
    ACITSensorEntityDescription(
        key="energy_import",
        translation_key="energy_import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        exists_fn=lambda data: data.get("energy_import") is not None,
        value_fn=lambda data: data.get("energy_import"),
        required_feature=ACITFeature.ENERGY_IMPORT,
    ),
    ACITSensorEntityDescription(
        key="energy_export",
        translation_key="energy_export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        exists_fn=lambda data: data.get("energy_export") is not None,
        value_fn=lambda data: data.get("energy_export"),
        required_feature=ACITFeature.ENERGY_EXPORT,
    ),
    ACITSensorEntityDescription(
        key="battery_level",
        translation_key="battery_level",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=lambda data: data.get("battery_level") is not None,
        value_fn=lambda data: data.get("battery_level"),
        required_feature=ACITFeature.BATTERY,
    ),
    # Energy balance (EMS). The firmware announces no feature of its own for it:
    # these are instantaneous powers of the same energy manager, hence
    # power_monitoring. Not `solar`: the EMS never announces it, and production
    # also counts battery discharge and vehicle-to-home, so it is not PV alone.
    ACITSensorEntityDescription(
        key="production_w",
        translation_key="production_w",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=lambda data: data.get("production_w") is not None,
        value_fn=lambda data: data.get("production_w"),
        required_feature=ACITFeature.POWER_MONITORING,
    ),
    ACITSensorEntityDescription(
        key="consumption_w",
        translation_key="consumption_w",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=lambda data: data.get("consumption_w") is not None,
        value_fn=lambda data: data.get("consumption_w"),
        required_feature=ACITFeature.POWER_MONITORING,
    ),
    ACITSensorEntityDescription(
        key="self_consumption_w",
        translation_key="self_consumption_w",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=lambda data: data.get("self_consumption_w") is not None,
        value_fn=lambda data: data.get("self_consumption_w"),
        required_feature=ACITFeature.POWER_MONITORING,
    ),
)


@dataclass(frozen=True, kw_only=True)
class ACITZigbeeSensorEntityDescription(SensorEntityDescription):
    """Describes a value of a Zigbee device behind a gateway."""

    exists_fn: Callable[[dict[str, Any]], bool]
    value_fn: Callable[[dict[str, Any]], StateType]


# Values of the Zigbee devices of a gateway (Gateway.GetDevices). Each one is
# created only for a device that reports it: a contact gets no temperature.
ZIGBEE_SENSORS: tuple[ACITZigbeeSensorEntityDescription, ...] = (
    ACITZigbeeSensorEntityDescription(
        key="temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        exists_fn=lambda device: "temperature" in device,
        value_fn=lambda device: device.get("temperature"),
    ),
    ACITZigbeeSensorEntityDescription(
        key="humidity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        exists_fn=lambda device: "humidity" in device,
        value_fn=lambda device: device.get("humidity"),
    ),
    ACITZigbeeSensorEntityDescription(
        key="battery",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=0,
        exists_fn=lambda device: "battery" in device,
        value_fn=lambda device: device.get("battery"),
    ),
    # Setpoint of a Zigbee thermostat (Aqara W100), read-only at this stage.
    ACITZigbeeSensorEntityDescription(
        key="setpoint",
        translation_key="zigbee_setpoint",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        exists_fn=lambda device: "setpoint" in device,
        value_fn=lambda device: device.get("setpoint"),
    ),
    # Link quality as the gateway received the last frame: diagnosing a probe that
    # drops out, hidden by default.
    ACITZigbeeSensorEntityDescription(
        key="lqi",
        translation_key="zigbee_lqi",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        exists_fn=lambda device: "lqi" in device,
        value_fn=lambda device: device.get("lqi"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ACIT sensors."""
    coordinator: ACITThermACECCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Get features supported by the device
    from .models import get_supported_features
    supported_features = get_supported_features(coordinator.device_info)

    _LOGGER.debug(
        f"Setting up sensors for {coordinator.device_info.get('model')} "
        f"with features: {supported_features}"
    )

    # Sensors the device can have, by its announced features
    candidates: list[ACITSensorEntityDescription] = []
    for description in SENSORS:
        if description.required_feature is not None:
            if description.required_feature not in supported_features:
                _LOGGER.debug(
                    f"Sensor {description.key} skipped (feature {description.required_feature} not supported)"
                )
                continue
        candidates.append(description)

    # A sensor is created once its value shows up, not only if it was there at
    # setup: the firmware leaves out what it cannot measure at the moment (a meter
    # that is silent at night, a probe disconnected), and deciding once would leave
    # that sensor missing until the entry is reloaded. Never created twice.
    added: set[str] = set()

    @callback
    def _add_present_sensors() -> None:
        new = [
            ACITSensorEntity(coordinator, entry, description)
            for description in candidates
            if description.key not in added and description.exists_fn(coordinator.data)
        ]
        if new:
            added.update(entity.entity_description.key for entity in new)
            async_add_entities(new)

    _add_present_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_present_sensors))

    if coordinator.profile.supports_gateway:
        async_setup_zigbee_entities(
            coordinator, entry, async_add_entities, ZIGBEE_SENSORS, ACITZigbeeSensorEntity
        )


class ACITZigbeeSensorEntity(ACITZigbeeEntity, SensorEntity):
    """A value of a Zigbee device behind a gateway."""

    entity_description: ACITZigbeeSensorEntityDescription

    @property
    def native_value(self) -> StateType:
        """Return the value; None (unknown) until the device has reported it."""
        device = self.zigbee_device
        return None if device is None else self.entity_description.value_fn(device)


class ACITSensorEntity(CoordinatorEntity, SensorEntity):
    """Represents an ACIT ThermACEC sensor."""

    entity_description: ACITSensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: ACITThermACECCoordinator,
        entry: ConfigEntry,
        entity_description: ACITSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = entity_description

        device_info = coordinator.device_info
        mac_address = device_info.get("mac_address", entry.entry_id)

        self._attr_unique_id = f"{mac_address}_{entity_description.key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, mac_address)},
            "name": entry.data.get("device_name", "ACIT ThermACEC"),
            "manufacturer": device_info.get("manufacturer", "ACIT"),
            "model": get_model_name(device_info.get("model")),
            "sw_version": device_info.get("version", "Unavailable"),
        }

    @property
    def native_value(self) -> StateType:
        """Return the sensor value."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the attributes the device configuration gives this sensor."""
        if self.entity_description.attributes_fn is None:
            return None
        return self.entity_description.attributes_fn(self.coordinator.device_info) or None

    @property
    def available(self) -> bool:
        """Return whether the entity is available."""
        return (
            self.coordinator.data.get("available", False)
            and self.native_value is not None
        )

